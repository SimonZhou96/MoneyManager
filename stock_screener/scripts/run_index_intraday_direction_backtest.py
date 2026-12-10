"""Walk-forward test of next-session close-versus-open direction."""
import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from scripts.index_forecast_evaluation import block_sample_indices, confidence_interval
from scripts.run_index_next_session_backtest import MARKETS, TEST_END, TEST_START
from web.index_outlook import direction_metrics, next_intraday_direction

VALIDATION_START = pd.Timestamp("2024-01-01")
MIN_TRAINING_DAYS = 120
MIN_VALIDATION_PER_CLASS = 15
RULES = ("上一日延续", "上一日反转", "近五日延续", "近五日反转", "逻辑回归")


def signals(frame, calendar_name):
    session_dates = calendars.get_calendar(calendar_name).sessions_in_range(frame.index[0], frame.index[-1])
    frame = frame.reindex(session_dates)
    intraday = np.log(frame.close / frame.open)
    change = np.log(frame.close).diff()
    width = np.log(frame.high / frame.low)
    raw_features = pd.DataFrame({
        "intraday": intraday,
        "intraday_5": intraday.rolling(5).sum(),
        "gap": np.log(frame.open / frame.close.shift()),
        "return_5": change.rolling(5).sum(),
        "range": width,
        "range_5": width.rolling(5).mean(),
        "close_position": (frame.close - frame.low) / (frame.high - frame.low),
    })
    features = raw_features.shift().replace([np.inf, -np.inf], np.nan)
    return features.join(np.sign(intraday).rename("actual")).dropna()


def predict(frame, calendar_name):
    data = signals(frame, calendar_name)
    out = []
    due = data.loc[VALIDATION_START:TEST_END]
    for month, block in due.groupby(due.index.to_period("M")):
        train = data.loc[(data.index < month.start_time) & (data.actual != 0)]
        if len(train) < MIN_TRAINING_DAYS or train.actual.nunique() < 2:
            continue
        model = make_pipeline(StandardScaler(), LogisticRegression(C=.1, class_weight="balanced"))
        model.fit(train.drop(columns="actual"), train.actual)
        inputs = block.drop(columns="actual")
        out.append(pd.DataFrame({
            "actual": block.actual.astype(int),
            "多数方向": int(train.actual.value_counts().idxmax()),
            "上一日延续": np.sign(block.intraday).astype(int),
            "上一日反转": -np.sign(block.intraday).astype(int),
            "近五日延续": np.sign(block.intraday_5).astype(int),
            "近五日反转": -np.sign(block.intraday_5).astype(int),
            "逻辑回归": model.predict(inputs).astype(int),
            "logistic_up_probability": model.predict_proba(inputs)[:, 1],
            "historical_up_probability": (train.actual == 1).mean(),
        }, index=block.index))
    if not out:
        raise ValueError(f"{calendar_name} 缺少足够的训练或回测日线")
    return pd.concat(out)


def score(frame, column):
    actual = frame.actual.to_numpy()
    calls = frame[column].dropna()
    if calls.empty:
        return {"coverage": 0.0, "calls": 0}
    metrics = direction_metrics(frame.loc[calls.index, "actual"].to_numpy(), calls.to_numpy())
    return {"coverage": round(len(calls) / len(actual) * 100, 1), "calls": len(calls), **metrics}


