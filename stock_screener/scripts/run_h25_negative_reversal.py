"""Replay the frozen H25 abnormal negative daytime reversal signal."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from research.xsection_portfolio import simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_pivot_models import block_interval
from scripts.run_round5_turnover import load, metrics, observed_opening_eligibility


def signal_rows(database, pool):
    with duckdb.connect(str(database),read_only=True) as db:
        db.register("pool",pool)
        return db.sql("""
            WITH candidates AS (
                SELECT security_id, trade_date, open, close, preclose, high, low,
                    CASE
                    WHEN starts_with(s.symbol,'688') OR starts_with(s.symbol,'689')
                      OR (trade_date>=DATE '2020-08-24' AND starts_with(s.symbol,'30')) THEN .20
                    WHEN isST=1 AND trade_date<DATE '2026-07-06' THEN .05
                    ELSE .10 END AS rate
                FROM bars JOIN security_master s USING (security_id)
                WHERE adjustflag='3' AND tradestatus=1 AND isST IN (0,1)
                    AND open>0 AND close>0 AND preclose>0 AND volume>0
            ), monthly AS (
                SELECT security_id,date_trunc('month',trade_date)::DATE AS month,
                       avg(CAST(open>preclose AND close<open AS INTEGER)) AS frequency
                FROM candidates
                WHERE NOT (high=low AND (round(open*100)>=round(round(preclose*100)*(1+rate))
                                       OR round(open*100)<=round(round(preclose*100)*(1-rate))))
                GROUP BY 1,2 HAVING count(*)>=15
            ), history_window AS (
                SELECT security_id,month,frequency,
                    count(*) OVER previous AS coverage, avg(frequency) OVER previous AS base
                FROM monthly
                WINDOW previous AS (PARTITION BY security_id ORDER BY month
                    RANGE BETWEEN INTERVAL '12 months' PRECEDING AND INTERVAL '1 month' PRECEDING)
            )
            SELECT pool.date,pool.security_id,pool.code,pool.size,pool.target,
                   frequency/base AS score
            FROM pool JOIN history_window ON pool.security_id=history_window.security_id
                AND date_trunc('month',pool.date)::DATE=history_window.month
            WHERE coverage=12 AND base>0
        """).df()


def diagnostics(rows, entries, opening, output):
    gross=opening.reindex(entries).shift(-1)/opening.reindex(entries)-1
    gross.index=entries.index
    gross.index.name="date"
    gross.columns.name="code"
    ranked=rows.merge(gross.stack().rename("return_month"),on=["date","code"],how="left")
    ranked.to_csv(output/"holdings.csv",index=False)
    quintiles=ranked.groupby(["date","quintile"]).return_month.mean().unstack()
    quintiles.to_csv(output/"quintiles.csv")
    ranked["size_group"] = 1 + (ranked.groupby("date").size_pct.rank(method="first")-1)*3//ranked.groupby("date").code.transform("size")
    panels = []
    # Re-rank within each month and size tier.
    for size, panel in ranked.groupby("size_group"):
        panel=panel.sort_values(["date","score","code"],ascending=[True,False,True])
        group=panel.groupby("date")
        panel["tier_quintile"]=1+group.cumcount()*5//group.code.transform("size")
        table=panel.groupby(["date","tier_quintile"]).return_month.mean().unstack()
        panels.append(table.assign(size_group=int(size),top_minus_bottom=table[1]-table[5]))
    strata=pd.concat(panels)
    strata.to_csv(output/"size-quintiles.csv")
    return {"validation_quintiles_high_to_low":quintiles.loc["2019":].mean().to_dict(),
            "validation_size_top_minus_bottom":strata.loc[strata.index.year>=2019].groupby("size_group").top_minus_bottom.mean().to_dict()}


def run(database, archive, output):
    verify_inputs(database.parent,(database.name,),manifest="a-share-SHA256SUMS.txt")
    output.mkdir(parents=True,exist_ok=True)
    sessions,weekly,_,pool,prices,retired,st=load(database,output,dated_opening_limits=True)
    original=pd.read_csv(archive,dtype={"code":str},parse_dates=["date","entry"])
    pool=pool.merge(original[["date","code","target"]],on=["date","code"],validate="one_to_one")
    if len(pool)!=len(original):
        raise ValueError("H11-B archive mismatch")
    rows=signal_rows(database,pool)
    rows=rows.sort_values(["date","score","code"],ascending=[True,False,True])
    by_day=rows.groupby("date")
    counts=by_day.code.transform("size")
    rows["quintile"]=1+by_day.cumcount()*5//counts
    rows["size_pct"]=by_day["size"].rank(pct=True)
    rows["high"]=by_day.cumcount().lt(counts//5)
    memberships={day:set(group.loc[group.high,"code"]) for day,group in rows.groupby("date")}
    filtered={day:set(group.loc[group.high & group.target,"code"]) for day,group in rows.groupby("date")}
    missing_months = [str(day.date()) for day in sorted(set(pool.date) - memberships.keys())]
    opening,marks,raw_open,preclose=prices
    for row in retired.itertuples():
        terminal=max(stamp for stamp in (row.delist_date,row.last_trade) if pd.notna(stamp))
        marks.loc[marks.index>terminal,row.symbol]=0.
        for frame in (opening,raw_open,preclose):
            frame.loc[frame.index>terminal,row.symbol]=np.nan

    def eligibility(day,raw,previous):
        return observed_opening_eligibility(day,raw,previous,st.loc[day])

    def selector(lookup):
        return lambda day,rank,_: [code for code in rank if code in lookup[day]]

    options=dict(frequency="monthly",prepared_prices=prices,valuation_sessions=weekly,opening_eligibility=eligibility)
    results={name:simulate(None,rows,sessions,"A",None,target_selector=choice,**options)
             for name,choice in (("pool",None),("h25",selector(memberships)),("h25_h11",selector(filtered)))}
    first=results["pool"].loc[results["pool"].targets.notna()].index[0]
    nav=pd.concat({name:frame.nav for name,frame in results.items()},axis=1).reindex(weekly[weekly>=first]).dropna()
    nav.to_csv(output/"weekly-equity.csv")
    periods={"full":("2011-01-01","2026-09-24"),"early":("2011-01-01","2018-12-31"),
             "validation":("2019-01-01","2026-09-24")}
    summary={"signal_months":len(memberships),"pool_rows":len(pool),"scored_rows":len(rows),"missing_signal_months":missing_months,"trial_count":1,"variants":{}}
    for name in ("h25","h25_h11"):
        trades=results[name].loc[results[name].targets.notna()]
        pair=nav[[name,"pool"]].set_axis(["strategy","baseline"],axis=1)
        summary["variants"][name]={
            **{period:metrics(pair,start,end) for period,(start,end) in periods.items()},
            "mean_turnover":float(trades.turnover.mean()),
            "max_drawdown":float((nav[name]/nav[name].cummax()-1).min()),
            "median_holdings":float(trades.targets.median()),
            "cost":float(results[name].cost.sum())}
    incremental=nav.pct_change().dropna().loc["2019":]
    paired=incremental.h25_h11-incremental.h25
    summary["validation_h11_increment"]={"mean":float(paired.mean()),"ci95":block_interval(paired,4)}
    entries=original[["date","entry"]].drop_duplicates().set_index("date").entry.sort_index()
    summary.update(diagnostics(rows,entries,opening,output))
    (output/"summary.json").write_text(json.dumps(summary,indent=2,allow_nan=False)+"\n")
    return summary


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for option in ("database","archive","output"):
        parser.add_argument(f"--{option}",type=Path,required=True)
    run(**vars(parser.parse_args()))
