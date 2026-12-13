"""Replay H11 monthly abnormal turnover from the local BaoStock snapshot."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from research.xsection_portfolio import FEES, signal_days, simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_pivot_portfolio_diagnostics import exclude_bottom
from scripts.run_pivot_models import block_interval
from scripts.run_pivot_slow_and_cost import aligned_nav, bootstrap_ir, ir

START, END = pd.Timestamp("2011-01-01"), pd.Timestamp("2026-09-24")
BOUNDARY = pd.Timestamp("2017-01-01")
CHINEXT_REFORM = pd.Timestamp("2020-08-24")
ST_REFORM = pd.Timestamp("2026-07-06")


def observed_opening_eligibility(date, prices, previous_close, st):
    codes = prices.index.astype(str)
    growth = codes.str.startswith(("688", "689"))
    if date >= CHINEXT_REFORM:
        growth |= codes.str.startswith(("300", "301"))
    rates = pd.Series(np.where(growth, .20, .10), index=prices.index)
    if date < ST_REFORM:
        rates.loc[~growth & st.eq(1)] = .05
    prior_cents = np.rint(previous_close * 100)
    raw_cents = np.rint(prices * 100)
    upper = np.maximum(prior_cents + 1, np.floor(prior_cents * (1 + rates) + .500000001))
    lower = np.minimum(prior_cents - 1, np.floor(prior_cents * (1 - rates) + .500000001))
    priced = prices.gt(0) & previous_close.gt(0) & st.isin([0, 1])
    return priced & raw_cents.lt(upper), priced & raw_cents.gt(lower)


def read_h11_candidates(db):
    """Compute the original H11 eligibility and score for registered signal dates."""
    candidates = db.sql("""
        WITH features AS (
            SELECT b.trade_date AS date, s.symbol AS code, b.security_id,
                b.isST, b.tradestatus, b.close, b.volume, b.turn,
                COUNT(*) OVER long_window AS observations,
                AVG(CASE WHEN b.tradestatus=1 AND b.turn>0 THEN b.turn END) OVER short_window AS short_turn,
                AVG(CASE WHEN b.tradestatus=1 AND b.turn>0 THEN b.turn END) OVER long_window AS long_turn
            FROM bars b JOIN security_master s USING (security_id)
            WHERE b.adjustflag='3' AND b.trade_date <= (SELECT MAX(date) FROM signals)
              AND b.trade_date >= COALESCE(s.list_date, b.trade_date)
              AND b.trade_date <= COALESCE(s.delist_date, b.trade_date)
            WINDOW short_window AS (PARTITION BY b.security_id ORDER BY b.trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                   long_window AS (PARTITION BY b.security_id ORDER BY b.trade_date ROWS BETWEEN 249 PRECEDING AND CURRENT ROW)
        )
        SELECT f.date, f.code, f.security_id, f.close*f.volume*100/f.turn AS size,
               -f.short_turn/f.long_turn AS score
        FROM features f JOIN signals USING (date)
        WHERE f.observations=250 AND f.isST=0 AND f.tradestatus=1 AND f.turn>0
          AND f.volume>0 AND f.close>0 AND f.long_turn>0 AND f.short_turn>0
    """).df()
    candidates = candidates.dropna(subset=["size", "score"]).sort_values(["date", "size", "code"])
    counts = candidates.groupby("date")
    candidates = candidates.loc[counts.cumcount().ge(counts.code.transform("size").mul(.30).apply(np.floor))]
    if candidates.duplicated(["date", "code"]).any():
        raise ValueError("Duplicate monthly security key")
    return candidates


def load(database, output, dated_opening_limits=False):
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET memory_limit='6GB'")
        db.execute("SET threads=4")
        db.execute("SET temp_directory=?", [str(output / "duckdb-temp")])
        sessions = pd.DatetimeIndex(db.sql("""
            SELECT calendar_date FROM trade_calendar
            WHERE is_trading_day=1 AND calendar_date BETWEEN DATE '2011-01-01' AND DATE '2026-09-24'
            ORDER BY calendar_date
        """).df().calendar_date)
        month_ends = signal_days(sessions, "monthly")
        weekly = pd.DatetimeIndex(signal_days(sessions, "weekly"))
        monthly_entries = sessions[sessions.get_indexer(month_ends.iloc[:-1]) + 1]
        db.register("signals", month_ends.to_frame("date").reset_index(drop=True))
        db.register("evaluation", weekly.union(monthly_entries).to_frame(index=False, name="date"))
        candidates = read_h11_candidates(db)
        securities = candidates[["security_id", "code"]].drop_duplicates()
        if not securities.code.is_unique:
            raise ValueError("Code reuse requires a distinct book identity")
        db.register("selected_securities", securities)
        quotes = db.sql("""
            WITH grid AS (
                SELECT e.date, s.security_id, s.code FROM evaluation e CROSS JOIN selected_securities s
            ), traded AS (
                SELECT b.security_id, b.trade_date, b.open, b.preclose, b.isST,
                       EXP(SUM(LN(b.close/b.preclose)) OVER through_close) AS adjusted_close,
                       b.open/b.preclose * EXP(COALESCE(SUM(LN(b.close/b.preclose)) OVER before_open, 0)) AS adjusted_open
                FROM bars b JOIN selected_securities s USING (security_id)
                WHERE b.adjustflag='3' AND b.tradestatus=1 AND b.open>0 AND b.close>0 AND b.preclose>0
                WINDOW through_close AS (PARTITION BY b.security_id ORDER BY b.trade_date ROWS UNBOUNDED PRECEDING),
                       before_open AS (PARTITION BY b.security_id ORDER BY b.trade_date
                                       ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
            ), observed AS (
                SELECT g.date, g.code, t.trade_date, t.open, t.preclose, t.adjusted_open, t.adjusted_close, t.isST
                FROM grid g ASOF LEFT JOIN traded t
                  ON g.security_id=t.security_id AND g.date>=t.trade_date
            )
            SELECT o.date, o.code,
                   CASE WHEN o.date=o.trade_date THEN o.adjusted_open END AS opening,
                   CASE WHEN o.date=o.trade_date THEN o.adjusted_open ELSE o.adjusted_close END AS mark,
                   CASE WHEN o.date=o.trade_date THEN o.open END AS raw_open,
                   CASE WHEN o.date=o.trade_date THEN o.preclose END AS previous_close,
                   CASE WHEN o.date=o.trade_date THEN o.isST END AS st_status
            FROM observed o
        """).df()
        retired = db.sql("""
            SELECT s.symbol, s.delist_date,
                   MAX(b.trade_date) FILTER (WHERE b.adjustflag='3' AND b.tradestatus=1 AND b.close>0) AS last_trade
            FROM security_master s JOIN selected_securities t USING (security_id)
            LEFT JOIN bars b USING (security_id)
            WHERE s.delist_date BETWEEN DATE '2011-01-01' AND DATE '2026-09-24'
            GROUP BY s.symbol, s.delist_date
        """).df()
    prices = tuple(quotes.pivot(index="date", columns="code", values=field)
                   for field in ("opening", "mark", "raw_open", "previous_close"))
    st = quotes.pivot(index="date", columns="code", values="st_status") if dated_opening_limits else None
    return sessions, weekly, month_ends, candidates, prices, retired, st


def metrics(weekly, start, end):
    absolute = weekly.pct_change().dropna().loc[start:end]
    excess = absolute.strategy - absolute.baseline
    total = absolute.add(1).prod() - 1
    count = len(excess)
    return {
        "weeks": count, "net_ir": ir(excess), "net_ir_ci": bootstrap_ir([excess]),
        "weekly_net_excess_ci": block_interval(excess, 4),
        "strategy_total": float(total.strategy), "baseline_total": float(total.baseline),
        "cumulative_net_excess": float(total.strategy - total.baseline),
        "minimum_detectable_ir_iid": float(2.802 * np.sqrt(52 / count)),
    }


def run(database, output, retirement_stress=False, dated_opening_limits=False):
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    output.mkdir(parents=True, exist_ok=True)
    sessions, weekly, month_ends, candidates, prices, retired, st = load(database, output, dated_opening_limits)
    if retirement_stress:
        opening, marks, raw_open, previous_close = prices
        terminal_dates = retired[["delist_date", "last_trade"]].max(axis=1)
        for code, terminal in zip(retired.symbol, terminal_dates, strict=True):
            later = marks.index > terminal
            marks.loc[later, code] = 0.
            opening.loc[later, code] = np.nan
            raw_open.loc[later, code] = np.nan
            previous_close.loc[later, code] = np.nan
    flags = dict(frequency="monthly", prepared_prices=prices, valuation_sessions=weekly)
    if st is not None:
        def eligibility(day, raw_price, reference):
            return observed_opening_eligibility(day, raw_price, reference, st.loc[day])

        flags["opening_eligibility"] = eligibility
    strategy = simulate(None, candidates, sessions, "A", None, target_selector=exclude_bottom, **flags)
    benchmark = simulate(None, candidates, sessions, "A", None, **flags)
    first = strategy.loc[strategy.targets.notna()].index[0]
    nav, _ = aligned_nav(strategy, benchmark, weekly[weekly >= first])
    periods = {
        "full": (START, END), "paper_overlap": (START, "2016-12-31"),
        "post_paper": (BOUNDARY, END),
    }
    result = {name: metrics(nav, start, end) for name, (start, end) in periods.items()}
    before = strategy.loc[strategy.targets.notna()]
    broad = benchmark.loc[benchmark.targets.notna()]
    pd.testing.assert_series_equal(before.targets, before.eligible - before.eligible // 5, check_names=False)
    post = result["post_paper"]
    passed = bool(result["full"]["net_ir"] >= .5 and post["cumulative_net_excess"] > 0
                  and post["weekly_net_excess_ci"] and post["weekly_net_excess_ci"][0] > 0)

    ranked = candidates.sort_values(["date", "score", "code"], ascending=[True, False, True])
    by_signal = ranked.groupby("date")
    rank = by_signal.cumcount()
    size = by_signal.code.transform("size")
    ranked["quintile"] = 1 + rank * 5 // size
    ranked["target"] = rank.lt(size - size // 5)
    opening = prices[0]
    signal_dates = month_ends.iloc[:-1]
    entry_dates = sessions[sessions.get_indexer(signal_dates) + 1]
    lookup = pd.Series(entry_dates, index=signal_dates)
    ranked["entry"] = ranked.date.map(lookup)
    forward = (opening.reindex(entry_dates).shift(-1) / opening.reindex(entry_dates) - 1)
    forward.columns.name = "code"
    returns = forward.stack().rename("return_month").rename_axis(index=["entry", "code"]).reset_index()
    labeled = ranked.merge(returns, on=["entry", "code"], validate="one_to_one")
    groups = labeled.groupby(["date", "quintile"]).return_month.mean().unstack()
    all_returns = labeled.groupby("date").return_month.mean()
    groups["low_turnover_minus_pool"] = groups[1] - all_returns
    groups["pool_minus_high_turnover"] = all_returns - groups[5]

    ranked.loc[ranked.entry.notna(), ["date", "entry", "code", "score", "quintile", "target"]].to_csv(
        output / "holdings.csv", index=False)
    nav.to_csv(output / "weekly-equity.csv")
    pd.concat({"strategy": strategy, "baseline": benchmark}, axis=1).to_csv(output / "portfolio_equity.csv")
    groups.to_csv(output / "quintile_returns.csv")
    retired.to_csv(output / "unverified-retirements.csv", index=False)
    payload = {
        "status": "historical_diagnostic", "passes_historical_gate": passed, "trial_count": 1,
        "zero_recovery_retirement_stress": retirement_stress,
        "dated_opening_limits": dated_opening_limits,
        "buy_fee": FEES["A"][0], "sell_fee": FEES["A"][1], "periods": result,
        "rebalance_count": len(before), "mean_strategy_turnover": float(before.turnover.mean()),
        "mean_benchmark_turnover": float(broad.turnover.mean()),
        "low_turnover_minus_pool": float(groups.low_turnover_minus_pool.mean()),
        "pool_minus_high_turnover": float(groups.pool_minus_high_turnover.mean()),
        "retired_universe_codes": len(retired),
        "monthly_pair_count": len(labeled),
        "max_weekly_absolute_strategy_return": float(nav.strategy.pct_change().abs().max()),
    }
    (output / "summary.json").write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n")
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--retirement-stress", action="store_true")
    parser.add_argument("--dated-opening-limits", action="store_true")
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(args.database.parent.resolve()):
        parser.error("--output must be outside the database archive")
    print(json.dumps(run(args.database, args.output, args.retirement_stress, args.dated_opening_limits),
                     ensure_ascii=False))
