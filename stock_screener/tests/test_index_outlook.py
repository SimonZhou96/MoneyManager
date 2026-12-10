from datetime import datetime
from unittest import TestCase
from unittest.mock import patch

import exchange_calendars as calendars
import numpy as np

from web.index_outlook import (
    _calibrate, _direction_p_value, _historical_paths, _intraday_outlook, direction_metrics, estimate,
    estimate_next_range, evaluate_previous_forecasts, evaluate_previous_ranges, session_dates,
)


class IndexOutlookTest(TestCase):
    def test_report_dates_use_open_and_close_for_each_market(self):
        cases = [
            ("Asia/Shanghai", "2026-12-07T09:29:59+08:00", "2026-12-04", "2026-12-07", 0),
            ("Asia/Shanghai", "2026-12-07T09:30:00+08:00", "2026-12-04", "2026-12-08", 1),
            ("Asia/Shanghai", "2026-12-07T15:00:00+08:00", "2026-12-07", "2026-12-08", 0),
            ("Asia/Hong_Kong", "2026-12-07T15:28:00+08:00", "2026-12-04", "2026-12-08", 1),
            ("Asia/Hong_Kong", "2026-12-07T16:09:59+08:00", "2026-12-04", "2026-12-08", 1),
            ("Asia/Hong_Kong", "2026-12-07T16:10:00+08:00", "2026-12-07", "2026-12-08", 0),
            ("Asia/Hong_Kong", "2026-12-24T12:10:00+08:00", "2026-12-24", "2026-12-28", 0),
            ("America/New_York", "2026-12-07T15:27:00+08:00", "2026-12-04", "2026-12-07", 0),
            ("America/New_York", "2026-11-27T13:01:00-05:00", "2026-11-27", "2026-11-30", 0),
            ("America/New_York", "2026-11-26T15:00:00-05:00", "2026-11-25", "2026-11-27", 0),
        ]
        for zone, instant, base, first_target, expected_offset in cases:
            with self.subTest(zone=zone, instant=instant):
                actual_base, sessions, _, offset = session_dates(zone, datetime.fromisoformat(instant))
                self.assertEqual((actual_base, sessions[0], offset), (base, first_target, expected_offset))
                self.assertEqual(len(sessions), 5)
                self.assertEqual(session_dates(zone, datetime.fromisoformat(instant), horizon=1),
                                 (base, [first_target], session_dates(zone, datetime.fromisoformat(instant))[2],
                                  expected_offset))

    def test_next_range_rolls_forward_at_the_matching_lead(self):
        calendar = calendars.get_calendar("XSHG")
        sessions = calendar.sessions_in_range("2026-06-01", "2026-12-08")
        bars = []
        for i, day in enumerate(sessions[:-2]):
            close = 100 * 1.01 ** i
            bars.append({"date": day.date().isoformat(), "close": close, "high": close * 1.02, "low": close * .98})
        for lead, target in enumerate(sessions[-2:], start=1):
            with self.subTest(lead=lead):
                result = estimate_next_range(bars, target.date().isoformat(), "XSHG")
                forecast = result["range_forecast"]
                self.assertEqual(forecast, {
                    "date": target.date().isoformat(), "high": round(bars[-1]["high"] * 1.01 ** lead, 2),
                    "low": round(bars[-1]["low"] * 1.01 ** lead, 2), "lookback_sessions": 60,
                })
                self.assertEqual(result["range_backtest"]["high_mae"], 0)
                self.assertEqual(result["range_backtest"]["low_mae"], 0)

    def test_range_review_keeps_first_preopen_forecast_and_skips_unrealized_days(self):
        def report(report_id, issued, day, high):
            return {"report_id": report_id, "generated_at": issued,
                    "forecast": {"range_forecast": {"date": day, "high": high, "low": 96}}}
        reports = [
            report("second", "2026-12-07T01:29:59Z", "2026-12-07", 104),
            report("future", "2026-12-07T05:00:00Z", "2026-12-08", 104),
            report("at-open", "2026-12-04T01:30:00Z", "2026-12-04", 104),
            report("first", "2026-12-06T05:00:00Z", "2026-12-07", 101),
        ]
        bars = [{"date": day, "high": 102, "low": 94} for day in ("2026-12-04", "2026-12-07")]
        self.assertEqual(evaluate_previous_ranges(reports, bars, "XSHG"), [{
            "report_id": "first", "date": "2026-12-07", "actual_high": 102, "actual_low": 94,
            "high_error": -1, "low_error": 2,
        }])

    def test_historical_paths_keep_the_correct_horizon_after_skipping_today(self):
        levels = 100 * 1.02 ** np.arange(80)
        quotes = np.repeat(levels[:, None], 4, axis=1)
        regime, atr, move = np.zeros(80), np.full(80, 0.02), np.zeros(80)
        direct, *_ = _historical_paths(79, quotes, regime, atr, move)
        skipped, *_ = _historical_paths(79, quotes, regime, atr, move, offset=1)
        np.testing.assert_array_equal(skipped["historical"][:4], direct["historical"][1:])
        self.assertAlmostEqual(skipped["historical"][-1, 1], round(levels[-1] * 1.02 ** 6, 2))

    def test_daily_points_follow_selected_windows_and_keep_last_close_consistent(self):
        opens = [95, 105, 100, 99, 101]
        bars = [{"open": opens[i % 5], "high": 106, "low": 94, "close": 100} for i in range(252)]
        sessions = ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]

        forecast = estimate(bars, sessions)

        actual = forecast["daily_forecasts"]
        self.assertEqual([item["date"] for item in actual], sessions)
        self.assertEqual([item["open"] for item in actual], [100, 99, 101, 95, 105])
        self.assertEqual([item["direction"] for item in actual], ["方向不明"] * 5)
        self.assertEqual(forecast["reference_close"], actual[-1]["close"])

    def test_calibration_uses_recent_baseline_when_only_one_direction_has_observations(self):
        from datetime import date, timedelta
        bars = [{"date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
                 "open": 99, "high": 103, "low": 97, "close": 100} for i in range(282)]
        sessions = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]

        forecast = estimate(bars, sessions)

        cal = forecast["calibration"]
        self.assertEqual(cal["selected_method"], "recent_intraday")
        self.assertEqual(forecast["forecast_method"], "recent_intraday")
        self.assertEqual(cal["window_count"], 6)
        self.assertEqual(cal["through_date"], bars[-1]["date"])
        self.assertEqual(cal["candidates"]["historical"]["direction_hits"], 30)
        self.assertEqual(cal["candidates"]["historical"]["open_mae"], 0)
        self.assertEqual(cal["candidates"]["last_close"]["open_mae"], 1)
        self.assertEqual(cal["selection_rule"], "insufficient_directions")
        self.assertIsNone(cal["candidates"]["recent_intraday"]["balanced_accuracy_pct"])
        self.assertTrue(all(day["open"] == 99 and day["close"] == 100 for day in forecast["daily_forecasts"]))
        self.assertTrue(all(day["direction"] == "方向不明" for day in forecast["daily_forecasts"]))

    def test_intraday_rules_validate_each_lead_and_respect_skipped_session(self):
        quotes = np.column_stack([np.full(600, 100.), np.resize([99., 101.], 600)])
        direct = _intraday_outlook(quotes, 0)
        skipped = _intraday_outlook(quotes, 1)

        self.assertEqual([signal for signal, _ in direct], ["跌", "涨", "跌", "涨", "跌"])
        self.assertEqual([signal for signal, _ in skipped], ["涨", "跌", "涨", "跌", "涨"])
        self.assertTrue(all(evidence["balanced_accuracy_pct"] == 100 for _, evidence in direct + skipped))

    def test_intraday_reversal_must_work_on_newer_validation_sessions(self):
        quotes = np.column_stack([np.full(600, 100.), np.resize([99., 101.], 600)])
        for origin in range(424, 595, 5):
            quotes[origin + 1, 1] = quotes[origin, 1]

        signal, evidence = _intraday_outlook(quotes, 0)[0]

        self.assertEqual(evidence["method"], "上一日反转")
        self.assertEqual(evidence["balanced_accuracy_pct"], 0)
        self.assertEqual(signal, "方向不明")

    def test_direction_verification_rejects_a_weak_edge(self):
        actual = np.repeat([1, -1], 10)
        predicted = np.tile(np.repeat([1, -1], [6, 4]), 2)
        predicted[-2:] = -1
        predicted[10:12] = -1

        self.assertGreater(direction_metrics(actual, predicted)["balanced_accuracy_pct"], 50)
        self.assertGreater(_direction_p_value(actual, predicted), .05)
        self.assertLess(_direction_p_value(actual, actual), .05)

    def test_direction_metrics_give_up_and_down_equal_weight(self):
        actual = np.array([1, 1, 1, -1, 0])
        predicted = np.array([1, 1, 1, 1, 0])
        result = direction_metrics(actual, predicted)

        self.assertEqual(result["direction_accuracy_pct"], 80)
        self.assertEqual(result["balanced_accuracy_pct"], 50)
        self.assertEqual(result["direction_by_class"]["down"], {"hits": 0, "count": 1, "accuracy_pct": 0})
        self.assertEqual(result["direction_by_class"]["flat"]["accuracy_pct"], 100)

    def test_selection_uses_balanced_accuracy_before_overall_accuracy_and_price_error(self):
        quotes = np.tile([100., 101.], (257, 1))
        quotes[-1, 1] = 99
        up_only = quotes[-5:].copy()
        up_only[-1, 1] = 101
        balanced = np.array([[100., 110.], [100., 110.], [100., 90.], [100., 90.], [100., 90.]])
        candidates = {
            "last_close": np.full((5, 2), 100.),
            "recent_intraday": up_only,
            "historical": balanced,
            "similar": balanced + 10,
            "trend": up_only,
        }

        with patch("web.index_outlook._historical_paths", return_value=(candidates, None, None, 0)):
            result = _calibrate(256, quotes, None, None, None, candidates)

        self.assertEqual(result["selected_method"], "historical")
        self.assertEqual(result["candidates"]["historical"]["balanced_accuracy_pct"], 75)
        self.assertEqual(result["candidates"]["recent_intraday"]["direction_accuracy_pct"], 80)
        self.assertEqual(result["candidates"]["recent_intraday"]["balanced_accuracy_pct"], 50)

    def test_previous_report_evaluation_requires_actual_prices_and_premarket_issuance(self):
        predictions = [
            {"date": day, "open": 99, "close": 103, "direction": "涨"}
            for day in ("2026-12-07", "2026-12-08")
        ]
        report = {"task_date": "2026-12-04", "forecast": {"daily_forecasts": predictions}}
        reports = [
            dict(report, report_id="late", generated_at="2026-12-07T02:00:00Z"),
            dict(report, report_id="valid", generated_at="2026-12-07T01:00:00Z"),
            dict(report, report_id="older", generated_at="2026-12-04T09:00:00Z"),
        ]
        bars = [{"date": "2026-12-07", "open": 100, "close": 102}]

        self.assertEqual(evaluate_previous_forecasts(reports, bars, "XSHG"), [{
            "report_id": "valid", "date": "2026-12-07",
            "actual_open": 100, "actual_close": 102, "actual_direction": "涨",
            "open_error": -1, "close_error": 1, "direction_hit": True,
        }])
        predictions[0]["direction"] = "方向不明"
        self.assertIsNone(evaluate_previous_forecasts(reports, bars, "XSHG")[0]["direction_hit"])