def compare_on_called_dates(frame, column, base_column="多数方向"):
    matched = frame[column].notna() & frame[base_column].notna()
    if not matched.any():
        return None
    dates = frame.loc[matched]
    baseline = direction_metrics(dates.actual.to_numpy(), dates[base_column].to_numpy())
    model = direction_metrics(dates.actual.to_numpy(), dates[column].to_numpy())
    compared = {
        "baseline": base_column, "sessions": len(dates), "baseline_metrics": baseline,
        "accuracy_gain_pp": round((model["direction_hits"] - baseline["direction_hits"]) * 100 / len(dates), 2),
    }
    if model["balanced_accuracy_pct"] is not None:
        compared["balanced_accuracy_gain_pp"] = round(
            model["balanced_accuracy_pct"] - baseline["balanced_accuracy_pct"], 2
        )
    if not all(int((dates.actual == sign).sum()) >= MIN_VALIDATION_PER_CLASS for sign in (1, -1)):
        return compared

    # Resample blocks on the full calendar of evaluated dates before applying the call mask.
    indexes = block_sample_indices(len(frame))
    actual = frame.actual.to_numpy()[indexes]
    called = matched.to_numpy()[indexes]
    prediction = frame[column].to_numpy()[indexes]
    benchmark = frame[base_column].to_numpy()[indexes]
    correct_diff = (prediction == actual).astype(int) - (benchmark == actual).astype(int)
    up, down = called & (actual == 1), called & (actual == -1)
    up_n, down_n = up.sum(axis=1), down.sum(axis=1)
    valid = (up_n > 0) & (down_n > 0)
    accuracy_gain = (correct_diff * called).sum(axis=1)[valid] / called.sum(axis=1)[valid] * 100
    balanced_gain = ((correct_diff * up).sum(axis=1)[valid] / up_n[valid]
                     + (correct_diff * down).sum(axis=1)[valid] / down_n[valid]) * 50
    compared["accuracy_gain_ci95_pp"] = confidence_interval(accuracy_gain)
    compared["balanced_accuracy_gain_ci95_pp"] = confidence_interval(balanced_gain)

    # Keep the fixed 50% chance reference distinct from a fitted majority-direction benchmark.
    up_recall = (up & (prediction == 1)).sum(axis=1)[valid] / up_n[valid]
    down_recall = (down & (prediction == -1)).sum(axis=1)[valid] / down_n[valid]
    compared["balanced_accuracy_minus_50_ci"] = confidence_interval((up_recall + down_recall) * 50 - 50)
    return compared


def probability_scores(frame):
    scored = frame.loc[frame.actual != 0]
    if scored.empty:
        return None
    event = scored.actual.eq(1)
    probability = scored.logistic_up_probability
    bins = []
    slices = pd.cut(probability, np.linspace(0, 1, 11), include_lowest=True, labels=False)
    for number, group in scored.groupby(slices):
        bins.append({
            "from_probability": number / 10, "through_probability": (number + 1) / 10,
            "sessions": len(group), "mean_predicted_probability": round(float(group.logistic_up_probability.mean()), 4),
            "actual_up_rate": round(float(group.actual.eq(1).mean()), 4),
        })
    return {
        "sessions": len(scored),
        "logistic_brier": round(float(((probability - event) ** 2).mean()), 6),
        "historical_probability_brier": round(float(((scored.historical_up_probability - event) ** 2).mean()), 6),
        "calibration_bins": bins,
    }


def run(daily_dir, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    for market, calendar_name in MARKETS.items():
        snapshot = json.loads((daily_dir / f"{market}.json").read_text())
        frame = pd.DataFrame(snapshot["bars"]).set_index("date").sort_index()
        frame.index = pd.to_datetime(frame.index)
        predicted = predict(frame, calendar_name)
        validation = predicted.loc[predicted.index < TEST_START]
        test = predicted.loc[predicted.index >= TEST_START].copy()
        if test.empty:
            raise ValueError(f"{market} 缺少测试期日线")
        selected = None
        if all(int((validation.actual == sign).sum()) >= MIN_VALIDATION_PER_CLASS for sign in (1, -1)):
            selected = max(RULES, key=lambda rule: score(validation, rule)["balanced_accuracy_pct"])
        # Preserve the legacy selective rule exactly. Its blank values are no calls.
        history = frame.reset_index().to_dict("records")
        labels = {"涨": 1, "跌": -1, "持平": 0}
        test["原周报方向规则"] = [
            labels.get(next_intraday_direction(history[:frame.index.get_loc(day)], 0)) for day in test.index
        ]
        results = {rule: score(test, rule) for rule in ("多数方向", *RULES, "原周报方向规则")}
        for rule in (*RULES, "原周报方向规则"):
            results[rule]["matched_benchmark"] = compare_on_called_dates(test, rule)
        summary = {"source": snapshot.get("source"), "validation_days": len(validation), "selected": selected,
                   "from": test.index[0].date().isoformat(), "through": test.index[-1].date().isoformat(),
                   "test_days": len(test), "results": results, "probability_scores": probability_scores(test)}
        test.to_csv(output_dir / f"{market}-direction.csv")
        (output_dir / f"{market}-direction.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(market, json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    arguments = parser.parse_args()
    run(arguments.daily_dir, arguments.output_dir)
