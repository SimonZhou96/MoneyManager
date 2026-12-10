"""Paired event overlay on the frozen cross-sectional ranking."""

import argparse
import json
from pathlib import Path

import exchange_calendars as calendars
import pandas as pd

from research.xsection import TEST_START, daily_ic
from research.xsection_portfolio import prepare_prices, simulate, summarize_portfolio
from scripts.build_research_panel import MARKET_CALENDARS
from scripts.run_pivot_models import block_interval


def overlay(scores, events, sessions):
    event = events[["code", "entry", "quintile"]].dropna().drop_duplicates()
    event = event.loc[~event.duplicated(["entry", "code"], keep=False)]
    scores = scores.assign(date=scores.date.astype("datetime64[ns]"))
    event = event.assign(entry=event.entry.astype("datetime64[ns]"))
    result = pd.merge_asof(scores.sort_values("date"), event.sort_values("entry"),
                           left_on="date", right_on="entry", by="code")
    positions = pd.Series(range(len(sessions)), index=sessions)
    lag = result.date.map(positions) - result.entry.map(positions)
    result["event_band"] = result.quintile.where(lag.between(0, 19))
    result["base_rank"] = result.groupby("date").score.rank(pct=True, method="average")
    result["overlay"] = result.base_rank + result.event_band.map({1: -.1, 5: .1}).fillna(0)
    return result


def run(root, market, formal=False):
    base = root / market
    if formal:
        path = base / "surprises_formal/test_events.csv"
    elif market == "HK":
        path = base / "events/events.csv"
    else:
        path = base / "surprises/test_events.csv"
    output = base / ("event_increment_formal" if formal else "event_increment")
    output.mkdir(parents=True, exist_ok=True)
    status = {"market": market, "exploratory": not formal, "live_signal_ic": "missing_timestamped_live_scores"}
    events = pd.read_csv(path, dtype={"code": str}, parse_dates=["entry"]) if path.exists() else pd.DataFrame()
    if events.empty or "quintile" not in events:
        status.update(gate="insufficient_timed_events", events=0)
    else:
        bars = pd.read_parquet(base / "panel" / f"{market}.parquet")
        dates = calendars.get_calendar(MARKET_CALENDARS[market], start=bars.date.min(),
                                       end=bars.date.max()).sessions
        sessions = dates[dates >= pd.Timestamp(TEST_START)]
        labels = pd.read_parquet(base / "portfolio_diagnostics/factor_matrix.parquet",
                                 columns=["date", "code", "return_5"])
        preds = pd.read_csv(base / "xsection/predictions.csv", dtype={"code": str}, parse_dates=["date"])
        scores = preds.merge(labels, on=["date", "code"], validate="one_to_one")
        scored = overlay(scores, events, dates)
        coverage = scored.assign(affected=scored.event_band.notna()).groupby("date").affected.agg(["sum", "count", "mean"])
        coverage.to_csv(output / "coverage_curve.csv")
        by_day = pd.DataFrame({key: daily_ic(scored, key, "return_5").set_index("date").rank_ic
                               for key in ("base_rank", "overlay")})
        affected = by_day.loc[coverage["sum"].gt(0)]
        conditional = {}
        for label, subset in (("event_window", scored.event_band.notna()), ("outside_window", scored.event_band.isna())):
            ic = daily_ic(scored.loc[subset], "base_rank", "return_5").rank_ic.dropna()
            conditional[label] = {"pairs": int(subset.sum()), "ic_days": len(ic),
                                  "mean_rank_ic": float(ic.mean()) if len(ic) else None}
        by_day.to_csv(output / "daily_ic.csv")
        prepared = prepare_prices(bars.loc[bars.date.ge(sessions[0])], sessions, market)
        equity = {key: simulate(None, scored[["date", "code", key]].rename(columns={key: "score"}),
                                sessions, market, 30, prepared_prices=prepared)
                  for key in ("base_rank", "overlay")}
        equity["broad"] = simulate(None, scored[["date", "code"]].assign(score=0.), sessions, market, None,
                                   prepared_prices=prepared)
        pd.concat([frame.add_prefix(key + "_") for key, frame in equity.items()], axis=1).to_csv(output / "equity.csv")
        weekly_change = equity["overlay"].nav.pct_change() - equity["base_rank"].nav.pct_change()
        status.update(gate="descriptive_only" if not formal else "measured_pending_spec_gates",
                      events=len(events), affected_days=len(affected), conditional=conditional,
                      daily_ic_gain_ci=block_interval(affected.overlay - affected.base_rank, 10),
                      weekly_gain_ci=block_interval(weekly_change, 4),
                      net_ir={key: summarize_portfolio(equity[key], equity["broad"])["net_ir"]
                              for key in ("base_rank", "overlay")})
    (output / "conditional_ic.json").write_text(json.dumps(status, indent=2, allow_nan=False) + "\n")
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=MARKET_CALENDARS, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--formal", action="store_true")
    print(json.dumps(run(**vars(parser.parse_args()))))
