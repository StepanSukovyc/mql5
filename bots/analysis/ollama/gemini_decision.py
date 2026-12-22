"""Gemini-specific helpers for loading predictions and requesting a final trade decision."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from gemini_vertex import GeminiVertexRequestError, request_final_decision_json
from instrument_utils import (
	get_base_prediction_threshold,
	get_crypto_prediction_threshold,
	is_crypto_symbol,
	is_symbol_blacklisted,
)


def clean_gemini_response(text: str) -> str:
	"""Clean Gemini response text by removing markdown code fences."""
	text = text.strip()

	if text.startswith("```json"):
		text = text[7:]
	elif text.startswith("```"):
		text = text[3:]

	if text.endswith("```"):
		text = text[:-3]

	return text.strip()


def load_predictions(predictions_folder: Path, *, require_threshold: bool = True) -> List[Dict]:
	"""Load prediction files, optionally retaining predictions below the normal threshold."""
	predictions = []
	base_threshold = get_base_prediction_threshold()
	crypto_threshold = get_crypto_prediction_threshold()
	calendar_service = None
	try:
		from economic_calendar import EconomicCalendarService
		service_folder = Path(os.getenv("SERVICE_DEST_FOLDER", "")) if os.getenv("SERVICE_DEST_FOLDER") else None
		calendar_service = EconomicCalendarService(service_folder)
	except Exception as exc:
		print(f"  ⚠️ Economic calendar candidate filter unavailable: {exc}")

	for pred_file in predictions_folder.glob("*.json"):
		try:
			with open(pred_file, "r", encoding="utf-8") as f:
				content = f.read()

			prediction = json.loads(clean_gemini_response(content))
			buy_pct = prediction.get("BUY", 0)
			sell_pct = prediction.get("SELL", 0)
			symbol = str(prediction.get("symbol", ""))
			if is_symbol_blacklisted(symbol):
				print(f"  ⛔ Excluding {symbol}: MT5_SYMBOL_BLACKLIST")
				continue
			if calendar_service is not None:
				risk = calendar_service.evaluate(symbol)
				if not risk.allow_new_trade:
					print(f"  ⛔ Excluding {symbol}: ECONOMIC_EVENT_BLOCKED")
					continue
			required_threshold = crypto_threshold if is_crypto_symbol(symbol) else base_threshold

			if not require_threshold or buy_pct >= required_threshold or sell_pct >= required_threshold:
				predictions.append(prediction)
		except Exception as exc:
			print(f"  ⚠️  Error loading {pred_file.name}: {exc}")

	return predictions


def _log_final_decision_failure(exc: Exception) -> None:
	status_code = getattr(exc, "status_code", None)
	if not isinstance(status_code, int):
		status_code = None
	error_message = " ".join(str(exc).split())[:1000]
	payload = {
		"timestamp": datetime.now(tz=timezone.utc).isoformat(),
		"event": "final_decision_failed",
		"task": "final_decision",
		"error_type": type(exc).__name__,
		"status_code": status_code,
		"error": error_message,
	}
	service_dest_folder = (os.getenv("SERVICE_DEST_FOLDER") or "").strip()
	log_dir = (
		Path(service_dest_folder) / "trade_logs"
		if service_dest_folder
		else Path(__file__).resolve().parent / "trade_logs"
	)
	try:
		log_dir.mkdir(parents=True, exist_ok=True)
		with open(log_dir / "gemini_decision_failures.jsonl", "a", encoding="utf-8") as handle:
			handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
	except OSError as log_exc:
		print(f"  ⚠️ Gemini decision failure log write failed: {log_exc}")


def ask_gemini_final_decision(
	predictions: List[Dict],
	open_positions: List[Dict],
	account_state: Dict,
	gemini_config,
	excluded_symbols: List[str] = None,
	trade_number: Optional[int] = None,
) -> Optional[str]:
	"""Ask Gemini AI for a final trading decision based on predictions and account state."""
	if excluded_symbols:
		filtered_predictions = [p for p in predictions if p.get("symbol") not in excluded_symbols]
		print(f"  🔍 Excluded {len(excluded_symbols)} symbols: {excluded_symbols}")
		print(f"     Remaining predictions: {len(filtered_predictions)}")

		if not filtered_predictions:
			print("  ⚠️  No predictions left after exclusions")
			return None

		predictions = filtered_predictions

	excluded_note = ""
	if excluded_symbols:
		excluded_note = f"\n\nVYLOUČENÉ SYMBOLY (nevybírej): {', '.join(excluded_symbols)}"

	mode_text = ""
	if trade_number is not None:
		mode_text = (
			f"\n\nREŽIM AKTUÁLNÍHO OBCHODU:\n"
			f"- Pořadí obchodu: #{trade_number}\n"
			f"- V aktualnim advisory rezimu Gemini vybira pouze instrument a smer.\n"
			f"- lot_size a take_profit se ve finalni exekuci pocitaji lokalne."
		)

	crypto_symbols = [str(p.get("symbol")) for p in predictions if is_crypto_symbol(str(p.get("symbol", "")))]
	crypto_note = ""
	if crypto_symbols:
		crypto_note = (
			"\n\nPRAVIDLA PRO CRYPTO INSTRUMENTY:\n"
			f"- Crypto kandidáti v tomto výběru: {', '.join(crypto_symbols)}\n"
			"- Crypto je povoleno, ale pouze při výrazně přesvědčivém signálu.\n"
			"- Pokud je rozdíl mezi BUY a SELL malý nebo je reasoning nejasný, preferuj raději ne-crypto instrument nebo HOLD.\n"
			"- U crypto preferuj menší lot a konzervativnější risk management."
		)

	response_example = json.dumps(
		{
			"recommended_symbol": "SYMBOL_NAME",
			"action": "BUY",
			"reasoning": "Silny trend a cisty BUY bias pri zohledneni otevrenych pozic.",
			"success_probability_percent": 72.0,
			"candidates": [
				{
					"symbol": "SYMBOL_NAME",
					"action": "BUY",
					"reasoning": "Nejsilnejsi trendovy kandidat.",
					"success_probability_percent": 72.0,
				},
				{
					"symbol": "ALTERNATIVE_SYMBOL",
					"action": "SELL",
					"reasoning": "Slabsi alternativa pro fallback.",
					"success_probability_percent": 64.0,
				},
			],
		},
		indent=2,
		ensure_ascii=False,
	)

	prompt = f"""Jsi expert obchodní poradce. Musíš na základě analýzy učinit finální obchodní rozhodnutí.

