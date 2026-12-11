"""Replay the H10 earnings yield and H14 reporting-month portfolios."""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import t as student_t

from research.xsection_portfolio import FEES, simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_round5_turnover import load, metrics, observed_opening_eligibility


def valuation_candidates(candidates, snapshots):
    paths = sorted(snapshots.glob("*.parquet"))
    valuations = pd.concat([pd.read_parquet(path) for path in paths], ignore_index=True)
    valuations["date"] = pd.to_datetime(valuations.signal_date)
    joined = candidates.merge(valuations[["date", "code", "peTTM"]], on=["date", "code"], validate="one_to_one")
    joined = joined.loc[np.isfinite(joined.peTTM) & joined.peTTM.ne(0)].copy()
    joined["score"] = 1 / joined.peTTM
    joined["selected"] = joined.score.gt(0)
    return joined, {"snapshot_months": len(paths), "quoted_candidates": len(joined)}


def reporting_candidates(candidates, disclosures):
    columns = ["code", "event_type", "announce_date", "period_end"]
    reports = pd.read_parquet(disclosures, columns=columns).query("event_type == 'report'").copy()
    reports["announce_date"] = pd.to_datetime(reports.announce_date)
    reports = reports.dropna(subset=["announce_date", "period_end"]).sort_values("announce_date")
    reports = reports.drop_duplicates(["code", "period_end"])
    reports["expected_month"] = (reports.announce_date + pd.DateOffset(years=1)).dt.to_period("M")
    months = []
    for day, pool in candidates.groupby("date"):
        known = reports.loc[reports.announce_date.lt(day) & reports.announce_date.ge(day - pd.Timedelta(days=420))]
        expected = day.to_period("M") + 1
        coverage = known.groupby("code").size()
        pool = pool.loc[pool.code.isin(coverage[coverage.ge(4)].index)].copy()
        upcoming = known.loc[known.expected_month.eq(expected), "code"]
        pool["selected"] = pool.code.isin(upcoming)
        pool["score"] = pool.selected.astype(float)
        if not pool.empty:
            months.append(pool)
    return pd.concat(months, ignore_index=True), {"reports": len(reports)}


