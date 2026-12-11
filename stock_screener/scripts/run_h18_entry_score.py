"""Replay month-end entry scores and their overlap with H11-B."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from api.screen_service import select_unified_bullish_top_candidates
from scoring.entry_scorer import EntryScorer
from scripts.h18_technical_signals import RULES
from scripts.run_pivot_models import block_interval
from scripts.run_round5_turnover import load, observed_opening_eligibility


def entry_score(mask, scorer):
    details = [
        {"rule_key": rule, "rule_type": "strategy", "strategy_category": "technical", "result": "pass"}
        for bit, rule in enumerate(RULES) if mask & (1 << bit)
    ]
    return scorer.compute(details).entry_score


def run(database, flags, archive, output):
    output.mkdir(parents=True, exist_ok=True)
    _, _, month_ends, candidates, prices, _, st = load(database, output, dated_opening_limits=True)
    opening, _, raw_open, previous_close = prices
    base = pd.read_csv(archive, dtype={"code": str}, parse_dates=["date", "entry"])
    pool = candidates.merge(base, on=["date", "code"], suffixes=("", "_archived"), validate="one_to_one")
    expected = candidates.loc[candidates.date.isin(month_ends.iloc[:-1])]
    if len(pool) != len(base) or len(pool) != len(expected) or not np.allclose(pool.score, pool.score_archived):
        raise ValueError("H11-B archived eligibility differs from the replay")
    pool["h11_flag"] = ~pool.target

    with duckdb.connect(str(database), read_only=True) as db:
        db.register("pool", pool[["date", "security_id"]])
        signals = db.execute("""
            WITH windows AS (
                SELECT trade_date AS date, security_id, volume,
                    tradestatus=1 AND volume>0 AND open>0 AND close>0 AND preclose>0
                        AND isST IN (0,1) AS traded,
                    count(*) OVER prior AS prior_count, max(volume) OVER prior AS max_volume,
                    bool_and(coalesce(tradestatus=1 AND volume>0 AND open>0
                        AND close>0 AND preclose>0 AND isST IN (0,1), false)) OVER prior AS all_traded
                FROM bars WHERE adjustflag='3'
                WINDOW prior AS (PARTITION BY security_id ORDER BY trade_date
                                 ROWS BETWEEN 3 PRECEDING AND 1 PRECEDING)
            )
            SELECT pool.date, pool.security_id, coalesce(flags, 0) * 2
                + CAST(coalesce(traded AND prior_count=3 AND all_traded AND volume>max_volume,false) AS INTEGER) AS mask
            FROM pool JOIN windows USING (date,security_id)
            LEFT JOIN read_parquet(?) USING (date,security_id)
        """, [str(flags)]).df()
    pool = pool.merge(signals, on=["date", "security_id"], validate="one_to_one")
    if len(pool) != len(base):
        raise ValueError("Incomplete month-end signal join")
    scorer = EntryScorer()
    pool["entry_score"] = pool["mask"].map({m: entry_score(int(m), scorer) for m in pool["mask"].unique()})
    ranked = pool.sort_values(["date", "entry_score", "code"])
    by_day = ranked.groupby("date")
    ranked["entry_group"] = 1 + by_day.cumcount() * 5 // by_day.code.transform("size")

    overlap = {}
    for i, name in enumerate(RULES):
        matches = (ranked["mask"].to_numpy(dtype=np.int64) & (1 << i)) != 0
        overlap[name] = {"count": int((matches & ranked.h11_flag).sum()), "total": int(matches.sum())}
    top_rows = []
    for day, sample in ranked.loc[ranked["mask"].ne(0)].groupby("date"):
        options = sample[["code", "entry_score", "h11_flag"]].assign(total_match_count=1)
        top_rows.extend({"date": day, **row} for row in select_unified_bullish_top_candidates(options.to_dict("records")))
    top = pd.DataFrame(top_rows)
    pd.DataFrame(overlap).T.to_csv(output / "entry-rule-h11-overlap.csv", index_label="rule")

    entries = list(dict.fromkeys(base.entry.sort_values()))
    exit_dates = dict(zip(entries[:-1], entries[1:], strict=True))
    for date, subset in ranked.groupby("date"):
        start = subset.entry.iloc[0]
        end = exit_dates.get(start)
        if end is None or (date.year < 2019) != (end.year < 2019):
            continue
        codes = subset.code
        buy, _ = observed_opening_eligibility(start, raw_open.loc[start,codes],
                                               previous_close.loc[start,codes], st.loc[start,codes])
        _, sell = observed_opening_eligibility(end, raw_open.loc[end,codes],
                                               previous_close.loc[end,codes], st.loc[end,codes])
        realized = (opening.loc[end,codes] / opening.loc[start,codes] - 1 - 0.003).where(buy & sell)
        ranked.loc[subset.index, "net_return"] = realized.to_numpy()
    top = top.merge(ranked[["date", "code", "net_return"]], on=["date", "code"], validate="one_to_one")
    top.to_csv(output / "entry-top20-h11.csv", index=False)
    monthly = ranked.groupby(["date", "entry_group"]).net_return.mean().unstack()
    monthly["pool"] = ranked.groupby("date").net_return.mean()
    monthly["spread"] = monthly[5] - monthly[1]
    monthly.to_csv(output / "entry-quintiles.csv")
    summary = {"pool_rows": len(ranked), "priced_rows": int(ranked.net_return.count()),
               "top20": {"total": len(top), "count": int(top.h11_flag.sum()), "months": int(top.date.nunique())},
               "overlap": overlap, "returns": {}}
    for name, series in monthly.groupby(np.where(monthly.index.year < 2019, "2011–2018", "2019–2026")):
        comparable = series.dropna()
        summary["returns"][name] = {"months": len(comparable), "mean": comparable.mean().to_dict(),
                                     "spread_ci95": block_interval(comparable.spread, 4)}
    top_grouped = top.groupby(["date", "h11_flag"]).net_return.mean().unstack()
    top_spread = (top_grouped[False] - top_grouped[True]).dropna()
    summary["top20_spread"] = {}
    for period, sample in top_spread.groupby(np.where(top_spread.index.year < 2019, "2011–2018", "2019–2026")):
        summary["top20_spread"][period] = {"months": len(sample), "mean": float(sample.mean()),
                                           "ci95": block_interval(sample, 4)}
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("database", "flags", "archive", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    args = parser.parse_args()
    result = run(**vars(args))
    (args.output / "entry-score-summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False))
