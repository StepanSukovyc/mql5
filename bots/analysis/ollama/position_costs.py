"""Helpers for costs recorded in MetaTrader position deal history."""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import MetaTrader5 as mt5

from trade_outcomes import get_recorded_position_charged_costs


def _sum_deal_costs(deals: Any) -> float:
	return round(
		sum(
			float(getattr(deal, "commission", 0.0) or 0.0)
			+ float(getattr(deal, "fee", 0.0) or 0.0)
			for deal in deals
		),
		2,
	)


def get_position_charged_costs(position: Any) -> float:
	position_id = int(
		getattr(position, "identifier", 0) or getattr(position, "ticket", 0) or 0
	)
	if position_id <= 0:
		raise ValueError("Cannot load deal costs for a position without a valid identifier")

	deals = mt5.history_deals_get(position=position_id)
	position_filter_error = mt5.last_error() if not deals else None
	if deals:
		return _sum_deal_costs(deals)

	position_time = getattr(position, "time", None)
	try:
		opened_at = float(position_time)
		if not math.isfinite(opened_at) or opened_at <= 0:
			raise ValueError("invalid position open time")
		# Include room for MT5 server timestamps that differ from UTC.
		start = datetime.fromtimestamp(
			opened_at, tz=timezone.utc
		) - timedelta(hours=24)
	except (OSError, OverflowError, TypeError, ValueError) as exc:
		raise RuntimeError(
			f"Cannot load deal costs for position {position_id}: "
			f"position-filter result was empty or failed "
			f"({position_filter_error}); invalid position open time {position_time!r}"
		) from exc

	end = datetime.now(timezone.utc)
	if start >= end:
		raise RuntimeError(
			f"Cannot load deal costs for position {position_id}: "
			f"position-filter result was empty or failed "
			f"({position_filter_error}); position open time is in the future"
		)

	history = mt5.history_deals_get(start, end)
	if history is None:
		raise RuntimeError(
			f"Failed to get deal costs for position {position_id}: "
			f"position filter error={position_filter_error}; "
			f"time-range query error={mt5.last_error()}"
		)

	position_deals = tuple(
		deal
		for deal in history
		if getattr(deal, "position_id", None) == position_id
	)
	if not position_deals:
		service_folder = os.environ.get("SERVICE_DEST_FOLDER", "").strip()
		if service_folder:
			try:
				costs = get_recorded_position_charged_costs(
					Path(service_folder), position, now_utc=end,
				)
			except RuntimeError as exc:
				raise RuntimeError(
					f"No deal history returned for position {position_id}; "
					f"position-filter last_error={position_filter_error}; "
					f"time-range deals={len(history)}; recorded costs unavailable: {exc}"
				) from exc
			logging.getLogger(__name__).warning(
				"MT5 deal history missing for position %s (ticket=%s, symbol=%s); "
				"using confirmed recorded commission/fee %.2f for unchanged position",
				position_id, getattr(position, "ticket", None),
				getattr(position, "symbol", None), costs,
			)
			return costs
		raise RuntimeError(
			f"No deal history returned for position {position_id} "
			f"after position-filter and time-range queries; "
			f"position-filter last_error={position_filter_error}"
		)

	return _sum_deal_costs(position_deals)