def targets(rows, mode):
    memberships = {day: set(group.loc[group.selected, "code"]) for day, group in rows.groupby("date")}

    def select(day, rank, _units):
        elected = [code for code in rank if code in memberships[day]]
        if mode == "value":
            return elected[:max(1, len(rank) // 5)] or rank
        if not elected or len(elected) == len(rank):
            return rank
        if mode == "reporting":
            return elected
        return [code for code in rank if code not in memberships[day]]

    return select


def monthly_spread(eligible, sessions, opening):
    result = []
    for day, group in eligible.groupby("date"):
        start = sessions.get_loc(day) + 1
        end_signal = sessions[sessions.to_period("M") == day.to_period("M") + 1]
        if end_signal.empty or sessions.get_loc(end_signal[-1]) + 1 >= len(sessions):
            continue
        end = sessions.get_loc(end_signal[-1]) + 1
        if sessions[start] not in opening.index or sessions[end] not in opening.index:
            continue
        returns = opening.loc[sessions[end], group.code] / opening.loc[sessions[start], group.code] - 1
        selected = group.loc[group.selected, "code"]
        control = group.loc[~group.selected, "code"]
        signal, baseline = returns.loc[selected].dropna(), returns.loc[control].dropna()
        if len(signal) and len(baseline):
            result.append((day, len(signal), len(baseline), signal.mean(), baseline.mean(), signal.mean() - baseline.mean()))
    return pd.DataFrame(result, columns=["date", "predicted_n", "other_n", "predicted_return", "other_return", "spread"])


def run(database, output, valuations=None, disclosures=None):
    output.mkdir(parents=True, exist_ok=True)
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    sessions, weekly, month_ends, base, prices, retired, st = load(database, output, dated_opening_limits=True)
    base = base.loc[base.date.lt(sessions[-1])]
    opening, marks, raw_open, previous_close = prices
    terminal_dates = retired[["delist_date", "last_trade"]].max(axis=1)
    for code, terminal in zip(retired.symbol, terminal_dates, strict=True):
        later = marks.index > terminal
        marks.loc[later, code] = 0.
        opening.loc[later, code] = np.nan
        raw_open.loc[later, code] = np.nan
        previous_close.loc[later, code] = np.nan

    def allowed(day, raw_price, reference):
        return observed_opening_eligibility(day, raw_price, reference, st.loc[day])

    if valuations:
        rows, coverage = valuation_candidates(base, valuations)
        modes = ("value",)
    else:
        rows, coverage = reporting_candidates(base, disclosures)
        modes = ("reporting", "other")
    first, last = rows.date.min(), rows.date.max()
    first_entry = sessions[sessions.get_loc(first) + 1]
    next_month_end = month_ends.loc[last.to_period("M") + 1]
    next_position = sessions.get_loc(next_month_end) + 1
    end = sessions[next_position] if next_position < len(sessions) else sessions[-1]
    sessions = sessions[sessions <= end]
    weekly = weekly[(weekly >= first_entry) & (weekly <= end)]
    flags = {"frequency": "monthly", "prepared_prices": prices, "valuation_sessions": weekly,
             "opening_eligibility": allowed}
    baseline = simulate(None, rows, sessions, "A", None, **flags)
    result = {"signal_months": rows.date.nunique(), "period_from": str(first_entry.date()), "through": str(end.date()),
              "median_eligible": float(rows.groupby("date").size().median()), **coverage, "portfolios": {}}
    periods = {"full": (first_entry, end), "through_2016": (first_entry, "2016-12-31"),
               "since_2017": ("2017-01-01", end)} if valuations else {"full": (first_entry, end)}
    for mode in modes:
        strategy = simulate(None, rows, sessions, "A", None, target_selector=targets(rows, mode), **flags)
        equity = pd.concat({"strategy": strategy.nav, "baseline": baseline.nav}, axis=1).reindex(weekly).dropna()
        equity.to_csv(output / f"equity-{mode}.csv", index_label="date")
        result["portfolios"][mode] = {key: metrics(equity, start, last_day) for key, (start, last_day) in periods.items()
                                      if len(equity.loc[start:last_day]) > 2}
        result["portfolios"][mode]["max_drawdown"] = float((equity.strategy / equity.strategy.cummax() - 1).min())
        result["portfolios"][mode]["mean_two_way_turnover"] = float(strategy.loc[strategy.targets.notna(), "turnover"].mean())
        if valuations:
            gross_strategy = simulate(None, rows, sessions, "A", None, target_selector=targets(rows, mode),
                                      fees=(0., 0.), **flags)
            gross_baseline = simulate(None, rows, sessions, "A", None, fees=(0., 0.), **flags)
            gross = pd.concat({"strategy": gross_strategy.nav, "baseline": gross_baseline.nav}, axis=1)
            gross = gross.reindex(weekly).dropna()
            gross_excess = metrics(gross, first_entry, end)["cumulative_net_excess"]
            net_excess = result["portfolios"][mode]["full"]["cumulative_net_excess"]
            fee_impact = gross_excess - net_excess
            scale = max(0., gross_excess / fee_impact) if fee_impact > 0 else None
            result["portfolios"][mode]["gross_excess"] = gross_excess
            result["portfolios"][mode]["linear_break_even_fee_estimate_bp"] = (
                [fee * 10_000 * scale for fee in FEES["A"]] if scale is not None else None)
    if disclosures:
        spreads = monthly_spread(rows, sessions, opening)
        spreads.to_csv(output / "monthly_spread.csv", index=False)
        mo = spreads.spread
        sem = mo.sem()
        critical = student_t.ppf(.975, len(mo) - 1)
        result["monthly_spread"] = {"months": len(mo), "mean": float(mo.mean()), "t": float(mo.mean() / sem),
                                    "ci95": [float(mo.mean() - critical * sem), float(mo.mean() + critical * sem)]}
    rows.to_csv(output / "signals.csv", index=False)
    (output / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--valuations", type=Path)
    mode.add_argument("--disclosures", type=Path)
    print(json.dumps(run(**vars(parser.parse_args()))))
