from unittest import TestCase
from unittest.mock import patch

import numpy as np

from web.index_outlook import _calibrate, direction_metrics, estimate, evaluate_previous_forecasts


class IndexOutlookTest(TestCase):
    def test_daily_points_follow_selected_windows_and_keep_last_close_consistent(self):
        opens = [95, 105, 100, 99, 101]
        bars = [{"open": opens[i % 5], "high": 106, "low": 94, "close": 100} for i in range(252)]
        sessions = ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]

        forecast = estimate(bars, sessions)

        actual = forecast["daily_forecasts"]
        self.assertEqual([item["date"] for item in actual], sessions)
        self.assertEqual([item["open"] for item in actual], [100, 99, 101, 95, 105])
        self.assertEqual([item["direction"] for item in actual], ["持平", "涨", "跌", "涨", "跌"])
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
