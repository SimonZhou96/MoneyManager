from datetime import datetime, timezone
from unittest.mock import patch

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from potential_analysis.macro_timeseries import MacroCache
from web import index_outlook
from web.published_index_forecasts import MARKETS, publish, report_id


class MemoryStore:
    def __init__(self):
        self.reports = {}

    def get(self, key):
        return self.reports.get(key)

    def save(self, report):
        self.reports[report["report_id"]] = report


def test_three_market_shadow_archive_and_settlement():
    sessions = {}
    rng = np.random.default_rng(42)
    pairs = {
        "Asia/Shanghai": "XSHG", "Asia/Hong_Kong": "XHKG", "America/New_York": "XNYS",
    }
    for symbol, _, _, zone in MARKETS.values():
        index = calendars.get_calendar(pairs[zone]).sessions_in_range("2022-01-01", "2026-12-08")
        close = 100 * np.exp(np.cumsum(rng.normal(0, .01, len(index))))
        opening = close * np.exp(rng.normal(0, .004, len(index)))
        frame = pd.DataFrame({
            "date": index.strftime("%Y-%m-%d"), "open": opening,
            "high": np.maximum(opening, close) * 1.008,
            "low": np.minimum(opening, close) * .991, "close": close,
        })
        sessions[symbol] = frame

    def loader(symbol, period, *, through):
        return sessions[symbol].loc[lambda frame: frame.date.le(through)].to_dict("records"), "snapshot"

    before = datetime(2026, 12, 7, tzinfo=timezone.utc)
    after = datetime(2026, 12, 8, tzinfo=timezone.utc)
    store = MemoryStore()
    with patch.object(index_outlook, "shadow_cache", MacroCache()), patch.object(index_outlook, "history_cache", MacroCache()):
        assert len(publish(store, before, loader, clock=lambda: before)) == 3
        assert publish(store, before, loader, clock=lambda: before) == []
        assert len(publish(store, after, loader, clock=lambda: after)) == 3
        for market, (symbol, _, _, zone) in MARKETS.items():
            archived = store.get(report_id(market, "2026-12-07"))["content"]["index_forecast"]
            shadow = archived["range_shadow"]
            assert shadow["status"] == "ready"
            assert shadow["interval_80"]["low"] <= shadow["expected_low"] <= shadow["expected_high"] <= shadow["interval_80"]["high"]
            next_report = store.get(report_id(market, "2026-12-08"))["content"]["index_forecast"]
            review = next_report["range_shadow_review"]
            assert review["date"] == "2026-12-07"
            session = index_outlook.next_forecast_session(zone, before)
            manual, _ = index_outlook.generate_next_index_forecast(symbol, session, loader)
            assert manual["range_shadow"] == shadow
            bars, _ = loader(symbol, "10y", through="2026-12-07")
            preceding = {"report_id": "manual", "generated_at": before, "forecast": manual}
            reviewed = index_outlook.evaluate_previous_ranges([preceding], bars, session.calendar)
            assert reviewed[0]["range_shadow_review"] == review
