"""Run the initial single-factor and equal-weight cross-sectional diagnostics."""
import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import (HORIZONS, TEST_START, VALIDATION_START, build_factors,
                               daily_ic, grouped_returns, normalize, summarize_ic)
from scripts.build_research_panel import MARKET_CALENDARS


def run(market, panel_dir, output_dir, directions_path=None):
    bars = pd.read_parquet(panel_dir / f"{market}.parquet")
    universe = pd.read_parquet(panel_dir / f"{market}-universe.parquet")
    quality = json.loads((panel_dir / "panel_meta.json").read_text())
    calendar = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(), end=bars.date.max())
    sessions = calendar.sessions
    eligible = universe.loc[universe.eligible, ["date", "code"]]
    frame = build_factors(bars, sessions).merge(eligible, on=["date", "code"], validate="one_to_one")
    labels = [f"return_{horizon}" for horizon in HORIZONS]
    fields = [field for field in frame if field not in ["date", "code", *labels]]
    frame[fields] = normalize(frame, fields)
    validation = frame.loc[frame.date.ge(VALIDATION_START) & frame.date.lt(TEST_START)]
    test_sessions = sessions[sessions >= pd.Timestamp(TEST_START)]
    test = frame.loc[frame.date.ge(TEST_START)].copy()
    if validation.empty or test.empty:
        raise ValueError("行情须覆盖 2022–2023 年验证期和 2024 年起的测试期")
    if directions_path:
        original = json.loads(directions_path.read_text())
        directions = original["directions"]
        if original["market"] != market or set(directions) != set(fields) or not set(directions.values()) <= {-1, 0, 1}:
            raise ValueError("冻结因子方向与市场或字段不匹配")
    else:
        directions = {}
        # Exclude labels whose exit open belongs to the test period.
        settled_days = sessions[sessions < pd.Timestamp(TEST_START)][:-6]
        validation = validation.loc[validation.date.isin(settled_days)]
        for field in fields:
            score = daily_ic(validation, field, "return_5").rank_ic.mean()
            directions[field] = int(np.sign(score)) if np.isfinite(score) else 0
    selected = [field for field in fields if directions[field]]
    if not selected:
        raise ValueError("验证期没有可用的 5 日因子方向")
    test["equal_weight"] = test[selected].fillna(0).mul(pd.Series(directions), axis=1)[selected].mean(axis=1)
    daily_blocks, score_rows, quantiles = [], [], []
    for horizon in HORIZONS:
        target = f"return_{horizon}"
        for field in [*fields, "equal_weight"]:
            daily = daily_ic(test, field, target)
            daily_blocks.append(daily.assign(factor=field, horizon=horizon))
            score_rows.append(dict(factor=field, horizon=horizon,
                                   **summarize_ic(daily, test_sessions, horizon)))
        quantiles.append(grouped_returns(test, "equal_weight", target)
                         .rename(columns={target: "forward_return"}).assign(horizon=horizon))
    report = pd.DataFrame(score_rows)
    groups = pd.concat(quantiles, ignore_index=True)
    group_means = groups.loc[groups.horizon.eq(5)].groupby("group").forward_return.mean().reindex(range(1, 6))
    primary = next(row for row in score_rows if row["horizon"] == 5 and row["factor"] == "equal_weight")
    thresholds = {"rank_ic": .03, "icir": .25, "t_stat": 3.}
    checks = {name: ("insufficient_data" if primary[name] is None else
                     "passed" if primary[name] >= threshold else "failed")
              for name, threshold in thresholds.items()}
    checks["monotonic_groups"] = ("insufficient_data" if group_means.isna().any() else
                                  "passed" if group_means.is_monotonic_increasing else "failed")
    checks["net_portfolio_ir"] = "pending_portfolio_replay"
    summary = {"market": market, "source": quality["source"], "input_sha256": quality["input_sha256"],
               "current_constituents_snapshot": quality["current_constituents_snapshot"],
               "validation": [VALIDATION_START, "2023-12-31"],
               "test": [TEST_START, str(sessions[-1].date())], "evaluations": len(score_rows),
               "test_codes": int(test.code.nunique()), "directions": directions,
               "directions_source": str(directions_path) if directions_path else "validation",
               "factor_missing_ratio": test[fields].isna().mean().to_dict(),
               "primary": primary, "group_means": {str(i): None if pd.isna(x) else float(x)
                                                    for i, x in group_means.items()}, "checks": checks}
    output_dir.mkdir(parents=True, exist_ok=True)
    report.to_csv(output_dir / "factor_ic.csv", index=False)
    pd.concat(daily_blocks, ignore_index=True).to_csv(output_dir / "ic_daily.csv", index=False)
    groups.to_csv(output_dir / "quantile_returns.csv", index=False)
    scores = test[["date", "code", "equal_weight"]].rename(columns={"equal_weight": "score"})
    scores["rank"] = scores.groupby("date").score.rank(ascending=False, method="min")
    scores.assign(horizon=5, model_version="equal-weight-v1").to_csv(
        output_dir / "predictions.csv", index=False
    )
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    (output_dir / "report.md").write_text(
        f"# {market} 个股截面排序诊断\n\n测试覆盖 {summary['test_codes']} 只股票。"
        "股票池快照可能含幸存者偏差。五分组为重叠前瞻收益。\n\n"
        f"等权合成 5 日 Rank IC 为 {primary['rank_ic']}，ICIR 为 {primary['icir']}，"
        f"Newey–West t 值为 {primary['t_stat']}。\n\n"
        + "\n".join(f"- {name} {status}" for name, status in checks.items()) + "\n"
    )
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--panel-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--directions-from", type=Path)
    args = parser.parse_args()
    result = run(args.market, args.panel_dir, args.output_dir, args.directions_from)
    print(json.dumps({"primary": result["primary"], "checks": result["checks"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
