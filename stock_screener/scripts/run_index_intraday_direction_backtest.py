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
        out.append(pd.DataFrame({
            "actual": block.actual.astype(int),
            "多数方向": int(train.actual.value_counts().idxmax()),
            "上一日延续": np.sign(block.intraday).astype(int),
            "上一日反转": -np.sign(block.intraday).astype(int),
            "近五日延续": np.sign(block.intraday_5).astype(int),
            "近五日反转": -np.sign(block.intraday_5).astype(int),
            "逻辑回归": model.predict(block.drop(columns="actual")).astype(int),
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


def improvement_interval(actual, calls):
    """Use paired moving blocks to retain short-run dependence."""
    generator = np.random.default_rng(225)
    n = len(actual)
    starts = generator.integers(0, n, size=(4000, (n + 9) // 10))
    indexes = ((starts[:, :, None] + np.arange(10)) % n).reshape(len(starts), -1)[:, :n]
    actual = actual[indexes]
    calls = calls[indexes]
    up, down = actual == 1, actual == -1
    draws = (np.sum(up & (calls == 1), axis=1) / up.sum(axis=1)
             + np.sum(down & (calls == -1), axis=1) / down.sum(axis=1)) * 50
    return [round(float(value), 2) for value in np.quantile(draws - 50, [.025, .975])]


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
        if selected and all(int((test.actual == sign).sum()) >= MIN_VALIDATION_PER_CLASS for sign in (1, -1)):
            results[selected]["balanced_accuracy_minus_50_ci"] = improvement_interval(
                test.actual.to_numpy(), test[selected].to_numpy()
            )
        summary = {"source": snapshot.get("source"), "validation_days": len(validation), "selected": selected,
                   "from": test.index[0].date().isoformat(), "through": test.index[-1].date().isoformat(),
                   "test_days": len(test), "results": results}
        test.to_csv(output_dir / f"{market}-direction.csv")
        (output_dir / f"{market}-direction.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        print(market, json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    arguments = parser.parse_args()
    run(arguments.daily_dir, arguments.output_dir)
