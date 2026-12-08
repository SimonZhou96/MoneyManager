from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

from potential_analysis.macro_timeseries import MacroCache
from web import index_outlook
from web.published_index_forecasts import latest_forecasts, publish, report_id


class PublishedIndexForecastTest(TestCase):
    def setUp(self):
        self.enterContext(patch.object(index_outlook, "history_cache", MacroCache()))

    def test_publishes_high_low_once_and_preserves_legacy_report(self):
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        legacy = {"report_id": "index-forecast-sse-2026-12-08", "content": {"index_forecast": {"open": 1, "close": 2}}}
        reports = {legacy["report_id"]: legacy}
        store = Mock()
        store.get.side_effect = reports.get
        store.save.side_effect = lambda report: reports.update({report["report_id"]: report})
        load_bars = Mock(return_value=([{"date": "2026-12-07"}], "fixture"))
        result = {"base_close": 100, "range_forecast": {"high": 102, "low": 97}}
        with patch.object(index_outlook, "estimate_next_range", return_value=result):
            issued = publish(store, now, load_bars, clock=lambda: now)
            self.assertEqual(len(issued), 3)
            self.assertEqual(publish(store, now, load_bars, clock=lambda: now), [])
            session = index_outlook.next_forecast_session("Asia/Shanghai", now)
            shared, _ = index_outlook.generate_next_index_forecast("000001.SS", session, load_bars)
        self.assertEqual(load_bars.call_count, 3)
        self.assertEqual(reports[legacy["report_id"]], legacy)
        forecast = latest_forecasts(store, now)[0]["forecast"]
        self.assertEqual((forecast["high"], forecast["low"]),
                         (shared["range_forecast"]["high"], shared["range_forecast"]["low"]))
        self.assertEqual(forecast["model"], shared["method_version"])
        self.assertEqual(forecast["history_source"], shared["history_source"])
        self.assertNotIn("open", forecast)
        self.assertNotIn("close", forecast)

    def test_market_open_during_fetch_prevents_issuance(self):
        now = datetime(2026, 12, 8, 1, 29, tzinfo=timezone.utc)
        opened = datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc)
        store = Mock()
        store.get.return_value = None
        load_bars = Mock(return_value=([{"date": "2026-12-07"}], "fixture"))
        clock = Mock(side_effect=[now, opened, opened, opened, opened])
        result = {"base_close": 100, "range_forecast": {"high": 102, "low": 97}}
        with patch.object(index_outlook, "estimate_next_range", return_value=result):
            issued = publish(store, now, load_bars, clock=clock)
        self.assertNotIn(report_id("SSE", "2026-12-08"), issued)
        self.assertNotIn(report_id("HSI", "2026-12-08"), issued)
