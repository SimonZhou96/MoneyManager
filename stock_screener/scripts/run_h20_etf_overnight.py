"""Replay ETF daytime exposure with dividend and split adjustments."""

import argparse
import json
from pathlib import Path
import re

import duckdb
import numpy as np
import pandas as pd
from scipy.optimize import brentq

from scripts.run_pivot_models import block_interval

CODES = ("510050","510300","510500","512100","159901")


def action_tables(document):
    result = {}
    for key, css in (("cash","cfxq"),("split","fhxq")):
        match = re.search(r"<table class='w782 comm "+css+r"'.*?<tbody>(.*?)</tbody>",document,re.S)
        if match is None:
            raise ValueError("Unrecognized fund action table")
        rows=[]
        for row in re.findall(r"<tr>(.*?)</tr>",match[1],re.S):
            cells=re.findall(r"<td>(.*?)</td>",row)
            if not cells and "暂无" in row:
                continue
            if key=="cash":
                value=re.fullmatch(r"每(\d+)份派现金([\d.]+)元",cells[3])
                rows.append((cells[2],float(value[2])/int(value[1])))
            else:
                old,new=map(float,cells[3].split(":"))
                rows.append((cells[1],new/old))
        result[key]=pd.Series(dict(rows),dtype=float).rename_axis("date")
        result[key].index=pd.to_datetime(result[key].index)
    return result


def price_frame(quotes, actions, sessions):
    prices=quotes.set_index("date").reindex(sessions)
    split=pd.Series(1.0,index=prices.index)
    traded=quotes.set_index("date").sort_index()
    observed_ratio=traded.open/traded.close.shift()
    for announcement, ratio in actions["split"].items():
        if not traded.index[0] <= announcement <= traded.index[-1]:
            continue
        candidates=observed_ratio.loc[announcement:announcement+pd.Timedelta(days=7)].head(2)
        error=(np.log(candidates*ratio)).abs()
        effective=error.idxmin()
        if error.loc[effective]>.08:
            raise ValueError(f"Split on {announcement.date()} does not reconcile archive quotes")
        split.loc[effective]=ratio
    units=split.cumprod()
    prices["cash"]=actions["cash"].reindex(prices.index).fillna(0)*units
    prices[["open","close"]]=prices[["open","close"]].mul(units,axis=0)
    prices.loc[~prices.volume.gt(0),["open","close"]]=np.nan
    prices["prev"]=prices.close.shift()
    prices=prices.dropna(subset=["open","close","prev"])
    prices["overnight"]=(prices.open+prices.cash)/prices.prev-1
    prices["intraday"]=prices.close/prices.open-1
    prices["hold"]=(prices.close+prices.cash)/prices.prev-1
    return prices


def alternating(frame,fee):
    # Buy with the released cash. Sell only the sleeve held from a prior session.
    carry=0.5/frame.prev.iloc[0]
    cash=0.5
    nav=1.
    previous_close=frame.prev.iloc[0]
    daily=[]
    for row in frame.itertuples():
        if row.prev!=previous_close:
            carry,cash=.5*nav/row.prev,.5*nav
        new=cash/(row.open*(1+fee))
        cash=carry*(row.close*(1-fee)+row.cash)
        carry=new
        wealth=cash+carry*row.close
        daily.append(wealth/nav-1)
        nav=wealth
        previous_close=row.close
    return pd.Series(daily,index=frame.index)


def evaluate(frame):
    bench=frame.hold
    daytime=frame.intraday
    relative=daytime-bench
    ideal={
        "gross_total":float((1+daytime).prod()-1),
        "break_even_bp":float(10000*np.tanh(np.log((1+daytime)/(1+bench)).mean()/2)),
        "ci95_bp":[10000*x for x in block_interval(relative,20)] if len(frame)>=40 else None,
    }
    scenarios={}
    for bp in (0,1,2,5):
        daily=alternating(frame,bp/10000)
        ci=block_interval(daily-bench,20)
        scenarios[bp]={"total":float((1+daily).prod()-1),
                       "mean_excess_bp":float((daily-bench).mean()*10000),
                       "ci95_bp":[10000*x for x in ci] if ci else None}
    def log_difference(bp):
        return float(np.log1p(alternating(frame,bp/10000)).sum()-np.log1p(bench).sum())
    breakeven=brentq(log_difference,-100,100) if log_difference(-100)*log_difference(100)<0 else None
    return {"days":len(frame),"overnight_bp":float(frame.overnight.mean()*10000),
            "intraday_bp":float(daytime.mean()*10000),"buy_hold_total":float((1+bench).prod()-1),
            "daytime":ideal,"alternating_break_even_bp":breakeven,"alternating":scenarios}


def run(database,distributions,output):
    result={}
    annual=[]
    curves=[]
    with duckdb.connect(str(database),read_only=True) as db:
        sessions=pd.DatetimeIndex(db.sql("SELECT calendar_date FROM trade_calendar WHERE is_trading_day=1 ORDER BY 1").df().calendar_date)
        for code in CODES:
            quotes=db.execute("SELECT trade_date AS date,open,close,volume FROM etf_daily WHERE symbol=?",[code]).df()
            actions=action_tables((distributions/f"{code}.html").read_text())
            frame=price_frame(quotes,actions,sessions)
            result[code]={"cash_events":int(actions["cash"].index.isin(frame.index).sum()),
                          "split_events":int(actions["split"].index.isin(frame.index).sum()),
                          "early":evaluate(frame.loc[:"2018"]),"validation":evaluate(frame.loc["2019":]),
                          "auction_2026":evaluate(frame.loc["2026-07-07":])}
            validation=frame.loc["2019":]
            returns=pd.DataFrame({"buy_hold":validation.hold,"daytime_gross":validation.intraday})
            for bp in (0,1,2,5):
                returns[f"alternating_{bp}bp"]=alternating(validation,bp/10000)
            curves.append(returns.add(1).cumprod().assign(code=code).reset_index(names="date"))
            for year,group in frame.groupby(frame.index.year):
                summary=evaluate(group)
                annual.append({"code":code,"year":year,"days":len(group),
                               "overnight_bp":summary["overnight_bp"],"intraday_bp":summary["intraday_bp"],
                               "hold_return":summary["buy_hold_total"],"daytime_gross_return":summary["daytime"]["gross_total"],
                               "alternating_break_even_bp":summary["alternating_break_even_bp"],
                               "alternating_1bp_return":summary["alternating"][1]["total"]})
    output.mkdir(parents=True,exist_ok=True)
    pd.concat(curves,ignore_index=True).to_csv(output/"validation-equity.csv",index=False)
    pd.DataFrame(annual).to_csv(output/"annual.csv",index=False)
    (output/"summary.json").write_text(json.dumps(result,indent=2,allow_nan=False)+"\n")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("database","distributions","output"):
        parser.add_argument(f"--{name}",type=Path,required=True)
    run(**vars(parser.parse_args()))
