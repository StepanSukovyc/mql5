"""Unit tests for final decision retry behavior."""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

from gemini_decision import load_predictions
from final_decision import (
	RankedCandidate,
	StrategyAttempt,
	_build_advisory_cache_signature,
	_build_candidate_queue,
	_count_open_positions_on_symbol,
	_extract_ranked_candidates_from_decision_payload,
	_get_same_symbol_position_limit,
	_get_gemini_rejection_cooldown_minutes,
	_run_candidate_signal_validation,
	_should_bypass_signal_validation,
	_is_candidate_rejected,
	_order_strategy_attempts,
	_log_trade_decision_audit,
	_run_strategy_attempt_with_summary,
	_record_candidate_rejection,
	_resolve_trade_parameters,
	make_final_trading_decision,
)


class FinalDecisionRetryTests(unittest.TestCase):
	def setUp(self) -> None:
		for target, value in (
			("final_decision.is_ollama_cloud_enabled", False),
			("final_decision.is_gemini_prediction_strategy_enabled", False),
			("final_decision.is_parallel_strategy_enabled", True),
		):
			patcher = patch(target, return_value=value)
			patcher.start()
			self.addCleanup(patcher.stop)

	def test_fallback_summary_counts_current_attempt_rejections_and_skips(self) -> None:
		with tempfile.TemporaryDirectory() as temp_dir:
			service_folder = Path(temp_dir)

			def reject_candidates():
				for symbol, stage, reason, details in (
					("XPTUSD", "candidate_rejected", "signal_rejected", {"reason_codes": ["spread_above_limit"]}),
					("XAUUSD", "candidate_rejected", "signal_rejected", {"reason_codes": ["spread_above_limit"]}),
					("EURGBP", "candidate_skipped", "open_position_exists", {}),
				):
					_log_trade_decision_audit(
						service_folder, strategy_id="gemini_prediction",
						strategy_label="gemini_prediction", symbol=symbol,
						stage=stage, trade_executed=False, reason=reason, details=details,
					)
				return False

			output = io.StringIO()
			with redirect_stdout(output):
				result = _run_strategy_attempt_with_summary(
					service_folder,
					StrategyAttempt("gemini_prediction", "gemini_prediction", reject_candidates),
					"quant_math",
				)
				success = _run_strategy_attempt_with_summary(
					service_folder, StrategyAttempt("quant_math", "quant", lambda: True), "unused",
				)
			records = [
				json.loads(line) for line in
				(service_folder / "trade_logs" / "decision_log.jsonl").read_text(encoding="utf-8").splitlines()
			]

		self.assertFalse(result)
		self.assertTrue(success)
		self.assertEqual(records[0]["rejected_candidates"], 2)
		self.assertEqual(records[0]["skipped_candidates"], 1)
		self.assertEqual(records[0]["reason_counts"], {"spread_above_limit": 2, "open_position_exists": 1})
		self.assertEqual(records[0]["fallback_to"], "quant_math")
		self.assertEqual(records[1]["reason_counts"], {})
		self.assertIsNone(records[1]["fallback_to"])
		self.assertIn("gemini_prediction → quant_math", output.getvalue())

	def test_prediction_loader_excludes_blacklisted_symbols(self) -> None:
		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir)
			for symbol in ("NGAS_ecn", "CADJPY_ecn"):
				(predictions_folder / f"{symbol}.json").write_text(
					json.dumps(
						{
							"symbol": symbol,
							"BUY": 60,
							"SELL": 20,
							"HOLD": 20,
							"reasoning": "test",
						}
					),
					encoding="utf-8",
				)

			with (
				patch.dict("sys.modules", {"economic_calendar": None}),
				patch("gemini_decision.is_symbol_blacklisted", side_effect=lambda symbol: symbol == "NGAS_ecn"),
			):
				predictions = load_predictions(predictions_folder)

		self.assertEqual([prediction["symbol"] for prediction in predictions], ["CADJPY_ecn"])

	def test_candidate_queue_excludes_blacklisted_advisory_and_local_symbols(self) -> None:
		predictions = [
			{"symbol": "NGAS_ecn", "BUY": 80, "SELL": 10},
			{"symbol": "CADJPY_ecn", "BUY": 20, "SELL": 70},
		]
		advisory_candidates = [
			RankedCandidate(symbol="NGAS_ecn", action="BUY", source="gemini_live_advisory", score=10_000_000.0),
			RankedCandidate(symbol="CADJPY_ecn", action="SELL", source="gemini_live_advisory", score=9_999_999.0),
		]

		with patch("final_decision.is_symbol_blacklisted", side_effect=lambda symbol: symbol == "NGAS_ecn"):
			candidates = _build_candidate_queue(predictions, advisory_candidates)

		self.assertEqual([candidate.symbol for candidate in candidates], ["CADJPY_ecn"])

	def test_advisory_candidates_preserve_only_explicit_valid_probability(self) -> None:
		candidates = _extract_ranked_candidates_from_decision_payload(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "estimated 95% in text is not a structured probability",
				"success_probability_percent": 70,
				"candidates": [
					{
						"symbol": "USDJPY_ecn",
						"action": "SELL",
						"reasoning": "alternative",
						"success_probability_percent": 69.9,
					},
					{
						"symbol": "GBPUSD_ecn",
						"action": "BUY",
						"reasoning": "invalid probability",
						"success_probability_percent": 101,
					},
				],
			},
			"gemini_advisory",
		)

		self.assertEqual(
			[candidate.success_probability_percent for candidate in candidates],
			[70.0, 69.9, None],
		)
		self.assertTrue(_should_bypass_signal_validation(candidates[0]))
		self.assertFalse(_should_bypass_signal_validation(candidates[1]))
		self.assertFalse(_should_bypass_signal_validation(candidates[2]))
		validator_result = object()
		signal_validator = Mock(return_value=validator_result)
		self.assertIsNone(
			_run_candidate_signal_validation(
				candidates[0],
				signal_validator,
				"EURUSD_ecn",
				"BUY",
				{},
			)
		)
		signal_validator.assert_not_called()
		self.assertIs(
			_run_candidate_signal_validation(
				candidates[1],
				signal_validator,
				"USDJPY_ecn",
				"SELL",
				{},
			),
			validator_result,
		)
		signal_validator.assert_called_once_with("USDJPY_ecn", "SELL", {})

	def test_same_symbol_position_limit_uses_quarter_of_account_cap_and_maximum_three(self) -> None:
		with patch("final_decision.get_max_open_positions", return_value=17):
			self.assertEqual(_get_same_symbol_position_limit(), 3)
		with patch("final_decision.get_max_open_positions", return_value=8):
			self.assertEqual(_get_same_symbol_position_limit(), 2)

		self.assertEqual(
			_count_open_positions_on_symbol(
				[{"symbol": "eurusd_ecn"}, {"symbol": "EURUSD_ECN"}, {"symbol": "USDJPY_ecn"}],
				"EURUSD_ecn",
			),
			2,
		)

	def test_last_blocked_strategy_reports_exhausted_fallback(self) -> None:
		with tempfile.TemporaryDirectory() as temp_dir:
			service_folder = Path(temp_dir)

			def blocked():
				_log_trade_decision_audit(
					service_folder, strategy_id="quant_math", strategy_label="quant",
					stage="strategy_blocked", trade_executed=False, reason="daily_trade_limit_reached",
				)
				return False

			output = io.StringIO()
			with redirect_stdout(output):
				self.assertFalse(_run_strategy_attempt_with_summary(
					service_folder, StrategyAttempt("quant_math", "quant", blocked), None,
				))
			record = json.loads(
				(service_folder / "trade_logs" / "decision_log.jsonl").read_text(encoding="utf-8")
			)

		self.assertTrue(record["blocked"])
		self.assertEqual(record["reason_counts"], {"daily_trade_limit_reached": 1})
		self.assertIsNone(record["fallback_to"])
		self.assertIn("Fallback vycerpan", output.getvalue())

	def test_advisory_cache_is_separate_for_each_ai_provider(self) -> None:
		account_state = {"balance": 5000.0, "equity": 5000.0}
		predictions = [{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20}]

		gemini_signature = _build_advisory_cache_signature(
			"gemini", account_state, [], predictions
		)
		ollama_signature = _build_advisory_cache_signature(
			"ollama_cloud", account_state, [], predictions
		)

		self.assertNotEqual(gemini_signature, ollama_signature)

	def test_strategy_attempts_are_ordered_by_loss_then_id_with_no_history_first(self) -> None:
		with tempfile.TemporaryDirectory() as temp_dir:
			service_folder = Path(temp_dir)
			trade_logs = service_folder / "trade_logs"
			trade_logs.mkdir()
			outcome_path = trade_logs / "closed_trade_outcomes.csv"
			with open(outcome_path, "w", newline="", encoding="utf-8") as handle:
				writer = csv.DictWriter(handle, fieldnames=["strategy_id", "net_profit"])
				writer.writeheader()
				writer.writerows(
					[
						{"strategy_id": "alpha", "net_profit": "-2.00"},
						{"strategy_id": "alpha", "net_profit": "-1.00"},
						{"strategy_id": "beta", "net_profit": "-3.00"},
						{"strategy_id": "gamma", "net_profit": "-10.00"},
						{"strategy_id": "gamma", "net_profit": "50.00"},
					]
				)

			attempts = [
				StrategyAttempt("gamma", "gamma", lambda: False),
				StrategyAttempt("beta", "beta", lambda: False),
				StrategyAttempt("new_strategy", "new", lambda: False),
				StrategyAttempt("alpha", "alpha", lambda: False),
			]
			ordered, losses = _order_strategy_attempts(service_folder, attempts)

		self.assertEqual(
			[attempt.strategy_id for attempt in ordered],
			["new_strategy", "alpha", "beta", "gamma"],
		)
		self.assertEqual(str(losses["alpha"]), "3.00")
		self.assertEqual(str(losses["beta"]), "3.00")
		self.assertEqual(str(losses["gamma"]), "10.00")

	def test_execution_failure_cooldown_defaults_to_five_minutes(self) -> None:
		with patch.dict(os.environ, {}, clear=True):
			self.assertEqual(_get_gemini_rejection_cooldown_minutes(), 5)

	def test_rejection_cooldown_only_applies_to_execution_failures(self) -> None:
		with tempfile.TemporaryDirectory() as temp_dir:
			service_folder = Path(temp_dir)
			_record_candidate_rejection(
				service_folder,
				"gemini_prediction",
				"EURUSD_ecn",
				"BUY",
				"signal_rejected:spread_above_limit",
			)
			self.assertIsNone(
				_is_candidate_rejected(
					service_folder,
					"gemini_prediction",
					"EURUSD_ecn",
					"BUY",
				)
			)

			_record_candidate_rejection(
				service_folder,
				"gemini_prediction",
				"EURUSD_ecn",
				"BUY",
				"trade_execution_failed",
			)
			active_rejection = _is_candidate_rejected(
				service_folder,
				"gemini_prediction",
				"EURUSD_ecn",
				"BUY",
			)

		self.assertIsNotNone(active_rejection)
		assert active_rejection is not None
		self.assertEqual(active_rejection["reason"], "trade_execution_failed")

	def test_gemini_prediction_profile_uses_gemini_advisory_and_own_identity(self) -> None:
		predictions = [{"symbol": "EURUSD_ecn", "BUY": 65, "SELL": 20, "HOLD": 15}]
		gemini_candidate = RankedCandidate(
			symbol="EURUSD_ecn",
			action="BUY",
			source="gemini_live_advisory",
			score=10_000_000.0,
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			service_folder = Path(temp_dir) / "service"
			predictions_folder = service_folder / "ollama_cloud" / "predikce"
			predictions_folder.mkdir(parents=True)
			trade_logs = service_folder / "trade_logs"
			trade_logs.mkdir()
			with open(
				trade_logs / "closed_trade_outcomes.csv",
				"w",
				newline="",
				encoding="utf-8",
			) as handle:
				writer = csv.DictWriter(handle, fieldnames=["strategy_id", "net_profit"])
				writer.writeheader()
				writer.writerows(
					[
						{"strategy_id": "ollama_cloud_primary", "net_profit": "-1"},
						{"strategy_id": "gemini_prediction", "net_profit": "-2"},
						{"strategy_id": "gemini_primary", "net_profit": "-3"},
					]
				)

			with (
				patch("final_decision.is_ollama_cloud_enabled", return_value=True),
				patch("final_decision.is_gemini_prediction_strategy_enabled", return_value=True),
				patch("final_decision.is_scalping_strategy_enabled", return_value=False),
				patch("final_decision.is_quant_strategy_enabled", return_value=False),
				patch("final_decision.is_parallel_strategy_enabled", return_value=False),
				patch("final_decision.is_reversal_strategy_enabled", return_value=False),
				patch("final_decision.get_open_positions", return_value=[]),
				patch("final_decision.get_account_state", return_value={
					"balance_cap": 5000.0,
					"balance": 5000.0,
					"equity": 5000.0,
					"margin_free": 4500.0,
					"raw_margin_free": 4500.0,
					"margin_percent": 90.0,
				}),
				patch("final_decision.count_successful_trades", return_value=0),
				patch("final_decision.load_predictions", return_value=predictions),
				patch(
					"final_decision._resolve_ollama_cloud_advisory_candidates",
					return_value=[],
				) as ollama_advisory,
				patch(
					"final_decision._resolve_gemini_advisory_candidates",
					return_value=[gemini_candidate],
				) as gemini_advisory,
				patch("final_decision._attempt_strategy_trade", side_effect=[False, True]) as attempt_trade,
			):
				result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertTrue(result)
		ollama_advisory.assert_called_once()
		self.assertEqual(ollama_advisory.call_args.kwargs["predictions"], predictions)
		gemini_advisory.assert_called_once()
		self.assertEqual(gemini_advisory.call_args.kwargs["predictions"], predictions)
		self.assertEqual(attempt_trade.call_args_list[0].kwargs["profile"].label, "ollama_cloud")
		profile = attempt_trade.call_args_list[1].kwargs["profile"]
		self.assertEqual(profile.label, "gemini_prediction")
		self.assertEqual(profile.context.strategy_id, "gemini_prediction")
		self.assertEqual(profile.context.magic, 234700)
		self.assertEqual(profile.source_folder, service_folder / "ollama" / "source")
		self.assertEqual(attempt_trade.call_args_list[1].kwargs["predictions_folder"], predictions_folder)
		self.assertEqual(attempt_trade.call_args_list[1].kwargs["candidates"][0].source, "gemini_live_advisory")

	@patch.dict(os.environ, {"MT5_MAX_OPEN_POSITIONS": "17"}, clear=False)
	@patch("final_decision.is_scalping_strategy_enabled", return_value=False)
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	@patch("final_decision.get_open_positions", return_value=[{"symbol": f"SYM{index}", "type": "BUY", "volume": 0.01, "pnl": 0.0} for index in range(17)])
	def test_position_limit_skips_decision_cycle_before_loading_predictions(
		self,
		_mock_get_open_positions,
		mock_load_predictions,
		mock_get_account_state,
		_mock_scalping_enabled,
	) -> None:
		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			with open(service_folder / "trade_logs" / "trade_decision_audit.csv", "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))

		self.assertFalse(result)
		mock_load_predictions.assert_not_called()
		mock_get_account_state.assert_not_called()
		self.assertEqual(audit_rows[-1]["reason"], "global_max_open_positions_reached")

	@patch("final_decision.estimate_order_profit")
	@patch("final_decision.get_symbol_info")
	@patch("final_decision.get_current_price")
	def test_cfd_tp_is_adjusted_to_cover_modeled_fee(
		self,
		mock_get_current_price,
		mock_get_symbol_info,
		mock_estimate_order_profit,
	) -> None:
		mock_get_current_price.return_value = 100.0
		mock_get_symbol_info.return_value = type("SymbolInfo", (), {"digits": 2})()

		def _estimate_profit(symbol, action, volume, open_price, close_price):
			return close_price - open_price

		mock_estimate_order_profit.side_effect = _estimate_profit

		lot_size, take_profit = _resolve_trade_parameters(
			gemini_full_control_mode=True,
			gemini_lot_size=0.01,
			gemini_take_profit=100.05,
			account_state={},
			symbol="JP225_ecn",
			action="BUY",
			symbol_is_crypto=False,
			symbol_is_cfd=True,
		)

		self.assertEqual(lot_size, 0.01)
		self.assertEqual(take_profit, 100.2)

	@patch("final_decision.estimate_order_profit")
	@patch("final_decision.get_symbol_info")
	@patch("final_decision.get_current_price")
	def test_cfd_tp_is_disabled_when_no_safe_target_exists(
		self,
		mock_get_current_price,
		mock_get_symbol_info,
		mock_estimate_order_profit,
	) -> None:
		mock_get_current_price.return_value = 100.0
		mock_get_symbol_info.return_value = type("SymbolInfo", (), {"digits": 2})()
		mock_estimate_order_profit.return_value = 0.05

		lot_size, take_profit = _resolve_trade_parameters(
			gemini_full_control_mode=True,
			gemini_lot_size=0.01,
			gemini_take_profit=100.05,
			account_state={},
			symbol="JP225_ecn",
			action="BUY",
			symbol_is_crypto=False,
			symbol_is_cfd=True,
		)

		self.assertEqual(lot_size, 0.01)
		self.assertIsNone(take_profit)

	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_trade_failure_excludes_symbol_and_retries_with_next_prediction(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_validate_trend_following_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [
			{"symbol": "JP225_ecn", "BUY": 60, "SELL": 30},
			{"symbol": "US30_ecn", "BUY": 55, "SELL": 25},
		]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 839.84,
			"raw_margin_free": 1000.00,
			"margin_percent": 19.62,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 123
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=102.0,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.side_effect = [False, True]

		def _decision_side_effect(predictions, open_positions, account_state, gemini_config, excluded_symbols=None, **kwargs):
			return json.dumps(
				{
					"recommended_symbol": "JP225_ecn",
					"action": "BUY",
					"lot_size": 0.01,
					"take_profit": 60000.0,
					"reasoning": "first",
				}
			)

		mock_ask_gemini_final_decision.side_effect = _decision_side_effect

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertTrue(result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 1)
		self.assertEqual(mock_execute_trade.call_count, 2)
		first_call = mock_execute_trade.call_args_list[0]
		second_call = mock_execute_trade.call_args_list[1]
		self.assertEqual(first_call.args[0], "JP225_ecn")
		self.assertEqual(second_call.args[0], "US30_ecn")

	@patch.dict(
		os.environ,
		{
			"PRIMARY_MAX_OPEN_POSITIONS": "0",
			"PRIMARY_MAX_TRADES_PER_DAY": "0",
			"PRIMARY_MAX_TRADES_PER_SYMBOL_PER_DAY": "0",
		},
		clear=False,
	)
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_zero_limits_disable_profile_position_and_trade_caps(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_validate_trend_following_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20}]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 839.84,
			"raw_margin_free": 1000.00,
			"margin_percent": 19.62,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 123
		mock_count_successful_trades_today.return_value = 99
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=1.11,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"lot_size": 0.01,
				"take_profit": 1.11,
				"reasoning": "go",
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertTrue(result)
		self.assertEqual(mock_execute_trade.call_count, 1)

	@patch.dict(
		os.environ,
		{
			"SYMBOL_TRADE_COOLDOWN_MINUTES": "60",
		},
		clear=False,
	)
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_symbol_cooldown_excludes_recent_symbol_and_uses_next_candidate(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_validate_trend_following_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [
			{"symbol": "VIX_ecn", "BUY": 60, "SELL": 20},
			{"symbol": "US30_ecn", "BUY": 55, "SELL": 25},
		]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 839.84,
			"raw_margin_free": 1000.00,
			"margin_percent": 19.62,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 6
		mock_count_successful_trades_today.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=35000.0,
			lot_size=0.01,
		)
		def _recent_trades_side_effect(service_folder, *, strategy_id=None, symbol=None, lookback=None, now_utc=None):
			return 1 if symbol == "VIX_ecn" else 0

		mock_count_successful_trades_since.side_effect = _recent_trades_side_effect
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True

		def _decision_side_effect(predictions, open_positions, account_state, gemini_config, excluded_symbols=None, **kwargs):
			return json.dumps(
				{
					"recommended_symbol": "VIX_ecn",
					"action": "BUY",
					"lot_size": 0.01,
					"take_profit": 100.0,
					"reasoning": "first",
				}
			)

		mock_ask_gemini_final_decision.side_effect = _decision_side_effect

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertTrue(result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 1)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.args[0], "US30_ecn")

	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_multiple_gemini_candidates_are_tried_before_local_ranking(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_validate_trend_following_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [
			{"symbol": "GBPUSD_ecn", "BUY": 65, "SELL": 20},
			{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20},
			{"symbol": "USDJPY_ecn", "BUY": 25, "SELL": 58},
		]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 1200.00,
			"raw_margin_free": 1200.00,
			"margin_percent": 24.0,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 10
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}

		def _validation_side_effect(symbol, action, market_data):
			if symbol == "EURUSD_ecn":
				return SimpleNamespace(allowed=False, reason_codes=["spread_above_limit"], regime_state="trend", metrics={})
			return SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})

		mock_validate_trend_following_signal.side_effect = _validation_side_effect
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=1.11,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "first choice",
				"candidates": [
					{"symbol": "EURUSD_ecn", "action": "BUY", "reasoning": "top"},
					{"symbol": "USDJPY_ecn", "action": "SELL", "reasoning": "fallback"},
				],
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			audit_file = service_folder / "trade_logs" / "trade_decision_audit.csv"
			with open(audit_file, "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))

		self.assertTrue(result)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.args[0], "USDJPY_ecn")
		self.assertTrue(any(row["symbol"] == "EURUSD_ecn" and row["candidate_queue"] == "gemini_live" and row["candidate_rank"] == "1" for row in audit_rows))
		self.assertTrue(any(row["symbol"] == "USDJPY_ecn" and row["candidate_queue"] == "gemini_live" and row["candidate_rank"] == "2" for row in audit_rows))

	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_local_ranking_runs_after_all_gemini_candidates_fail_validation(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_validate_trend_following_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [
			{"symbol": "GBPUSD_ecn", "BUY": 70, "SELL": 15},
			{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20},
			{"symbol": "USDJPY_ecn", "BUY": 25, "SELL": 58},
		]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 1200.00,
			"raw_margin_free": 1200.00,
			"margin_percent": 24.0,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 10
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}

		def _validation_side_effect(symbol, action, market_data):
			if symbol in {"EURUSD_ecn", "USDJPY_ecn"}:
				return SimpleNamespace(allowed=False, reason_codes=["spread_above_limit"], regime_state="trend", metrics={})
			return SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})

		mock_validate_trend_following_signal.side_effect = _validation_side_effect
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=1.11,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "first choice",
				"candidates": [
					{"symbol": "EURUSD_ecn", "action": "BUY", "reasoning": "top"},
					{"symbol": "USDJPY_ecn", "action": "SELL", "reasoning": "fallback"},
				],
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			audit_file = service_folder / "trade_logs" / "trade_decision_audit.csv"
			with open(audit_file, "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))

		self.assertTrue(result)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.args[0], "GBPUSD_ecn")
		self.assertTrue(any(row["symbol"] == "GBPUSD_ecn" and row["candidate_queue"] == "local" for row in audit_rows))

	@patch.dict(
		os.environ,
		{
			"GEMINI_ADVISORY_MAX_CANDIDATES": "3",
		},
		clear=False,
	)
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_gemini_candidate_limit_falls_back_to_local_after_three_attempts(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_validate_trend_following_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [
			{"symbol": "GBPUSD_ecn", "BUY": 72, "SELL": 10},
			{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20},
			{"symbol": "USDJPY_ecn", "BUY": 25, "SELL": 58},
			{"symbol": "AUDUSD_ecn", "BUY": 58, "SELL": 25},
			{"symbol": "NZDUSD_ecn", "BUY": 57, "SELL": 22},
		]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 1200.00,
			"raw_margin_free": 1200.00,
			"margin_percent": 24.0,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 10
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}

		def _validation_side_effect(symbol, action, market_data):
			if symbol in {"EURUSD_ecn", "USDJPY_ecn", "AUDUSD_ecn"}:
				return SimpleNamespace(allowed=False, reason_codes=["spread_above_limit"], regime_state="trend", metrics={})
			return SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})

		mock_validate_trend_following_signal.side_effect = _validation_side_effect
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=1.11,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "first choice",
				"candidates": [
					{"symbol": "EURUSD_ecn", "action": "BUY", "reasoning": "top"},
					{"symbol": "USDJPY_ecn", "action": "SELL", "reasoning": "fallback 2"},
					{"symbol": "AUDUSD_ecn", "action": "BUY", "reasoning": "fallback 3"},
					{"symbol": "NZDUSD_ecn", "action": "BUY", "reasoning": "fallback 4 should be ignored"},
				],
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			audit_file = service_folder / "trade_logs" / "trade_decision_audit.csv"
			snapshot_file = service_folder / "trade_logs" / "trade_decision_snapshot.csv"
			with open(audit_file, "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))
			with open(snapshot_file, "r", encoding="utf-8", newline="") as handle:
				snapshot_rows = list(csv.DictReader(handle))
			snapshot_by_label = {row["strategy_label"]: row for row in snapshot_rows}

		self.assertTrue(result)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.args[0], "GBPUSD_ecn")
		self.assertFalse(any(row["symbol"] == "NZDUSD_ecn" and row["candidate_queue"].startswith("gemini") for row in audit_rows))
		self.assertTrue(any(row["symbol"] == "GBPUSD_ecn" and row["candidate_queue"] == "local" for row in audit_rows))
		self.assertTrue(
			any(
				row["reason"] == "gemini_candidates_exhausted_local_fallback"
				and row["stage"] == "queue_transition"
				for row in audit_rows
			)
		)
		self.assertEqual(snapshot_by_label["primary"]["transition_stage"], "queue_transition")
		self.assertEqual(snapshot_by_label["primary"]["transition_reason"], "gemini_candidates_exhausted_local_fallback")
		self.assertEqual(
			snapshot_by_label["primary"]["transition_reason_cs"],
			"Gemini kandidati byli vycerpani a strategie presla na lokalni fallback.",
		)
		self.assertIn("Gemini kandidati byli vycerpani", snapshot_by_label["primary"]["transition_summary_cs"])

	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_same_state_reuses_cached_gemini_advisory(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20}]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 839.84,
			"raw_margin_free": 1000.00,
			"margin_percent": 19.62,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 5
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_can_activate_parallel_strategy.return_value = False
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="trend", metrics={})
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="range", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=25.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=1.11,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "cached",
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			first_result = make_final_trading_decision(predictions_folder, service_folder)
			second_result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertTrue(first_result)
		self.assertTrue(second_result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 1)
		self.assertEqual(mock_execute_trade.call_count, 2)

	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_reversal_pattern_signal")
	@patch("final_decision.can_activate_reversal_strategy")
	@patch("final_decision.is_reversal_strategy_enabled")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_parallel_strategy_executes_when_primary_signal_is_rejected(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_is_reversal_strategy_enabled,
		mock_can_activate_reversal_strategy,
		mock_validate_reversal_pattern_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20}]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 839.84,
			"raw_margin_free": 1000.00,
			"margin_percent": 19.62,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 5
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_can_activate_parallel_strategy.return_value = True
		mock_is_reversal_strategy_enabled.return_value = False
		mock_can_activate_reversal_strategy.return_value = False
		mock_validate_trend_following_signal.return_value = SimpleNamespace(
			allowed=False,
			reason_codes=["adx_below_threshold"],
			regime_state="range",
			metrics={},
		)
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(
			allowed=True,
			reason_codes=[],
			regime_state="range",
			metrics={},
		)
		mock_validate_reversal_pattern_signal.return_value = SimpleNamespace(
			allowed=False,
			reason_codes=["unused"],
			regime_state="reversal",
			metrics={},
		)
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=17.5,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=101.5,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "fallback",
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			audit_file = service_folder / "trade_logs" / "trade_decision_audit.csv"
			snapshot_file = service_folder / "trade_logs" / "trade_decision_snapshot.csv"
			parallel_status_file = service_folder / "trade_logs" / "parallel_strategy_status.csv"
			decision_log_file = service_folder / "trade_logs" / "decision_log.jsonl"
			with open(audit_file, "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))
			with open(snapshot_file, "r", encoding="utf-8", newline="") as handle:
				snapshot_rows = list(csv.DictReader(handle))
			with open(parallel_status_file, "r", encoding="utf-8", newline="") as handle:
				parallel_status_rows = list(csv.DictReader(handle))
			with open(decision_log_file, "r", encoding="utf-8") as handle:
				decision_log_rows = [json.loads(line) for line in handle if line.strip()]
			snapshot_by_label = {row["strategy_label"]: row for row in snapshot_rows}

		self.assertTrue(result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 1)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.kwargs["strategy_id"], "parallel_mean_reversion")
		self.assertTrue(audit_rows)
		self.assertTrue(parallel_status_rows)
		self.assertTrue(any(row["strategy_id"] == "gemini_primary" and row["reason"] == "signal_rejected" for row in audit_rows))
		self.assertTrue(any(row["strategy_id"] == "parallel_mean_reversion" and row["trade_executed"] == "True" for row in audit_rows))
		self.assertEqual(snapshot_by_label["primary"]["reason"], "signal_rejected")
		self.assertEqual(snapshot_by_label["parallel"]["trade_executed"], "True")
		self.assertIn("candidate_queue", parallel_status_rows[0])
		self.assertIn("candidate_rank", parallel_status_rows[0])
		self.assertTrue(any(row.get("event") == "candidate_queue_built" for row in decision_log_rows))

	@patch.dict(
		os.environ,
		{
			"PRIMARY_STRATEGY_ACTIVATION_MARGIN_PERCENT": "20",
			"PARALLEL_STRATEGY_ACTIVATION_MARGIN_DELTA_PERCENT": "5",
		},
		clear=False,
	)
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_reversal_pattern_signal")
	@patch("final_decision.can_activate_reversal_strategy")
	@patch("final_decision.is_reversal_strategy_enabled")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_primary_is_skipped_below_20_percent_while_parallel_can_trade(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_is_reversal_strategy_enabled,
		mock_can_activate_reversal_strategy,
		mock_validate_reversal_pattern_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20}]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 5000.0,
			"equity": 3510.64,
			"margin_free": 316.09,
			"raw_margin_free": 845.95,
			"margin_percent": 6.32,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 5
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_can_activate_parallel_strategy.return_value = True
		mock_is_reversal_strategy_enabled.return_value = False
		mock_can_activate_reversal_strategy.return_value = False
		mock_validate_trend_following_signal.return_value = SimpleNamespace(
			allowed=True,
			reason_codes=[],
			regime_state="trend",
			metrics={},
		)
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(
			allowed=True,
			reason_codes=[],
			regime_state="range",
			metrics={},
		)
		mock_validate_reversal_pattern_signal.return_value = SimpleNamespace(
			allowed=False,
			reason_codes=["unused"],
			regime_state="reversal",
			metrics={},
		)
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=17.5,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=101.5,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "fallback",
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			audit_file = service_folder / "trade_logs" / "trade_decision_audit.csv"
			with open(audit_file, "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))

		self.assertTrue(result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 0)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.kwargs["strategy_id"], "parallel_mean_reversion")
		self.assertEqual(mock_validate_trend_following_signal.call_count, 0)
		self.assertEqual(mock_validate_mean_reversion_signal.call_count, 1)
		self.assertTrue(any(row["strategy_id"] == "gemini_primary" and row["reason"] == "activation_margin_below_threshold" for row in audit_rows))

	@patch.dict(os.environ, {"REVERSAL_STRATEGY_ENABLED": "true"}, clear=False)
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_reversal_pattern_signal")
	@patch("final_decision.can_activate_reversal_strategy")
	@patch("final_decision.is_reversal_strategy_enabled")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_reversal_strategy_executes_when_primary_and_parallel_reject(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_is_reversal_strategy_enabled,
		mock_can_activate_reversal_strategy,
		mock_validate_reversal_pattern_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = [{"symbol": "EURUSD_ecn", "BUY": 60, "SELL": 20}]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 4280.60,
			"equity": 3201.53,
			"margin_free": 839.84,
			"raw_margin_free": 1000.00,
			"margin_percent": 19.62,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 5
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_can_activate_parallel_strategy.return_value = True
		mock_validate_trend_following_signal.return_value = SimpleNamespace(
			allowed=False,
			reason_codes=["adx_below_threshold"],
			regime_state="range",
			metrics={},
		)
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(
			allowed=False,
			reason_codes=["close_not_below_lower_band"],
			regime_state="range",
			metrics={},
		)
		mock_is_reversal_strategy_enabled.return_value = True
		mock_can_activate_reversal_strategy.return_value = True
		mock_validate_reversal_pattern_signal.return_value = SimpleNamespace(
			allowed=True,
			reason_codes=[],
			regime_state="reversal",
			metrics={},
		)
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=17.5,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=101.5,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True
		mock_ask_gemini_final_decision.return_value = json.dumps(
			{
				"recommended_symbol": "EURUSD_ecn",
				"action": "BUY",
				"reasoning": "fallback",
			}
		)

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)
			audit_file = service_folder / "trade_logs" / "trade_decision_audit.csv"
			reversal_status_file = service_folder / "trade_logs" / "reversal_strategy_status.csv"
			with open(audit_file, "r", encoding="utf-8", newline="") as handle:
				audit_rows = list(csv.DictReader(handle))
			with open(reversal_status_file, "r", encoding="utf-8", newline="") as handle:
				reversal_status_rows = list(csv.DictReader(handle))

		self.assertTrue(result)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.kwargs["strategy_id"], "reversal_pattern")
		self.assertTrue(reversal_status_rows)
		self.assertTrue(any(row["strategy_id"] == "parallel_mean_reversion" and row["reason"] == "signal_rejected" for row in audit_rows))
		self.assertTrue(any(row["strategy_id"] == "reversal_pattern" and row["trade_executed"] == "True" for row in audit_rows))

	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_quant_signal")
	@patch("final_decision.can_activate_quant_strategy")
	@patch("final_decision.is_quant_strategy_enabled")
	@patch("final_decision._build_quant_ranked_candidates")
	@patch("final_decision.validate_reversal_pattern_signal")
	@patch("final_decision.can_activate_reversal_strategy")
	@patch("final_decision.is_reversal_strategy_enabled")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_quant_strategy_can_trade_without_ai_predictions(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_is_reversal_strategy_enabled,
		mock_can_activate_reversal_strategy,
		mock_validate_reversal_pattern_signal,
		mock_build_quant_ranked_candidates,
		mock_is_quant_strategy_enabled,
		mock_can_activate_quant_strategy,
		mock_validate_quant_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
	) -> None:
		mock_load_predictions.return_value = []
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 5000.0,
			"equity": 4200.0,
			"margin_free": 1400.0,
			"raw_margin_free": 1400.0,
			"margin_percent": 28.0,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 0
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_ask_gemini_final_decision.return_value = None
		mock_can_activate_parallel_strategy.return_value = False
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="trend", metrics={})
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="range", metrics={})
		mock_is_reversal_strategy_enabled.return_value = False
		mock_can_activate_reversal_strategy.return_value = False
		mock_validate_reversal_pattern_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="reversal", metrics={})
		mock_build_quant_ranked_candidates.return_value = [
			RankedCandidate(symbol="EURUSD_ecn", action="BUY", source="quant_signal_ranking_candidate_1", score=4.8)
		]
		mock_is_quant_strategy_enabled.return_value = True
		mock_can_activate_quant_strategy.return_value = True
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_validate_quant_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="quant", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = SimpleNamespace(
			risk_usd=12.0,
			synthetic_stop_price=99.0,
			synthetic_stop_distance=1.0,
			take_profit_price=101.4,
			lot_size=0.01,
		)
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = True

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertTrue(result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 0)
		self.assertEqual(mock_execute_trade.call_count, 1)
		self.assertEqual(mock_execute_trade.call_args.kwargs["strategy_id"], "quant_math")

	@patch("final_decision._log_trade_decision_audit")
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_quant_signal")
	@patch("final_decision.can_activate_quant_strategy")
	@patch("final_decision.is_quant_strategy_enabled")
	@patch("final_decision._build_quant_ranked_candidates")
	@patch("final_decision.validate_reversal_pattern_signal")
	@patch("final_decision.can_activate_reversal_strategy")
	@patch("final_decision.is_reversal_strategy_enabled")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_quant_strategy_logs_activation_gate_failure_before_candidate_state(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_is_reversal_strategy_enabled,
		mock_can_activate_reversal_strategy,
		mock_validate_reversal_pattern_signal,
		mock_build_quant_ranked_candidates,
		mock_is_quant_strategy_enabled,
		mock_can_activate_quant_strategy,
		mock_validate_quant_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
		mock_log_trade_decision_audit,
	) -> None:
		mock_load_predictions.return_value = []
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 5000.0,
			"equity": 4200.0,
			"margin_free": 1400.0,
			"raw_margin_free": 1400.0,
			"margin_percent": 28.0,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 0
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_ask_gemini_final_decision.return_value = None
		mock_can_activate_parallel_strategy.return_value = False
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="trend", metrics={})
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="range", metrics={})
		mock_is_reversal_strategy_enabled.return_value = False
		mock_can_activate_reversal_strategy.return_value = False
		mock_validate_reversal_pattern_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="reversal", metrics={})
		mock_build_quant_ranked_candidates.return_value = [
			RankedCandidate(symbol="EURUSD_ecn", action="BUY", source="quant_signal_ranking_candidate_1", score=4.8)
		]
		mock_is_quant_strategy_enabled.return_value = True
		mock_can_activate_quant_strategy.return_value = False
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_validate_quant_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="quant", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = None
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = False

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertFalse(result)
		self.assertEqual(mock_ask_gemini_final_decision.call_count, 0)
		self.assertFalse(any(call.kwargs.get("reason") == "no_quant_candidates" for call in mock_log_trade_decision_audit.call_args_list))
		self.assertTrue(any(call.kwargs.get("strategy_label") == "quant" and call.kwargs.get("reason") == "activation_gate_not_satisfied" for call in mock_log_trade_decision_audit.call_args_list))

	@patch("final_decision._log_trade_decision_audit")
	@patch("final_decision.execute_trade")
	@patch("final_decision.validate_symbol")
	@patch("final_decision.calculate_synthetic_risk_plan")
	@patch("final_decision.validate_quant_signal")
	@patch("final_decision.can_activate_quant_strategy")
	@patch("final_decision.is_quant_strategy_enabled")
	@patch("final_decision._build_quant_ranked_candidates")
	@patch("final_decision.validate_reversal_pattern_signal")
	@patch("final_decision.can_activate_reversal_strategy")
	@patch("final_decision.is_reversal_strategy_enabled")
	@patch("final_decision.validate_mean_reversion_signal")
	@patch("final_decision.validate_trend_following_signal")
	@patch("final_decision.can_activate_parallel_strategy")
	@patch("final_decision._load_market_data_for_symbol")
	@patch("final_decision.ask_gemini_final_decision")
	@patch("final_decision.count_successful_trades_since")
	@patch("final_decision.count_successful_trades_today")
	@patch("final_decision.count_successful_trades")
	@patch("final_decision._load_gemini_api_config")
	@patch("final_decision.get_open_positions")
	@patch("final_decision.get_account_state")
	@patch("final_decision.load_predictions")
	def test_quant_strategy_logs_no_candidates_only_after_gate_passes(
		self,
		mock_load_predictions,
		mock_get_account_state,
		mock_get_open_positions,
		mock_load_gemini_api_config,
		mock_count_successful_trades,
		mock_count_successful_trades_today,
		mock_count_successful_trades_since,
		mock_ask_gemini_final_decision,
		mock_load_market_data_for_symbol,
		mock_can_activate_parallel_strategy,
		mock_validate_trend_following_signal,
		mock_validate_mean_reversion_signal,
		mock_is_reversal_strategy_enabled,
		mock_can_activate_reversal_strategy,
		mock_validate_reversal_pattern_signal,
		mock_build_quant_ranked_candidates,
		mock_is_quant_strategy_enabled,
		mock_can_activate_quant_strategy,
		mock_validate_quant_signal,
		mock_calculate_synthetic_risk_plan,
		mock_validate_symbol,
		mock_execute_trade,
		mock_log_trade_decision_audit,
	) -> None:
		mock_load_predictions.return_value = [{"symbol": "EURUSD_ecn", "BUY": 62.0, "SELL": 18.0, "HOLD": 20.0}]
		mock_get_account_state.return_value = {
			"balance_cap": 5000.0,
			"balance": 5000.0,
			"equity": 4200.0,
			"margin_free": 1400.0,
			"raw_margin_free": 1400.0,
			"margin_percent": 28.0,
		}
		mock_get_open_positions.return_value = []
		mock_load_gemini_api_config.return_value = SimpleNamespace(
			credentials_path="C:/vertex/service-account.json",
			project="demo-project",
			region="europe-west4",
			model="gemini-2.5-flash",
			fallback_models=("gemini-2.5-flash",),
		)
		mock_count_successful_trades.return_value = 0
		mock_count_successful_trades_today.return_value = 0
		mock_count_successful_trades_since.return_value = 0
		mock_ask_gemini_final_decision.return_value = None
		mock_can_activate_parallel_strategy.return_value = False
		mock_validate_trend_following_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="trend", metrics={})
		mock_validate_mean_reversion_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="range", metrics={})
		mock_is_reversal_strategy_enabled.return_value = False
		mock_can_activate_reversal_strategy.return_value = False
		mock_validate_reversal_pattern_signal.return_value = SimpleNamespace(allowed=False, reason_codes=["unused"], regime_state="reversal", metrics={})
		mock_build_quant_ranked_candidates.return_value = []
		mock_is_quant_strategy_enabled.return_value = True
		mock_can_activate_quant_strategy.return_value = True
		mock_load_market_data_for_symbol.return_value = {"oscillators": {}, "candles": {}}
		mock_validate_quant_signal.return_value = SimpleNamespace(allowed=True, reason_codes=[], regime_state="quant", metrics={})
		mock_calculate_synthetic_risk_plan.return_value = None
		mock_validate_symbol.return_value = (True, "")
		mock_execute_trade.return_value = False

		with tempfile.TemporaryDirectory() as temp_dir:
			predictions_folder = Path(temp_dir) / "predikce"
			service_folder = Path(temp_dir) / "service"
			predictions_folder.mkdir(parents=True, exist_ok=True)

			result = make_final_trading_decision(predictions_folder, service_folder)

		self.assertFalse(result)
		self.assertTrue(any(call.kwargs.get("strategy_label") == "quant" and call.kwargs.get("reason") == "no_quant_candidates" for call in mock_log_trade_decision_audit.call_args_list))


if __name__ == "__main__":
	unittest.main()