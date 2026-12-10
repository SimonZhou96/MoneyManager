"""Print the QQQ weekly SMA200 target using completed US trading sessions."""

import argparse
import json
from datetime import datetime, timezone
from math import isclose

import exchange_calendars as calendars
import numpy as np
import pandas as pd
import yfinance as yf


SMA_SESSIONS = 200


def signal_sessions(as_of):
    calendar = calendars.get_calendar("XNYS")
    local_day = pd.Timestamp(as_of.tz_convert("America/New_York").date())
    friday = local_day.to_period("W-FRI").end_time.normalize()
    signal_day = calendar.date_to_session(friday, direction="previous")
    if as_of < calendar.session_close(signal_day):
        signal_day = calendar.date_to_session(friday - pd.Timedelta(weeks=1), direction="previous")
    execution_day = calendar.next_session(signal_day)
    first_day = calendar.session_offset(signal_day, 1 - SMA_SESSIONS)
    return calendar.sessions_in_range(first_day, signal_day), calendar.session_open(execution_day)


def weekly_signal(as_of, load_history, position=None):
    """Derive a target from exactly the last 200 sessions of the completed week."""
    sessions, execution_open = signal_sessions(as_of)
    history = load_history(sessions[0], sessions[-1] + pd.Timedelta(days=1))
    if history.empty or "Close" not in history:
        raise ValueError("QQQ 日线行情为空")
    close = history["Close"].copy()
    close.index = close.index.tz_localize(None).normalize()
    if not close.index.is_unique:
        raise ValueError("QQQ 日线行情有重复日期")
    close = close.reindex(sessions)
    if not np.isfinite(close).all() or (close <= 0).any():
        raise ValueError("QQQ 最近 200 个交易日的复权收盘价不完整")

    last_close = float(close.iloc[-1])
    sma = float(close.mean())
    target = "long" if last_close > sma and not isclose(last_close, sma, rel_tol=1e-12) else "cash"
    action = None
    if position is not None:
        if position == target:
            action = "hold"
        else:
            action = "buy" if target == "long" else "sell"
    return {
        "symbol": "QQQ",
        "signal_date": sessions[-1].date().isoformat(),
        "execution_open_utc": execution_open.isoformat(),
        "execution_open_reached": bool(as_of >= execution_open),
        "adjusted_close": round(last_close, 4),
        "sma200": round(sma, 4),
        "target_position": target,
        "action": action,
    }


def load_qqq_history(start, end):
    return yf.Ticker("QQQ").history(
        start=start.date().isoformat(),
        end=end.date().isoformat(),
        interval="1d",
        auto_adjust=True,
        timeout=10,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--position", choices=("long", "cash"), help="current position for buy/sell/hold output")
    args = parser.parse_args()
    try:
        signal = weekly_signal(pd.Timestamp(datetime.now(timezone.utc)), load_qqq_history, args.position)
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(signal, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
