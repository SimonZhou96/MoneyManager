"""Evaluate the shared next-session high/low forecast on completed index bars."""
import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from scripts.index_forecast_evaluation import block_sample_indices, confidence_interval
from scripts.run_index_next_session_backtest import MARKETS, TEST_END, TEST_START
from web.index_outlook import MIN_HISTORY, RANGE_MODEL_VERSION, estimate_next_range

ENDPOINTS = ["high", "low"]


def replay(bars, calendar_name):
    """Run the production estimator as of the previous completed trading day."""
    frame = pd.DataFrame(bars).set_index("date").sort_index()
    frame.index = pd.to_datetime(frame.index)
    if not frame.index.is_unique:
        raise ValueError("日线包含重复日期")
    calendar = calendars.get_calendar(calendar_name)
    sessions = calendar.sessions_in_range(frame.index[0], frame.index[-1])
    forecasts = frame.reindex(sessions).loc[TEST_START:TEST_END, ENDPOINTS].dropna().add_prefix("actual_")
    forecasts[["model_high", "model_low", "previous_high", "previous_low"]] = np.nan
    for target in forecasts.index:
        previous = calendar.previous_session(target)
        if previous not in frame.index:
            continue
        # The report's suppliers require at least 252 bars for a long-history lookup.
        history = frame.loc[previous - pd.DateOffset(years=10):previous].copy()
        if len(history) < MIN_HISTORY:
            continue
        history.index = history.index.strftime("%Y-%m-%d")
        history.index.name = "date"
        point = estimate_next_range(history.reset_index().to_dict("records"), target.date().isoformat(), calendar_name)
        forecasts.loc[target, ["model_high", "model_low"]] = [point["range_forecast"][key] for key in ENDPOINTS]
        forecasts.loc[target, ["previous_high", "previous_low"]] = frame.loc[previous, ENDPOINTS].to_numpy()
    return forecasts.dropna()


def score_ranges(actual, predicted):
    error = predicted - actual
    center_error = error.mean(axis=1)
    actual_width = actual[:, 0] - actual[:, 1]
    predicted_width = predicted[:, 0] - predicted[:, 1]
    width_error = predicted_width - actual_width

    def endpoint(index):
        delta = error[:, index]
        return {
            "mae": round(float(np.abs(delta).mean()), 2),
            "rmse": round(float(np.sqrt(np.mean(delta ** 2))), 2),
            "mape_pct": round(float(np.abs(delta / actual[:, index]).mean() * 100), 3),
            "bias": round(float(delta.mean()), 2),
        }

    return {
        "sessions": len(actual), "high": endpoint(0), "low": endpoint(1),
        "center_mae": round(float(np.abs(center_error).mean()), 2),
        "center_bias": round(float(center_error.mean()), 2),
        "width_mae": round(float(np.abs(width_error).mean()), 2),
        "width_bias": round(float(width_error.mean()), 2),
        "mean_predicted_width": round(float(predicted_width.mean()), 2),
        "mean_actual_width": round(float(actual_width.mean()), 2),
        "whole_session_coverage_pct": round(float(((error[:, 0] >= 0) & (error[:, 1] <= 0)).mean() * 100), 1),
    }


def compare_ranges(actual, model, baseline):
    gain = np.abs(baseline - actual) - np.abs(model - actual)
    samples = block_sample_indices(len(actual))
    return {
        field: {"mae_gain_points": round(float(gain[:, index].mean()), 2),
                "mae_gain_ci95_points": confidence_interval(gain[samples, index].mean(axis=1))}
        for index, field in enumerate(ENDPOINTS)
    }


def run(daily_dir, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    for market, calendar in MARKETS.items():
        snapshot = json.loads((daily_dir / f"{market}.json").read_text())
        predicted = replay(snapshot["bars"], calendar)
        if predicted.empty:
            raise ValueError(f"{market} 缺少可配对的预测日线")
        actual = predicted[["actual_high", "actual_low"]].to_numpy()
        model = predicted[["model_high", "model_low"]].to_numpy()
        baseline = predicted[["previous_high", "previous_low"]].to_numpy()
        result = {
            "model_version": RANGE_MODEL_VERSION, "baseline": "沿用前一交易日高低价",
            "from": predicted.index[0].date().isoformat(), "through": predicted.index[-1].date().isoformat(),
            "source": snapshot.get("source"),
            "model_metrics": score_ranges(actual, model), "baseline_metrics": score_ranges(actual, baseline),
            "matched_mae_improvement": compare_ranges(actual, model, baseline),
        }
        predicted.to_csv(output_dir / f"{market}-high-low.csv")
        (output_dir / f"{market}-high-low.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        print(market, json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    run(args.daily_dir, args.output_dir)
