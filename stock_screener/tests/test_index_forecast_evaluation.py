from unittest import TestCase

import numpy as np
import pandas as pd

from scripts.run_index_high_low_backtest import compare_ranges, score_ranges
from scripts.run_index_intraday_direction_backtest import compare_on_called_dates, probability_scores, score


class IndexForecastEvaluationTest(TestCase):
    def test_range_scores_separate_position_width_and_joint_coverage(self):
        actual = np.array([[110, 90], [120, 100]])
        predicted = np.array([[112, 88], [125, 110]])
        result = score_ranges(actual, predicted)
        self.assertEqual(result["high"]["mae"], 3.5)
        self.assertEqual(result["low"]["mae"], 6)
        self.assertEqual(result["center_mae"], 3.75)
        self.assertEqual(result["width_mae"], 4.5)
        self.assertEqual(result["whole_session_coverage_pct"], 50)

        comparison = compare_ranges(actual, actual + 1, actual + 3)
        for endpoint in ("high", "low"):
            self.assertEqual(comparison[endpoint]["mae_gain_points"], 2)
            self.assertEqual(comparison[endpoint]["mae_gain_ci95_points"], [2, 2])

    def test_abstaining_direction_model_compares_with_baseline_on_its_call_dates(self):
        frame = pd.DataFrame({"actual": [1, -1, 1, -1], "model": [1, -1, np.nan, np.nan],
                              "多数方向": [1, 1, -1, -1]})
        self.assertEqual(score(frame, "model")["coverage"], 50)
        result = compare_on_called_dates(frame, "model")
        self.assertEqual(result["sessions"], 2)
        self.assertEqual(result["baseline_metrics"]["direction_accuracy_pct"], 50)
        self.assertEqual(result["balanced_accuracy_gain_pp"], 50)
        self.assertNotIn("balanced_accuracy_gain_ci95_pp", result)

    def test_probability_scoring_uses_a_binary_target_and_skips_flat_sessions(self):
        frame = pd.DataFrame({"actual": [1, -1, 0], "logistic_up_probability": [.9, .1, .6],
                              "historical_up_probability": [.5, .5, .5]})
        result = probability_scores(frame)
        self.assertEqual(result["sessions"], 2)
        self.assertEqual(result["logistic_brier"], .01)
        self.assertEqual(result["historical_probability_brier"], .25)
        self.assertEqual(sum(item["sessions"] for item in result["calibration_bins"]), 2)
