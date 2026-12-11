"""Replay H19 and H22 with the archived H11 execution conventions."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from research.xsection_portfolio import simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_pivot_models import block_interval
from scripts.run_round5_monthly_fundamentals import targets, valuation_candidates
from scripts.run_round5_turnover import load, metrics, observed_opening_eligibility


def sell_events(pool, sessions, opening):
    rows = []
    dates = pool.date.drop_duplicates().sort_values().tolist()
    by_day = dict(tuple(pool.groupby("date")))
    for i, day in enumerate(dates[1:], 1):
        current = by_day[day].set_index("code")
        previous = by_day[dates[i-1]].set_index("code")
        newly_hot = current.index[current.hot].intersection(previous.index[~previous.hot])
        start = sessions[sessions.get_loc(day)+1]
        for horizon in (1, 2, 3):
            if i+horizon >= len(dates):
                continue
            end = sessions[sessions.get_loc(dates[i+horizon])+1]
            if start not in opening.index or end not in opening.index:
                continue
            if (day.year < 2019) != (end.year < 2019):
                continue
            forward = (opening.loc[end,current.index] / opening.loc[start,current.index] - 1).dropna()
            hit = forward.reindex(newly_hot).dropna()
            if len(hit) and len(forward):
                rows.append({"date": day, "horizon": horizon, "events": len(newly_hot), "priced": len(hit),
                             "excess": float(hit.mean()-forward.mean()),
                             "prior_pool_weight": len(newly_hot)/len(previous)})
    return pd.DataFrame(rows)


def run(database, valuations, masks, output):
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    output.mkdir(parents=True, exist_ok=True)
    sessions, weekly, _, pool, prices, retired, st = load(database, output, dated_opening_limits=True)
    opening, marks, raw_open, previous_close = prices
    archived = pd.read_csv(masks, dtype={"code": str}, parse_dates=["date"])
    pool = pool.merge(archived[["date","code","target"]], on=["date","code"], validate="one_to_one")
    if len(pool) != len(archived):
        raise ValueError("H11-B qualification did not match archive")
    pool["hot"] = ~pool.target

    for row in retired.itertuples():
        terminal = max(stamp for stamp in (row.delist_date, row.last_trade) if pd.notna(stamp))
        marks.loc[marks.index>terminal,row.symbol] = 0.
        for field in (opening, raw_open, previous_close):
            field.loc[field.index>terminal,row.symbol] = np.nan

    def allowed(day, raw_price, reference):
        return observed_opening_eligibility(day, raw_price, reference, st.loc[day])

    flags = dict(frequency="monthly", prepared_prices=prices, valuation_sessions=weekly,
                 opening_eligibility=allowed)
    periods = {"full": ("2011-01-01","2026-09-24"), "early": ("2011-01-01","2018-12-31"),
               "validation": ("2019-01-01","2026-09-24")}
    def replay(rows, selectors):
        baseline = simulate(None, rows, sessions, "A", None, **flags)
        result = {}
        for name, selector in selectors.items():
            strategy = simulate(None, rows, sessions, "A", None, target_selector=selector, **flags)
            equity = pd.concat({"strategy": strategy.nav, "baseline": baseline.nav}, axis=1).reindex(weekly).dropna()
            equity.to_csv(output / f"{name}-equity.csv")
            trades = strategy.loc[strategy.targets.notna()]
            result[name] = {period: metrics(equity, start, end) for period,(start,end) in periods.items()}
            result[name].update(mean_turnover=float(trades.turnover.mean()), cumulative_cost=float(strategy.cost.sum()),
                                benchmark_cost=float(baseline.cost.sum()), months=len(trades),
                                median_holdings=float(trades.targets.median()))
        return result

    def cold(day, rank, _units):
        return rank[:max(1, len(rank)//5)]

    valued, coverage = valuation_candidates(pool, valuations)
    not_hot = {day: set(group.loc[~group.hot, "code"]) for day, group in valued.groupby("date")}
    positive = {day: set(group.loc[group.selected,"code"]) for day, group in valued.groupby("date")}

    def avoid(day, rank, _units):
        return [code for code in rank if code in not_hot[day]]

    def intersection(day, rank, _units):
        eligible = avoid(day, rank, _units)
        return [code for code in eligible if code in positive[day]][:max(1,len(eligible)//5)]

    event_rows = sell_events(pool, sessions, opening)
    event_rows.to_csv(output / "h19-sell-events.csv", index=False)
    event_rows["period"] = np.where(event_rows.date.dt.year<2019,"early","validation")
    event_summary = {}
    for (period,horizon), group in event_rows.groupby(["period","horizon"]):
        event_summary.setdefault(period,{})[int(horizon)] = {
            "months":len(group), "events":int(group.events.sum()), "priced":int(group.priced.sum()),
            "excess":float(group.excess.mean()), "ci95":block_interval(group.excess,4),
            "mean_prior_pool_weight":float(group.prior_pool_weight.mean()),
        }
    return {"H19": {**replay(pool, {"h19-cold":cold}), "sell_events":event_summary},
            "H22": {"coverage":coverage, **replay(valued, {"h22-value":targets(valued,"value"),
                       "h22-avoid":avoid,"h22-intersection":intersection})}}


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("database","valuations","masks","output"):
        parser.add_argument(f"--{name}",type=Path,required=True)
    args=parser.parse_args()
    result=run(**vars(args))
    (args.output/"summary.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n")
