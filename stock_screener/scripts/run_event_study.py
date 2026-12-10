"""Replay the initial offline earnings announcement EAR and CAR diagnostics."""
import argparse
import hashlib
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.event_study import WINDOWS, clustered_spread, market_adjusted_returns, replay_events
from research.xsection import TEST_START, VALIDATION_START
from scripts.build_research_panel import MARKET_CALENDARS


def run(market, panel_dir, events_path, output_dir):
    bars = pd.read_parquet(panel_dir / f"{market}.parquet")
    universe = pd.read_parquet(panel_dir / f"{market}-universe.parquet")
    panel = json.loads((panel_dir / "panel_meta.json").read_text())
    events = pd.read_csv(events_path, dtype={"code": str, "event_id": str},
                         parse_dates=["announce_date", "period_end"])
    if not events.announce_session.isin(["premarket", "after_hours", "unknown"]).all():
        raise ValueError("公告时段须为 premarket、after_hours 或 unknown")
    if "event_id" not in events:
        events["event_id"] = events.period_end.astype("string")
    if events.event_id.isna().any() or events.duplicated(["code", "event_id"]).any():
        raise ValueError("财报事件标识缺失或重复")
    dated_events = events.loc[events.period_end.notna()]
    if dated_events.duplicated(["code", "period_end"]).any():
        raise ValueError("同一公司和报告期存在多个正式财报事件")
    calendar = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(), end=bars.date.max())
    close_excess, open_excess = market_adjusted_returns(bars, universe, calendar.sessions)
    result, curve = replay_events(events, close_excess, open_excess)
    if result.empty:
        raise ValueError("没有可计算 EAR 的事件")
    validation = result.loc[result.entry.ge(VALIDATION_START) & result.entry.lt(TEST_START)]
    test = result.loc[result.entry.ge(TEST_START)].copy()
    if validation.empty or test.empty:
        raise ValueError("事件须覆盖验证和测试时段")
    thresholds = np.quantile(validation.ear, [.2, .4, .6, .8])
    test["quintile"] = np.searchsorted(thresholds, test.ear, side="right") + 1
    tests = {str(days): clustered_spread(test, f"car_{days}") for days in WINDOWS}
    primary = tests["60"]
    adequate = min(primary["group_counts"].values()) >= 200
    statistically_positive = (primary["spread"] is not None and primary["spread"] > 0
                              and primary["t_stat"] is not None and primary["t_stat"] >= 2.5)
    gate = "insufficient_events"
    if adequate:
        gate = "pending_net_ir" if statistically_positive else "failed_car"
    summary = {"market": market, "input_events": len(events), "usable_ear_events": len(result),
               "validation_events": len(validation), "test_events": len(test),
               "panel_sha256": panel["input_sha256"],
               "events_sha256": hashlib.sha256(events_path.read_bytes()).hexdigest(),
               "quintile_cutoffs": thresholds.tolist(), "car": tests,
               "minimum_events_per_quintile": 200,
               "gate": gate}
    output_dir.mkdir(parents=True, exist_ok=True)
    test.to_csv(output_dir / "events.csv", index=False)
    names = [f"car_{days}" for days in WINDOWS]
    test.groupby("quintile")[names].agg(["count", "mean"]).to_csv(output_dir / "car_by_quintile.csv")
    test_groups = test[["code", "event_id", "quintile"]]
    curves_by_group = curve.merge(test_groups, on=["code", "event_id"], validate="many_to_one")
    curves_by_group.groupby(["quintile", "day"]).car.agg(["mean", "count"]).to_csv(output_dir / "car_curve.csv")
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    (output_dir / "report.md").write_text(
        f"# {market} 财报公告后漂移诊断\n\n样本外有 {len(test)} 个可计算 EAR 的事件。"
        "基准为当期可选股池等权收益。公告日期以输入快照为准。\n\n"
        + "\n".join(f"- {days} 日 Q5−Q1 CAR 为 {row['spread']}，分组有效量为 {row['group_counts']}。"
                    for days, row in tests.items())
        + f"\n\n验收状态为 {summary['gate']}。\n"
    )
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--panel-dir", type=Path, required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.market, args.panel_dir, args.events, args.output_dir), ensure_ascii=False))


if __name__ == "__main__":
    main()
