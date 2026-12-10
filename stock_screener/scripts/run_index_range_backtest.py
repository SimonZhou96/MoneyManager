"""Evaluate next-session point, variance and calibrated range forecasts."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.range_eval import evaluate
from research.range_models import COVERAGE, FLOOR, LOOKBACK, MIN_TRAIN, replay_ranges
from scripts.run_index_next_session_backtest import MARKETS, TEST_START, align


def load_daily(path, market):
    snapshot = json.loads(path.read_text())
    frame = pd.DataFrame(snapshot["bars"]).set_index("date")[["open", "high", "low", "close"]].astype(float)
    frame.index = pd.to_datetime(frame.index)
    if not frame.index.is_unique or not frame.index.is_monotonic_increasing:
        raise ValueError(f"{market} 日线日期重复或顺序错误")
    if not np.isfinite(frame).all().all() or (frame <= 0).any().any():
        raise ValueError(f"{market} 日线有无效点位")
    if (frame.low > frame[["open", "close"]].min(axis=1)).any() or (
        frame.high < frame[["open", "close"]].max(axis=1)
    ).any():
        raise ValueError(f"{market} 日线高低价与开收盘价冲突")
    calendar = calendars.get_calendar(
        MARKETS[market], start=frame.index[0], end=frame.index[-1]
    )
    if len(frame.index.difference(calendar.sessions)):
        raise ValueError(f"{market} 日线包含日历以外的日期")
    schedule = calendar.schedule
    cutoff = schedule.open - pd.Timedelta(minutes=10)
    release = schedule.close + pd.Timedelta(minutes=15 if market == "HSI" else 5)
    return frame.reindex(schedule.index), cutoff, release, snapshot.get("source")


def external_features(market, frames, cutoffs, releases, vix):
    cutoff = cutoffs[market].astype("datetime64[ns, UTC]")
    vix_release = pd.Series(
        (vix.index + pd.Timedelta(hours=18)).tz_localize("America/New_York").tz_convert("UTC"),
        index=vix.index,
    )
    log_vix = np.log(vix)
    external = align(pd.DataFrame({"level": log_vix, "change": log_vix.diff()}),
                     vix_release, cutoff, "vix_")
    for other, frame in frames.items():
        if other != market:
            returns = np.log(frame.close).diff().abs().dropna().to_frame("abs_return")
            external = external.join(align(returns, releases[other].loc[returns.index],
                                           cutoff, other + "_"))
    return external


def report_for(market, source, metrics):
    lines = [f"# {market} 次日波动率与高低区间回测", "", f"行情来源为 {source or '输入快照'}。",
             "基线用 60 日滚动中位数估计高低点，用上一日 Parkinson 方差对照波动率，并对区间做相同校准。", ""]
    for name, result in metrics.items():
        lines.extend([f"## {name}", ""])
        if not result["sessions"]:
            lines.extend(["样本不足，无法计算配对指标。", ""])
            continue
        candidate, baseline = result["model"], result["baseline"]
        lines.extend([f"配对样本为 {result['sessions']} 个交易日，{result['from']} 至 {result['through']}。",
                      "", "| 指标 | 基线 | 候选 |", "| --- | ---: | ---: |"])
        for key in ("high_mae_points", "low_mae_points", "qlike", "interval_score", "coverage"):
            lines.append(f"| {key} | {baseline[key]:.5g} | {candidate[key]:.5g} |")
        lines.extend(["", f"验收结果为 **{result['gate']}**。", ""])
        lines.extend(f"- {criterion} {'通过' if passed else '未通过'}"
                     for criterion, passed in result["criteria"].items())
        lines.append("")
    return "\n".join(lines)


def run(daily_dir, output_dir, vix_path=None, test_start=TEST_START, through=None):
    snapshots = {market: daily_dir / f"{market}.json" for market in MARKETS}
    frames, cutoffs, releases, sources = {}, {}, {}, {}
    for market, path in snapshots.items():
        frames[market], cutoffs[market], releases[market], sources[market] = load_daily(path, market)
    inputs = dict(snapshots)
    vix = None
    if vix_path is not None:
        vix = pd.read_csv(vix_path, parse_dates=["Date"], index_col="Date").Close.sort_index()
        if vix.empty or not vix.index.is_unique or not np.isfinite(vix).all() or (vix <= 0).any():
            raise ValueError("VIX 数据为空、重复或包含无效点位")
        inputs["VIX"] = vix_path
    revision = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    metadata = {
        "git_head": revision.stdout.strip() or None,
        "training": "monthly expanding", "minimum_training_sessions": MIN_TRAIN,
        "test_start": str(test_start.date()), "through": str(through.date()) if through is not None else None,
        "variance_floor": FLOOR, "coverage_target": COVERAGE, "calibration_sessions": LOOKBACK,
        "bootstrap": {"seed": 225, "draws": 4000, "block_sessions": 10},
        "input_sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in inputs.items()},
    }
    summary = {}
    for market, frame in frames.items():
        features = {"HAR": None}
        if vix is not None:
            features["HAR-X"] = external_features(market, frames, cutoffs, releases, vix)
        replays = {}
        for name, extra in features.items():
            predictions = replay_ranges(frame, cutoffs[market], releases[market], extra)
            eligible = predictions.loc[test_start:through]
            replays[name] = eligible.replace([np.inf, -np.inf], np.nan).dropna()
        common = replays["HAR"].index
        for replay in replays.values():
            common = common.intersection(replay.index)
        metrics = {name: evaluate(replay.loc[common]) for name, replay in replays.items()}
        directory = output_dir / market
        directory.mkdir(parents=True, exist_ok=True)
        pd.concat([replay.loc[common].assign(model=name) for name, replay in replays.items()]).to_csv(
            directory / "predictions.csv", index_label="date"
        )
        (directory / "metrics.json").write_text(json.dumps({
            "run": metadata, "source": sources[market], "eligible_by_model": {
                name: len(replay) for name, replay in replays.items()
            }, "test_calendar_sessions": len(frame.loc[test_start:through]),
            "matched_sessions": len(common), "results": metrics,
        }, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        (directory / "report.md").write_text(report_for(market, sources[market], metrics))
        summary[market] = {name: {"sessions": result["sessions"], "gate": result["gate"]}
                           for name, result in metrics.items()}
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-dir", type=Path, required=True)
    parser.add_argument("--vix", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--test-start", type=pd.Timestamp, default=TEST_START)
    parser.add_argument("--through", type=pd.Timestamp)
    args = parser.parse_args()
    print(json.dumps(run(args.daily_dir, args.output_dir, args.vix, args.test_start, args.through),
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
