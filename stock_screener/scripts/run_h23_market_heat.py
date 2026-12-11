"""Describe subsequent index moves by a frozen A-share market-heat grouping."""

import argparse
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd



def run(database, index_dir, output):
    with duckdb.connect(str(database),read_only=True) as db:
        market=db.sql("""
            SELECT calendar_date AS date, sum(amount) AS amount
            FROM trade_calendar JOIN bars ON calendar_date=trade_date
            JOIN security_master USING(security_id)
            WHERE is_trading_day=1 AND adjustflag='3' AND tradestatus=1 AND amount>0
                AND exchange IN ('SSE','SZSE')
            GROUP BY 1 ORDER BY 1
        """).df().set_index("date")
        sse=db.sql("SELECT trade_date AS date,close FROM index_daily WHERE baostock_code='sh.000001'").df()
    heat=market.amount.rolling(20).mean()/market.amount.rolling(250).mean()
    calibration=heat.loc[:"2018"].dropna()
    edges=calibration.quantile([.2,.4,.6,.8]).tolist()
    signal=pd.cut(heat.loc["2019":],[-np.inf,*edges,np.inf],labels=range(1,6)).dropna()
    result={"calibration_days":len(calibration),"edges":edges,"signal_days":len(signal),"markets":{}}
    tables=[]
    for name in ("SSE","SSE_D9","HSI","NDX"):
        frame=sse if name=="SSE" else pd.DataFrame(json.loads(
            (index_dir/f"{name.split('_')[0]}.json").read_text())["bars"])
        close=frame.assign(date=pd.to_datetime(frame.date)).set_index("date").close.sort_index()
        if name=="SSE":
            close=close.reindex(market.index)
        offset=1 if name in ("HSI","NDX") else 0
        positions=close.index.searchsorted(signal.index,side="right" if offset else "left")
        for horizon in (20,60):
            rows=[]
            for day,position,group in zip(signal.index,positions,signal,strict=True):
                if position+horizon>=len(close) or (not offset and close.index[position]!=day):
                    continue
                window=close.iloc[position:position+horizon+1]
                if not window.gt(0).all():
                    continue
                rows.append({"date":day,"group":int(group),"return":float(window.iloc[-1]/window.iloc[0]-1),
                             "drawdown":float((window/window.cummax()-1).min())})
            observations=pd.DataFrame(rows)
            stats=observations.groupby("group").agg(days=("return","size"),mean_return=("return","mean"),
                                                    mean_drawdown=("drawdown","mean"))
            # Resample dates jointly so that nearby signals and cross-group assignment remain aligned.
            source=observations[["group","return"]].to_numpy()
            rng=np.random.default_rng(42)
            starts=rng.integers(0,len(source),size=(2000,(len(source)+horizon-1)//horizon))
            indices=((starts[:,:,None]+np.arange(horizon))%len(source)).reshape(len(starts),-1)[:,:len(source)]
            draws=[]
            for sample in source[indices]:
                top=sample[sample[:,0]==5,1]
                bottom=sample[sample[:,0]==1,1]
                if len(top) and len(bottom):
                    draws.append(top.mean()-bottom.mean())
            result["markets"].setdefault(name,{})[horizon]={
                "groups":stats.to_dict("index"),"top_minus_bottom":float(stats.mean_return.loc[5]-stats.mean_return.loc[1]),
                "ci95":np.quantile(draws,[.025,.975]).tolist()}
            tables.append(stats.assign(market=name,horizon=horizon).reset_index())
    output.mkdir(parents=True,exist_ok=True)
    signal.rename("group").to_csv(output/"signal-groups.csv")
    pd.concat(tables).to_csv(output/"quintiles.csv",index=False)
    (output/"summary.json").write_text(json.dumps(result,indent=2,allow_nan=False)+"\n")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("database","index-dir","output"):
        parser.add_argument(f"--{name}",type=Path,required=True)
    run(**vars(parser.parse_args()))
