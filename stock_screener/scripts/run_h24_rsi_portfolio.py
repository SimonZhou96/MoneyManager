"""Supplement H18 Top20 returns and evaluate frozen RSI benchmark portfolios."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from research.xsection_portfolio import simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.h18_technical_signals import RULES
from scripts.run_pivot_models import block_interval
from scripts.run_round5_turnover import load, metrics, observed_opening_eligibility


PERIODS = {
    "full": ("2011-01-01", "2026-09-24"),
    "early": ("2011-01-01", "2018-12-31"),
    "validation": ("2019-01-01", "2026-09-24"),
}


def top20_comparison(archive, output):
    top = pd.read_csv(archive / "entry-top20-h11.csv", parse_dates=["date"])
    pool = pd.read_csv(archive / "entry-quintiles.csv", parse_dates=["date"]).set_index("date")
    monthly = top.groupby("date").net_return.agg(top20="mean", priced_top20="count").join(pool.pool)
    monthly["excess"] = monthly.top20 - monthly.pool
    monthly.to_csv(output / "top20-vs-pool-monthly.csv")
    result = {}
    for name, (start, end) in PERIODS.items():
        sample = monthly.loc[start:end].dropna(subset=["excess"])
        result[name] = {
            "months": len(sample), "priced_top20": int(sample.priced_top20.sum()),
            "top20_monthly_mean": float(sample.top20.mean()),
            "pool_monthly_mean": float(sample.pool.mean()),
            "monthly_excess": float(sample.excess.mean()),
            "ci95": block_interval(sample.excess, 4),
        }
    return result


def run(database, h18, holdings, output):
    output.mkdir(parents=True, exist_ok=True)
    top20 = top20_comparison(h18, output)
    (output / "top20-vs-pool.json").write_text(json.dumps(top20, indent=2) + "\n")
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    sessions, weekly, _, pool, prices, retired, st = load(database, output, dated_opening_limits=True)
    archived = pd.read_csv(holdings, dtype={"code": str}, parse_dates=["date"])
    pool = pool.merge(archived[["date", "code", "target"]], on=["date", "code"], validate="one_to_one")
    if len(pool) != len(archived):
        raise ValueError("H11-B qualification did not match archive")

    bit = 1 << RULES[1:].index("rsi_oversold")
    with duckdb.connect(str(database), read_only=True) as db:
        db.register("pool", pool[["date", "security_id"]])
        flags = db.execute("""
            SELECT pool.date,pool.security_id,
                coalesce(flags & ?,0) != 0 AS rsi_pass
            FROM pool LEFT JOIN read_parquet(?) USING (date,security_id)
        """, [bit, str(h18 / "technical-flags.parquet")]).df()
    pool = pool.merge(flags, on=["date", "security_id"], validate="one_to_one")
    if len(pool) != len(archived):
        raise ValueError("Incomplete month-end RSI join")
    rsi = {day: set(rows.loc[rows.rsi_pass, "code"]) for day, rows in pool.groupby("date")}
    filtered = {day: set(rows.loc[rows.rsi_pass & rows.target, "code"]) for day, rows in pool.groupby("date")}

    opening, marks, raw_open, previous_close = prices
    for row in retired.itertuples():
        terminal = max(stamp for stamp in (row.delist_date, row.last_trade) if pd.notna(stamp))
        marks.loc[marks.index > terminal, row.symbol] = 0.
        for frame in (opening, raw_open, previous_close):
            frame.loc[frame.index > terminal, row.symbol] = np.nan

    def allowed(day, raw, previous):
        return observed_opening_eligibility(day, raw, previous, st.loc[day])

    def select(membership):
        return lambda day, rank, _: [code for code in rank if code in membership[day]]

    options = dict(frequency="monthly", prepared_prices=prices, valuation_sessions=weekly,
                   opening_eligibility=allowed)
    frames = {}
    for name, selector in (("rsi", select(rsi)), ("rsi_h11", select(filtered)), ("pool", None)):
        frames[name] = simulate(None, pool, sessions, "A", None, target_selector=selector, **options)
    first = frames["rsi"].loc[frames["rsi"].targets.notna()].index[0]
    nav = pd.concat({name: frame.nav for name, frame in frames.items()}, axis=1)
    nav = nav.reindex(weekly[weekly >= first]).dropna()
    nav.to_csv(output / "weekly-equity.csv")
    result = {"top20": top20, "pool_rows": len(pool), "portfolios": {}, "paired_increment": {}}
    for name, frame in frames.items():
        trades = frame.loc[frame.targets.notna()]
        summary = {
            "months": len(trades), "empty_target_months": int(trades.targets.eq(0).sum()),
            "median_holdings": float(trades.targets.median()),
            "mean_turnover": float(trades.turnover.mean()), "cumulative_cost": float(frame.cost.sum()),
        }
        if name != "pool":
            values = nav[[name, "pool"]].set_axis(["strategy", "baseline"], axis=1)
            summary["periods"] = {period: metrics(values, start, end) for period, (start, end) in PERIODS.items()}
        result["portfolios"][name] = summary
    diff = nav.pct_change().dropna()
    for name, (start, end) in PERIODS.items():
        paired = diff.loc[start:end, "rsi_h11"] - diff.loc[start:end, "rsi"]
        result["paired_increment"][name] = {
            "weeks": len(paired), "weekly_mean": float(paired.mean()), "ci95": block_interval(paired, 4),
        }
    (output / "summary.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("database", "h18", "holdings", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    run(**vars(parser.parse_args()))
