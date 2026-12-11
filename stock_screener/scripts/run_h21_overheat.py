"""Compare the frozen H21 combined heat rank with H11-B."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from research.xsection_portfolio import simulate
from scripts.audit_a_share_quintiles import verify_inputs
from scripts.run_pivot_models import block_interval
from scripts.run_pivot_portfolio_diagnostics import exclude_bottom
from scripts.run_round5_turnover import load, metrics, observed_opening_eligibility


def run(database, output):
    verify_inputs(database.parent, (database.name,), manifest="a-share-SHA256SUMS.txt")
    output.mkdir(parents=True, exist_ok=True)
    sessions, weekly, month_ends, pool, prices, retired, st = load(database, output, dated_opening_limits=True)
    opening, marks, raw_open, previous_close = prices
    with duckdb.connect(str(database), read_only=True) as db:
        db.register("pool",pool[["date","security_id"]])
        db.execute("SET threads=4")
        features = db.sql("""
            WITH returns AS (
                SELECT security_id, trade_date AS date,
                    CASE WHEN tradestatus=1 AND preclose>0 AND close>0 THEN close/preclose-1 END AS daily,
                    CASE WHEN tradestatus=1 AND preclose>0 AND high>=low AND low>0 THEN (high-low)/preclose END AS amplitude
                FROM bars WHERE adjustflag='3'
            ), rolling AS (
                SELECT security_id,date,stddev_samp(daily) OVER prior AS volatility,
                    avg(amplitude) OVER prior AS amplitude FROM returns
                WINDOW prior AS (PARTITION BY security_id ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW)
            )
            SELECT pool.date,pool.security_id,volatility,amplitude FROM pool JOIN rolling USING(date,security_id)
        """).df()
    heat = pool.merge(features,on=["date","security_id"],validate="one_to_one")
    if len(heat)!=len(pool):
        raise ValueError("Incomplete same-pool H21 features")
    heat["turnover_ratio"] = -heat.score
    fields = ["turnover_ratio","volatility","amplitude"]
    missing = {name:int(count) for name,count in heat[fields].isna().sum().items()}
    heat["score"] = -heat.groupby("date")[fields].rank(pct=True).fillna(.5).mean(axis=1)

    for row in retired.itertuples():
        terminal = max(stamp for stamp in (row.delist_date,row.last_trade) if pd.notna(stamp))
        marks.loc[marks.index>terminal,row.symbol] = 0.
        for frame in (opening,raw_open,previous_close):
            frame.loc[frame.index>terminal,row.symbol] = np.nan

    def allowed(day, raw, previous):
        return observed_opening_eligibility(day,raw,previous,st.loc[day])

    trading = dict(frequency="monthly",prepared_prices=prices,valuation_sessions=weekly,
                   opening_eligibility=allowed)
    h11 = simulate(None,pool,sessions,"A",None,target_selector=exclude_bottom,**trading)
    h21 = simulate(None,heat,sessions,"A",None,target_selector=exclude_bottom,**trading)
    broad = simulate(None,pool,sessions,"A",None,**trading)
    first = h21.loc[h21.targets.notna()].index[0]
    nav = pd.concat({"h11":h11.nav,"h21":h21.nav,"pool":broad.nav},axis=1).reindex(weekly[weekly>=first]).dropna()
    nav.to_csv(output/"weekly-equity.csv")
    result = {"signal_months":int(heat.date.nunique()),"rows":len(heat),"missing_feature_rows":missing,"periods":{}}
    for name,start,end in (("full","2011-01-01","2026-09-24"),("since_2017","2017-01-01","2026-09-24"),
                           ("early","2011-01-01","2018-12-31"),("validation","2019-01-01","2026-09-24")):
        change = nav.pct_change().dropna().loc[start:end]
        diff = change.h21-change.h11
        result["periods"][name] = {"h21":metrics(nav[["h21","pool"]].set_axis(["strategy","baseline"],axis=1),start,end),
                                  "h11":metrics(nav[["h11","pool"]].set_axis(["strategy","baseline"],axis=1),start,end),
                                  "weekly_paired_mean":float(diff.mean()),"paired_ci95":block_interval(diff,4)}
    for name,frame in (("h21",h21),("h11",h11)):
        result[name+"_turnover"] = float(frame.loc[frame.targets.notna(),"turnover"].mean())
        result[name+"_cost"] = float(frame.cost.sum())
    ranked = heat.sort_values(["date","score","code"],ascending=[True,False,True])
    grouped = ranked.groupby("date")
    ranked["quintile"] = 1+grouped.cumcount()*5//grouped.code.transform("size")
    dates = month_ends.iloc[:-1]
    entries = sessions[sessions.get_indexer(dates)+1]
    forward = opening.reindex(entries).shift(-1)/opening.reindex(entries)-1
    forward.index=dates
    forward.index.name="date"
    forward.columns.name="code"
    ranked = ranked.merge(forward.stack().rename("return_month"),on=["date","code"],how="left")
    ranked.to_csv(output/"holdings.csv",index=False)
    means = ranked.groupby(["date","quintile"]).return_month.mean().unstack()
    means.to_csv(output/"quintiles.csv")
    result["gross_quintiles_validation"] = means.loc["2019":].mean().to_dict()
    (output/"summary.json").write_text(json.dumps(result,indent=2,allow_nan=False)+"\n")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    print(json.dumps(run(**vars(parser.parse_args()))))
