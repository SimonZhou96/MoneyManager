"""Measure fixed-horizon, fee-adjusted CAR for the H18 volume rule."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
from scipy.stats import t as student_t


def run(database, signal_path=None, extra_rules=()):
    with duckdb.connect(str(database), read_only=True) as db:
        db.execute("SET threads=4")
        db.execute("SET memory_limit='3GB'")
        db.execute("""
            CREATE TEMP TABLE daily AS
            WITH sessions AS (
                SELECT calendar_date AS day, row_number() OVER (ORDER BY calendar_date) AS session
                FROM trade_calendar WHERE is_trading_day=1
                    AND calendar_date BETWEEN '2010-01-01' AND '2026-09-24'
            ), bars_with_limits AS (
                SELECT b.security_id, day, session, b.open, b.close, b.preclose, b.volume,
                    b.tradestatus=1 AND b.volume>0 AND b.open>0 AND b.close>0 AND b.preclose>0
                      AND b.isST IN (0,1) AS traded,
                    CASE
                      WHEN starts_with(s.symbol, '688') OR starts_with(s.symbol, '689')
                        OR (day >= DATE '2020-08-24' AND (starts_with(s.symbol, '300') OR starts_with(s.symbol, '301')))
                        THEN 0.20
                      WHEN b.isST=1 AND day < DATE '2026-07-06' THEN 0.05
                      ELSE 0.10 END AS limit_rate
                FROM bars b JOIN sessions ON b.trade_date=day
                JOIN security_master s USING (security_id)
                WHERE b.adjustflag='3' AND s.exchange IN ('SSE', 'SZSE')
            )
            SELECT security_id, day, session,
                traded AND round(open*100)<greatest(round(preclose*100)+1,round(round(preclose*100)*(1+limit_rate))) AS can_buy,
                traded AND round(open*100)>least(round(preclose*100)-1,round(round(preclose*100)*(1-limit_rate))) AS can_sell,
                traded AND count(*) OVER preceding=3
                  AND bool_and(coalesce(traded,false)) OVER preceding
                  AND volume > max(volume) OVER preceding AS signal,
                CASE WHEN traded AND lead(traded) OVER ordered AND lead(session) OVER ordered=session+1
                  THEN close/open * (lead(open) OVER ordered / lead(preclose) OVER ordered)-1 END AS daily_return
            FROM bars_with_limits
            WINDOW ordered AS (PARTITION BY security_id ORDER BY session),
                preceding AS (PARTITION BY security_id ORDER BY session ROWS BETWEEN 3 PRECEDING AND 1 PRECEDING)
        """)
        db.execute("""
            CREATE TEMP TABLE excess AS
            SELECT *, daily_return - avg(daily_return) OVER (PARTITION BY day) AS excess_return FROM daily
        """)
        if signal_path is not None:
            db.execute("""CREATE TEMP TABLE technical AS
                SELECT security_id, CAST(date AS DATE) AS day, flags FROM read_parquet(?)""", [str(signal_path)])
            masks = ["signal", *(f"(coalesce(flags,0) & {1 << i}) != 0" for i in range(len(extra_rules)))]
            join = "LEFT JOIN technical USING (security_id, day)"
        else:
            masks, join = ["signal"], ""
        names = ("volume_spike_prior3", *extra_rules)
        aggregates = ", ".join(
            f"count(*) FILTER (WHERE {mask}) AS n{i}, sum(car) FILTER (WHERE {mask}) AS car{i}"
            for i, mask in enumerate(masks)
        )
        summary = {name: {} for name in names}
        for horizon in (5, 20, 60):
            clusters = db.sql(f"""
                WITH windows AS (
                    SELECT security_id, day, session, signal, lead(can_buy) OVER path AS entry_ok,
                        lead(can_sell,{horizon + 1}) OVER path AS exit_ok,
                        lead(session,{horizon + 1}) OVER path AS exit_session,
                        lead(day,{horizon + 1}) OVER path AS exit_day,
                        count(excess_return) OVER holding AS priced_days,
                        sum(excess_return) OVER holding - 0.003 AS car
                    FROM excess
                    WINDOW path AS (PARTITION BY security_id ORDER BY session),
                        holding AS (PARTITION BY security_id ORDER BY session ROWS BETWEEN 1 FOLLOWING AND {horizon} FOLLOWING)
                )
                SELECT day, {aggregates}
                FROM windows {join}
                WHERE entry_ok AND exit_ok AND exit_session=session+{horizon + 1}
                  AND priced_days={horizon}
                  AND (day < DATE '2019-01-01') = (exit_day < DATE '2019-01-01')
                GROUP BY day ORDER BY day
            """).df()
            for i, name in enumerate(names):
                sample = clusters.loc[clusters[f"n{i}"].gt(0), ["day", f"n{i}", f"car{i}"]]
                sample = sample.set_axis(["day", "events", "total_car"], axis=1)
                periods = {}
                for period, frame in sample.groupby(np.where(sample.day.lt("2019-01-01"), "2010–2018", "2019–2026")):
                    n = int(frame.events.sum())
                    days = len(frame)
                    mean = float(frame.total_car.sum() / n)
                    residual = (frame.total_car - mean * frame.events) / n
                    se = float(np.sqrt(residual.pow(2).sum() * days / (days - 1))) if days > 1 else 0
                    margin = float(student_t.ppf(.975, days - 1) * se) if se else None
                    periods[period] = {
                        "events": n, "dates": days, "mean": mean, "t": mean / se if se else None,
                        "ci95": [mean-margin, mean+margin] if margin is not None else None,
                    }
                summary[name][horizon] = periods
    if signal_path is None:
        return summary["volume_spike_prior3"]
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.database)
    if any(len(periods) != 2 for periods in result.values()):
        raise SystemExit("Expected both historical periods at every horizon")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False))