class IndexNewsTrialTest(TestCase):
    def test_capture_uses_new_york_day_and_only_unopened_target(self):
        from datetime import datetime
        from web.index_news_trial import capture, forecast

        cutoff = datetime.fromisoformat("2026-12-04T02:00:00+00:00")
        daily = [{"date": "2026-12-04", "direction": "涨"}]
        official = {"items": [
            {"title": "Local date-only notice", "url": "https://example.com/a", "published_at": "2026-12-03"},
            {"title": "Tomorrow's local date", "url": "https://example.com/b", "published_at": "2026-12-04"},
        ]}
        media = {"items": [
            {"title": "Seen before the cutoff", "url": "https://example.com/c", "seen_at": "2026-12-04T01:30:00Z"}
        ]}
        snapshot = capture(daily, official, media, cutoff)
        self.assertEqual([item["id"] for item in snapshot["news"]], ["official-1", "media-1"])
        self.assertIsNone(forecast(snapshot, {"direction": "跌", "reason": "test", "news_ids": []}, cutoff))
        self.assertIsNone(forecast(snapshot, {"direction": "跌", "reason": "test", "news_ids": ["unseen"]}, cutoff))
        self.assertEqual(forecast(snapshot, {"direction": "涨", "reason": "test", "news_ids": []}, cutoff)["direction"], "涨")
        opened = datetime.fromisoformat(snapshot["opens_at"])
        self.assertIsNone(capture(daily, official, media, opened))
        self.assertIsNone(capture([dict(daily[0], direction="方向不明")], official, media, cutoff))
        self.assertIsNone(forecast(snapshot, {"direction": "跌", "reason": "test", "news_ids": ["media-1"]}, opened))

    def test_scores_same_completed_dates_once_and_rejects_post_open_forecasts(self):
        from datetime import datetime
        from web.index_news_trial import evaluate

        def trial(date, when, baseline, adjusted):
            return ({"session": date, "opens_at": date + "T14:30:00Z",
                     "baseline_direction": baseline, "adjusted": {"direction": adjusted}},
                    datetime.fromisoformat(date + "T" + when + "Z"))

        records = [
            trial("2026-12-04", "13:00:00", "涨", "涨"),
            trial("2026-12-07", "13:00:00", "涨", "跌"),
            trial("2026-12-07", "14:00:00", "跌", "涨"),
            trial("2026-12-08", "15:00:00", "跌", "涨"),
            trial("2026-12-09", "13:00:00", "跌", "涨"),
        ]
        bars = [{"date": date, "open": 100, "close": close}
                for date, close in [("2026-12-04", 102), ("2026-12-07", 98), ("2026-12-08", 100)]]
        scored = evaluate(records, bars)
        self.assertEqual(scored["session_count"], 2)
        self.assertEqual(scored["baseline"]["balanced_accuracy_pct"], 50)
        self.assertEqual(scored["adjusted"]["balanced_accuracy_pct"], 100)
        self.assertIsNone(evaluate(records, bars[:1])["adjusted"]["balanced_accuracy_pct"])
