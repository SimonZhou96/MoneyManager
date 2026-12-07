"""Use the on-time NQ-only snapshot for the first session of the Nasdaq 100 report."""
import json
import math
import os
from pathlib import Path

import exchange_calendars as calendars
import pandas as pd


def _direction(change):
    return "涨" if change > 0 else "跌" if change < 0 else "持平"


def apply_ndx_premarket(data):
    directory = os.getenv("NDX_FORWARD_FORECAST_DIR")
    if not directory or data["forecast_offset_sessions"] != 0:
        return None
    session = data["sessions"][0]
    try:
        snapshot = json.loads((Path(directory) / f"{session}.json").read_text())
        cutoff = calendars.get_calendar(data["calendar"]).session_open(session) - pd.Timedelta(minutes=10)
        captured = pd.Timestamp(snapshot["captured_at"])
        if (snapshot["session"] != session or snapshot["daily_context"]["NDX"] != data["base_date"]
                or pd.Timestamp(snapshot["cutoff"]) != cutoff
                or not cutoff - pd.Timedelta(minutes=1) <= captured < cutoff):
            return None
        base = float(snapshot["yesterday"])
        opening = float(snapshot["nq_only"]["开盘"])
        closing = float(snapshot["nq_only"]["直接收盘"])
        if not all(math.isfinite(value) and value > 0 for value in (base, opening, closing)):
            return None
        if not math.isclose(base, data["base_close"], abs_tol=.50, rel_tol=0):
            return None
        signal = snapshot["signal"]["直接收盘"]
        if type(signal) is not bool:
            return None
        premarket = {
            "session": session, "captured_at": captured.isoformat(), "checkpoint": snapshot["checkpoint"],
            "previous_close": base, "close_direction": _direction(closing - base),
            "close_change_pct": round((closing / base - 1) * 100, 2), "close_signal": signal,
        }
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None
    forecasts = data["daily_forecasts"]
    forecasts[0] = {**forecasts[0], "open": round(opening, 2), "close": round(closing, 2),
                    "direction": _direction(closing - opening), "direction_evidence": None}
    data["ndx_premarket"] = premarket
    return {"premarket": premarket, "open": forecasts[0]["open"], "close": forecasts[0]["close"]}