DOSTUPNÉ INFORMACE:

1. Aktuální stav účtu:
{json.dumps(account_state, indent=2)}

2. Aktuálně otevřené pozice:
{json.dumps(open_positions, indent=2)}

3. Dostupné obchodní predikce (filtrované - pouze ty s BUY/SELL >= 35%):
{json.dumps(predictions, indent=2)}{excluded_note}{mode_text}{crypto_note}

Pole `fundamental_*` a `event_risk_level` jsou pouze doplnkovy kontext. Nikdy nevybirej symbol s `event_risk_level` HIGH; deterministicky filtr takove kandidaty odstranuje pred exekuci.

ÚKOL:
Na základě všech dostupných informací (predikce, otevřené pozice, stav účtu):

		1. Vyber hlavního kandidáta z dostupných predikcí
2. Rozhodni se pro BUY nebo SELL
		3. Stručně zdůvodni rozhodnutí
4. Pokud dávají smysl alternativy, vrať i 2 až 3 seřazené kandidáty pro fallback validaci
5. U hlavního doporučení i každého kandidáta vrať číselné pole `success_probability_percent` v rozsahu 0 až 100. Jde o konzervativní odhad pravděpodobnosti úspěchu obchodu, ne o garantovanou ani statisticky kalibrovanou hodnotu. Neodvozuj ji jen z textu reasoning a při nejistotě ji nepřeháněj.
6. DIVERZIFIKACE: Zohledni existující expozici; stejný symbol můžeš doporučit i při otevřených pozicích, pokud dává smysl směr a portfolio. Deterministický limit počtu pozic na symbol se kontroluje při exekuci.

DŮLEŽITÉ OBCHODNÍ NASTAVENÍ:
- Nejsem intradenní obchodník. Pozice držím často více dní (swing styl).
- Chci ale průběžně generovat zisky na denní bázi.
- Zohledni transakční náklad: za každých 0.01 lot je poplatek 0.10 USD.
- Velikost lotu a take_profit už neřídíš ty; ty vybíráš jen instrument a směr.
- Pravděpodobnost alespoň 70 % může obejít deterministické validátory obchodního signálu, proto ji odhaduj obzvlášť konzervativně. Maržové, rizikové a exekuční kontroly se tím nemění.
- Pole reasoning musí být krátké: maximálně 1 až 2 krátké věty a přibližně do 180 znaků.
- U položek v candidates drž reasoning ještě stručnější, ideálně jedna krátká věta.

Odpověď prosím formátuj POUZE jako JSON bez dalšího textu, v tomto formátu:

{response_example}

Vrať pouze strukturovaný JSON objekt dle předepsaného schématu. Bez markdownu, bez code fence, bez dalšího textu."""

	try:
		print("  📡 Dotazuji Gemini na finální rozhodnutí...")
		decision_json = request_final_decision_json(gemini_config, prompt)
		print("  ✅ Finální rozhodnutí získáno")
		return decision_json

	except GeminiVertexRequestError as exc:
		print("  ℹ️  Finální decision request skončil chybou po všech fallback větvích")
		_log_final_decision_failure(exc)
		print(f"  ❌ HTTP chyba při dotazu na Gemini (status {exc.status_code}): {exc}")
		return None
	except Exception as exc:
		_log_final_decision_failure(exc)
		print(f"  ❌ Chyba při dotazu na Gemini: {exc}")
		return None