"""Freeze earnings surprise groups on the validation sample and replay test events."""

import argparse
import hashlib
import json
from pathlib import Path

import exchange_calendars as calendars
import numpy as np
import pandas as pd

from research.event_study import (WINDOWS, clustered_spread, consensus_surprises, market_adjusted_returns,
                                  quarterly_surprises, replay_surprises)
from research.xsection import TEST_START, VALIDATION_START
from scripts.build_research_panel import MARKET_CALENDARS


def group_curves(test, open_excess):
    series = []
    for event in test.itertuples(index=False):
        entry = open_excess.index.get_loc(event.entry)
        cumulative = open_excess[event.code].iloc[entry:entry + max(WINDOWS)].cumsum(skipna=False)
        series.append(pd.DataFrame({"quintile": int(event.quintile),
                                   "day": np.arange(1, len(cumulative) + 1), "car": cumulative.to_numpy()}))
    if not series:
        return pd.DataFrame(columns=["quintile", "day", "count", "mean"])
    return pd.concat(series, ignore_index=True).groupby(["quintile", "day"]).car.agg(["count", "mean"]).reset_index()


def run(market, panel, disclosures, output, exploratory=False):
    events = pd.read_parquet(disclosures)
    events = events.loc[events.market.eq(market)].copy()
    for field in ("announce_date", "period_end"):
        events[field] = pd.to_datetime(events[field], errors="coerce").dt.normalize()
    if not events.announce_session.isin(["premarket", "after_hours", "unknown"]).all():
        raise ValueError("非法公告时段")
    events = events.drop_duplicates()
    if events.duplicated(["code", "period_end", "event_type", "announce_date"]).any():
        raise ValueError("同日披露版本冲突，请在来源适配器中消歧")
    if market != "A":
        for field in ("estimate_at", "reported_at"):
            events[field] = pd.to_datetime(events[field], utc=True, errors="coerce")
    counts = events.event_type.value_counts().to_dict()
    if not exploratory:
        events = events.loc[events.point_in_time.eq(True)]
    if market == "A":
        scored = quarterly_surprises(events)
    elif exploratory:
        cols = ["code", "period_end", "announce_date", "announce_session"]
        earnings = events.loc[events.estimate_eps.abs().gt(0) & events.actual_eps.notna()]
        scores = (earnings.actual_eps - earnings.estimate_eps) / earnings.estimate_eps.abs()
        scored = earnings[cols].assign(surprise=scores)
    else:
        scored = consensus_surprises(events)
    bars = pd.read_parquet(panel / f"{market}.parquet")
    universe = pd.read_parquet(panel / f"{market}-universe.parquet")
    sessions = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(), end=bars.date.max()).sessions
    _, open_excess = market_adjusted_returns(bars, universe, sessions)
    # Keep documented forecast categories as separate attributes as of the formal reporting day.
    if market == "A" and not scored.empty and "forecast_type" in events:
        forecasts = events.loc[events.event_type.eq("forecast") & events.forecast_type.notna(),
                               ["code", "period_end", "announce_date", "forecast_type"]]
        forecasts = forecasts.rename(columns={"announce_date": "forecast_date"})
        scored = pd.merge_asof(scored.sort_values("announce_date"), forecasts.sort_values("forecast_date"),
                              by=["code", "period_end"], left_on="announce_date", right_on="forecast_date",
                              direction="backward", allow_exact_matches=False)
    eligible = set(universe.loc[universe.eligible, ["date", "code"]].itertuples(index=False, name=None))
    replay = replay_surprises(scored, eligible, open_excess)
    admitted = replay.loc[replay.eligible.astype(bool)]
    validation = admitted.loc[admitted.entry.ge(pd.Timestamp(VALIDATION_START))
                              & admitted.entry.lt(pd.Timestamp(TEST_START)), "surprise"]
    test = admitted.loc[admitted.entry.ge(pd.Timestamp(TEST_START))].copy()
    boundaries = validation.quantile([.2, .4, .6, .8]).to_list() if len(validation) else []
    spreads = {}
    if len(set(boundaries)) == 4:
        test["quintile"] = pd.cut(test.surprise, [-np.inf, *boundaries, np.inf], labels=range(1, 6))
        spreads = {str(window): clustered_spread(test, f"car_{window}") for window in WINDOWS}
    final = spreads.get("60")
    passed = bool(not exploratory and final and min(final["group_counts"].values()) >= 200
                  and final["t_stat"] is not None and final["t_stat"] >= 2.5 and final["spread"] > 0)
    summary = {"market": market, "status": "portfolio_gate_pending" if passed else "descriptive_only",
               "exploratory_only": exploratory, "field_availability": counts,
               "test_events": len(test), "validation_events": len(validation), "quintile_boundaries": boundaries,
               "candidate_reports": len(scored), "computed_surprise": int(scored.surprise.notna().sum()),
               "entered_price_panel": len(replay), "eligible_events": len(admitted),
               "car": spreads, "source_sha256": hashlib.sha256(disclosures.read_bytes()).hexdigest()}
    output.mkdir(parents=True, exist_ok=True)
    scored.to_parquet(output / "signals.parquet", index=False)
    test.to_csv(output / "test_events.csv", index=False)
    counts_by_day = test.groupby("entry").code.nunique().rename("scored_events")
    pool_size = universe.loc[universe.eligible].groupby("date").code.nunique().rename("eligible_pool")
    coverage = pool_size.loc[pool_size.index >= pd.Timestamp(TEST_START)].to_frame().join(counts_by_day)
    coverage["scored_events"] = coverage.scored_events.fillna(0).astype(int)
    coverage["signal_coverage"] = coverage.scored_events / coverage.eligible_pool
    coverage.to_csv(output / "coverage_curve.csv")
    fields = [f"car_{window}" for window in WINDOWS]
    if "quintile" in test:
        test.groupby("quintile", observed=False)[fields].agg(["count", "mean"]).to_csv(output / "car_by_quintile.csv")
        group_curves(test, open_excess).to_csv(output / "car_curve.csv", index=False)
    if "forecast_type" in test:
        test.groupby("forecast_type", dropna=False)[fields].agg(["count", "mean"]).to_csv(output / "forecast_type_car.csv")
        summary["test_events_with_prior_forecast"] = int(test.forecast_type.notna().sum())
    (output / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--disclosures", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--exploratory", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.market, args.panel, args.disclosures, args.output, args.exploratory)))
