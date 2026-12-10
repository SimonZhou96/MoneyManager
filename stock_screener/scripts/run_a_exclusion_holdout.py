"""Audit data and replay the frozen A-share exclusion rule on its holdout."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.xsection import build_factors, normalize
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.build_research_panel import MARKET_CALENDARS, run as build_panel
from scripts.prepare_pivot_replay import FIELDS, START, read_inputs
from scripts.run_a_exclusion_diagnostic import BARS, DIRECTIONS, replay_period
from scripts.run_pivot_portfolio_diagnostics import score_horizon

FIRST = pd.Timestamp("2025-08-25")
LAST = pd.Timestamp("2026-09-24")
FROZEN = "frozen-inputs"
BACKFILL = f"{FROZEN}/backfill/A"
PRIOR = f"{FROZEN}/prior/A"
INPUTS = (BARS, DIRECTIONS, f"{PRIOR}/membership.csv", *(
    f"{BACKFILL}/{name}" for name in
    ("bars.parquet", "universe.csv", "security_master.csv", "baostock_adjustment_factors.parquet")
))


def run(archive, backfill, output, *, align_june=False):
    verify_inputs(archive, INPUTS)
    suspension_path = "A/baostock_identified_suspensions.parquet"
    verify_inputs(backfill, (suspension_path,), manifest="SHA256SUMS")
    bars, universe, membership = read_inputs("A", archive / FROZEN / "backfill", archive / FROZEN / "prior", LAST)
    if set(bars.source) != {"baostock_pit_snapshot"} or bars.date.max() != LAST or bars.duplicated(["code", "date"]).any():
        raise ValueError("留出期行情来源、覆盖终点或唯一键不符合规格")
    overlap = pd.read_parquet(archive / BARS, columns=["date", "code", "close", "unadjusted_close"])
    joined = overlap.merge(bars[overlap.columns], on=["date", "code"], suffixes=("_frozen", "_holdout"),
                           validate="one_to_one", how="left")
    np.testing.assert_allclose(joined.unadjusted_close_frozen, joined.unadjusted_close_holdout)
    scale = joined.close_holdout / joined.close_frozen
    expected_scale = scale.groupby(joined.code).transform("first")
    np.testing.assert_allclose(scale, expected_scale, atol=1e-12, rtol=1e-12)

    calendar = calendars.get_calendar(MARKET_CALENDARS["A"], start=START, end=LAST)
    dates = calendar.sessions[calendar.sessions >= FIRST]
    if align_june:
        june_cut = pd.Timestamp("2026-06-12")
        effective = calendar.next_session(june_cut)
        boundaries = ["effective_from", "effective_to"]
        membership[boundaries] = membership[boundaries].replace(june_cut, effective)
    quotes = bars.set_index(["date", "code"])
    suspensions = pd.read_parquet(backfill / suspension_path).set_index(["date", "code"]).index
    membership_days = pd.concat([
        pd.DataFrame({"date": dates[(dates >= row.effective_from) & (dates < row.effective_to)],
                      "code": row.code, "index_code": row.index_code})
        for row in membership.itertuples(index=False)
        if row.effective_from <= LAST and row.effective_to > FIRST
    ], ignore_index=True)
    if membership_days.duplicated().any():
        raise ValueError("留出期存在重复的成分日")
    keys = pd.MultiIndex.from_frame(membership_days[["date", "code"]])
    membership_days["quote"] = quotes.volume.reindex(keys).gt(0).to_numpy()
    membership_days["suspended"] = ~membership_days.quote & keys.isin(suspensions)
    missing = membership_days.loc[~(membership_days.quote | membership_days.suspended)]
    daily_counts = membership_days.groupby(["index_code", "date"]).size()
    counts = {idx: {"min": int(rows.min()), "max": int(rows.max()), "days": len(rows)}
              for idx, rows in daily_counts.groupby(level=0)}
    coverage = membership_days.groupby("index_code")[["quote", "suspended"]].agg(["size", "sum"])
    master = pd.read_csv(archive / BACKFILL / "security_master.csv", dtype={"symbol": str})
    delisted = master.loc[pd.to_datetime(master.delist_date).between(FIRST, LAST), "symbol"]
    active_delisted = sorted(set(delisted) & set(membership_days.code))

    output.mkdir(parents=True, exist_ok=True)
    missing.to_csv(output / "unexplained-member-days.csv", index=False)
    coverage.to_csv(output / "coverage.csv")
    bars[FIELDS].to_parquet(output / "adjusted-bars.parquet", index=False)
    membership.to_csv(output / "membership.csv", index=False)
    universe.to_csv(output / "universe.csv", index=False)
    panel = output / "panel"
    build_panel("A", output / "adjusted-bars.parquet", output / "universe.csv", "baostock_holdout_candidate",
                panel, START, membership_path=output / "membership.csv")
    prices = pd.read_parquet(panel / "A.parquet")
    pool = pd.read_parquet(panel / "A-universe.parquet").query("eligible")[["date", "code"]]
    features = build_factors(prices, calendar.sessions).merge(pool, on=["date", "code"], validate="one_to_one")
    directions = json.loads((archive / DIRECTIONS).read_text())["directions"]
    fields = list(directions)
    features[fields] = normalize(features, fields)
    scored, _, _ = score_horizon(features, fields, calendar.sessions, 5, directions)
    metrics, equity = replay_period(prices, scored, dates, "holdout")
    equity.to_csv(output / "holdout-equity.csv")
    return {
        "window": [str(FIRST.date()), str(LAST.date())],
        "june_boundary_aligned": align_june,
        "overlap_prices_verified": len(joined),
        "member_counts": counts,
        "unexplained_member_days": len(missing),
        "delisted_members_requiring_review": active_delisted,
        "membership_dates_verified": False,
        "status": "input_not_accepted",
        "candidate_metrics": metrics,
        "candidate_meets_return_thresholds": metrics["net_ir"] is not None and
        metrics["net_ir"] >= .5 and metrics["cumulative_net_excess"] > 0,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--backfill", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--align-june", action="store_true")
    args = parser.parse_args()
    if any(args.output.resolve().is_relative_to(root.resolve()) for root in (args.archive, args.backfill)):
        parser.error("--output must be outside the input archives")
    result = run(args.archive, args.backfill, args.output, align_june=args.align_june)
    payload = json.dumps(result, indent=2, allow_nan=False)
    (args.output / "summary.json").write_text(payload + "\n")
    print(payload)
