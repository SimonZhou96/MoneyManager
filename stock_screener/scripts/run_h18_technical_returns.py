"""Replay repository-default bullish technical rules and summarize H18 returns."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from scripts.h18_technical_signals import RULES, technical_flags
from scripts.run_h18_volume_returns import run
from strategy import (
    TECHNICAL_PATTERN_DEFINITIONS, analyze_technical_pattern, check_ema_breakout,
    check_zuoyi_strategy, compute_daily_volume_vs_prior3_and_pct_change, get_latest_rsi,
)


def adjusted_bars(raw):
    prices = ["open", "high", "low", "close"]
    o, h, l, c = (raw[column] for column in prices)
    valid = (o.gt(0) & l.gt(0) & c.gt(0) & h.ge(o) & h.ge(c)
             & l.le(o) & l.le(c) & raw.preclose.gt(0) & raw.volume.gt(0))
    bars = raw.loc[valid].copy()
    scale = (bars.close.shift() / bars.preclose).fillna(1).cumprod()
    bars[prices] = bars[prices].mul(scale, axis=0)
    if not np.isfinite(bars[prices]).all().all():
        raise ValueError("Nonfinite adjusted quote")
    return bars


def audit(frame, flags, matches, totals):
    for rule, values in flags.items():
        for side in (True, False):
            candidates = np.flatnonzero(values.eq(side).to_numpy())
            if not len(candidates):
                continue
            index = candidates[len(candidates) // 2]
            prefix = frame.iloc[:index+1]
            if rule in TECHNICAL_PATTERN_DEFINITIONS:
                expected = analyze_technical_pattern(prefix, rule).satisfied
            elif rule == "zuoyi_bullish_signal":
                expected = check_zuoyi_strategy(prefix, include_bearish=False).satisfied
            elif rule == "ema_breakout":
                expected = check_ema_breakout(prefix)[0].is_satisfied()
            elif rule == "rsi_oversold":
                rsi = get_latest_rsi(prefix)
                expected = rsi is not None and rsi <= 30
            else:
                pct = compute_daily_volume_vs_prior3_and_pct_change(prefix)[2]
                expected = pct is not None and 4 <= pct <= 4.5
            matches[rule] += int(expected == side)
            totals[rule] += 1


def archive_signals(database, output):
    matches, totals = (dict.fromkeys(RULES[1:], 0) for _ in range(2))
    with duckdb.connect(str(database), read_only=True) as db:
        ids = [row[0] for row in db.sql("SELECT security_id FROM security_master ORDER BY 1").fetchall()]
        with pq.ParquetWriter(output, pa.schema([("security_id", pa.string()),
                                               ("date", pa.timestamp("us")), ("flags", pa.uint32())])) as writer:
            for start in range(0, len(ids), 100):
                batch = db.execute("""
                    SELECT security_id, trade_date AS date, open, high, low, close, preclose, volume
                    FROM bars WHERE adjustflag='3' AND tradestatus=1 AND security_id IN (SELECT unnest(?))
                      AND trade_date BETWEEN DATE '2010-01-01' AND DATE '2026-09-24'
                    ORDER BY security_id, date
                """, [ids[start:start+100]]).df()
                signals = []
                for security, raw in batch.groupby("security_id", sort=False):
                    frame = adjusted_bars(raw)
                    flags = technical_flags(frame)
                    if len(frame) >= 200 and totals["hammer_reversal"] < 80:
                        audit(frame, flags, matches, totals)
                    mask = np.zeros(len(frame), dtype=np.uint32)
                    for bit, name in enumerate(RULES[1:]):
                        mask |= flags[name].to_numpy(dtype=np.uint32) << bit
                    selected = mask != 0
                    signals.append(pd.DataFrame({"security_id": str(security),
                                                 "date": frame.date.to_numpy()[selected], "flags": mask[selected]}))
                if signals:
                    writer.write_table(pa.Table.from_pandas(pd.concat(signals, ignore_index=True),
                                                            schema=writer.schema, preserve_index=False))
    mismatches = {name: totals[name]-matches[name] for name in totals if totals[name] != matches[name]}
    if mismatches:
        raise ValueError(f"Rules disagree with runtime prefixes: {mismatches}")
    return {name: {"matches": matches[name], "checked": totals[name]} for name in totals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    masks = args.output / "technical-flags.parquet"
    checks = archive_signals(args.database, masks)
    (args.output / "technical-audit.json").write_text(json.dumps(checks, indent=2) + "\n")
    print("Rule comparisons:", sum(row["checked"] for row in checks.values()), flush=True)
    returns = run(args.database, masks, RULES[1:])
    (args.output / "technical-returns.json").write_text(json.dumps(returns, ensure_ascii=False, indent=2) + "\n")
    print("Compared", len(returns), "rules", flush=True)
