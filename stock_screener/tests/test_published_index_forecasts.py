from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from potential_analysis.macro_timeseries import MacroCache
from report_store import MySqlReportRepository
from web import index_outlook
from web.index_range_shadow import SHADOW_VERSION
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

    def test_v2_is_market_specific_and_requires_a_ready_har_for_the_target(self):
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        store = Mock()
        store.get.return_value = None
        store.index_range_coverage.return_value = .8

        def generated(symbol, session, *_args, **_kwargs):
            shadow = {"status": "ready", "date": session.target, "model": SHADOW_VERSION,
                      "sigma_forecast": .02, "interval_80": {"low": 95, "high": 105},
                      "expected_high": 103, "expected_low": 98}
            if symbol == "^HSI":
                shadow["status"] = "insufficient_history"
            return {"base_close": 100, "base_date": session.base_date, "range_forecast": {"high": 102, "low": 97},
                    "method_version": "next-session-range-v1", "history_source": "fixture",
                    "range_shadow": shadow}, {"rows": []}

        with patch("web.published_index_forecasts.generate_next_index_forecast", side_effect=generated):
            publish(store, now, Mock(), clock=lambda: now, v2_markets={"SSE", "HSI"})
        sse, hsi, ndx = [call.args[0]["content"]["index_forecast"] for call in store.save.call_args_list]
        self.assertEqual((sse["model"], sse["high"], sse["expected_high"], sse["coverage_252"]),
                         ("next-session-range-v2", 102, 103, .8))
        for forecast in (hsi, ndx):
            self.assertEqual(forecast["model"], "next-session-range-v1")
            self.assertNotIn("coverage_252", forecast)
        store.index_range_coverage.assert_called_once_with("index-range-forecast-sse-", sse["session"], now)

    def test_coverage_counts_only_the_latest_252_distinct_settled_dates(self):
        from unittest.mock import MagicMock

        target = date(2026, 12, 8)
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        rows = [(dict(date=target.isoformat(), har_covered=False), target.isoformat())]
        for offset in range(1, 255):
            day = (target - timedelta(days=offset)).isoformat()
            rows.append((dict(date=day, har_covered=offset <= 251), day))
            if offset == 1:
                rows.append((dict(date=day, har_covered=False), day))
        cursor.__iter__.return_value = iter(rows)
        db = SimpleNamespace(conn=SimpleNamespace(cursor=lambda: cursor))
        coverage = MySqlReportRepository(db).index_range_coverage(
            "index-range-forecast-sse-", target.isoformat(), datetime(2026, 12, 8, tzinfo=timezone.utc))
        self.assertEqual(coverage, 251 / 252)
