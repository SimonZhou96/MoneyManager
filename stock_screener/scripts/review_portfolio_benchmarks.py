"""Review stored portfolio NAV against matching price indexes and local CPI."""

import argparse
import json
from pathlib import Path
import re

import duckdb
import numpy as np
import pandas as pd

from scripts.run_h20_etf_overnight import action_tables, price_frame
from scripts.run_pivot_models import block_interval

A_INDEXES = ("CSI300", "CSI500")


def load_cpi(directory):
    def fred(name):
        frame = pd.read_csv(directory / name, index_col=0, parse_dates=True)
        return frame.iloc[:, 0].dropna().set_axis(frame.iloc[:, 0].dropna().index.to_period("M"))

    def un(name):
        raw = (directory / name).read_text().split("food and non-alcoholic beverages", 1)[0]
        rows = re.findall(r">\s*(\d{4}[A-Z]{3})\s*</td>\s*<td[^>]+>\s*([\d.]+)", raw)
        return pd.Series({pd.Period(pd.to_datetime(key, format="%Y%b"), freq="M"): float(value)
                          for key, value in rows}).sort_index()

    def extend(first, second, anchor):
        month = pd.Period(anchor, freq="M")
        factor = first.loc[month] / second.loc[month]
        return pd.concat([first.loc[:month], second.loc[second.index > month] * factor]).sort_index()

    hk_rows = json.loads((directory / "hk-hkma.json").read_text())["result"]["records"]
    hk_latest = pd.Series({pd.Period(row["end_of_month"], freq="M"): row["composite_cpi"]
                           for row in hk_rows if row["composite_cpi"] is not None and not row["end_of_month"].endswith("-00")}).sort_index()
    return {"A": extend(fred("cn-fred.csv"), un("cn-un.html"), "2023-11"),
            "HK": extend(un("hk-un.html"), hk_latest, "2026-06"), "US": fred("us-fred.csv")}


def read_nav(path, header=0):
    frame = pd.read_csv(path, index_col=0, header=header)
    dates = pd.to_datetime(frame.index, errors="coerce")
    frame = frame.loc[dates.notna()].set_axis(dates[dates.notna()], axis=0)
    frame = frame.apply(pd.to_numeric, errors="coerce").sort_index()
    if frame.index.has_duplicates:
        raise ValueError(f"Duplicate NAV dates: {path}")
    return frame


def yahoo_open(path, name, adjusted=False):
    raw = json.loads(path.read_text())["chart"]["result"][0]
    timestamps = pd.to_datetime(raw["timestamp"], unit="s", utc=True)
    sessions = timestamps.tz_convert(raw["meta"]["exchangeTimezoneName"]).tz_localize(None).normalize()
    quotes = pd.DataFrame(raw["indicators"]["quote"][0], index=sessions)
    opening = quotes["open"]
    if adjusted:
        adjusted_close = pd.Series(raw["indicators"]["adjclose"][0]["adjclose"], index=sessions)
        opening = opening * adjusted_close / quotes["close"]
    opening = opening.where(np.isfinite(opening) & opening.gt(0)).dropna()
    if opening.index.has_duplicates:
        raise ValueError(f"Duplicate price dates: {path}")
    return opening.rename(name)


def compare(strategy, indices, cpi, market, name, period, benchmarks, alignment):
    strategy = strategy.dropna()
    aligned = strategy.rename("strategy").to_frame().join(indices[list(benchmarks)]).dropna()
    if len(aligned) < 2:
        raise ValueError(f"Too few benchmark dates for {name}")
    start, end = aligned.index[[0, -1]]
    requested_start, requested_end = start.to_period("M")-1, end.to_period("M")-1
    start_month = cpi.index[cpi.index <= requested_start][-1]
    end_month = cpi.index[cpi.index <= requested_end][-1]
    inflation = float(cpi.loc[end_month] / cpi.loc[start_month] - 1)
    nominal = float(aligned.strategy.iloc[-1] / aligned.strategy.iloc[0] - 1)
    weekly = aligned.groupby(aligned.index.to_period("W-FRI")).last().pct_change().dropna()
    results = []
    for index in benchmarks:
        mean = float(aligned[index].iloc[-1] / aligned[index].iloc[0] - 1)
        weekly_excess = weekly.strategy - weekly[index]
        interval = block_interval(weekly_excess, 4)
        results.append({
            "idea": name, "market": market, "period": period, "alignment": alignment,
            "from": start.date().isoformat(), "to": end.date().isoformat(),
            "paired_dates": len(aligned), "nav_dates": len(strategy), "benchmark": index,
            "return": nominal, "benchmark_return": mean, "excess": nominal-mean,
            "inflation": inflation, "real_return": (1+nominal)/(1+inflation)-1,
            "cpi_from": str(start_month), "cpi_to": str(end_month),
            "meets_three": nominal>0 and nominal>mean and nominal>inflation,
            "weekly_ci95_low": interval[0] if interval else None,
            "weekly_ci95_high": interval[1] if interval else None,
        })
    return results


def run(root, database, output, broad_benchmarks=None):
    cpi = load_cpi(output / "cpi")
    d9 = root / "2026-12-10-three-market/index"
    with duckdb.connect(str(database), read_only=True) as db:
        rows = db.sql("SELECT trade_date AS date,baostock_code AS code,open,close FROM index_daily").df()
        calendar = pd.DatetimeIndex(db.sql("SELECT calendar_date FROM trade_calendar WHERE is_trading_day=1 ORDER BY 1").df().calendar_date)
    index_names = {"sh.000300":"CSI300", "sh.000905":"CSI500", "sh.000852":"CSI1000", "sh.000016":"SSE50"}
    indices = rows.pivot(index="date", columns="code", values="open").rename(columns=index_names)
    for name in ("HSI", "NDX", "SSE"):
        bars = pd.DataFrame(json.loads((d9 / f"{name}.json").read_text())["bars"])
        indices = indices.join(bars.assign(date=pd.to_datetime(bars.date)).set_index("date").open.rename(name), how="outer")
    results = []
    dividend_rows = []
    dividend_levels = {}
    distributions = root / "round6/H20/distributions"
    with duckdb.connect(str(database), read_only=True) as db:
        for name, ticker in (("CSI300ETF含息", "510300"), ("CSI500ETF含息", "510500"),
                             ("CSI1000ETF含息", "512100")):
            quotes = db.execute("SELECT trade_date AS date, open, close, volume FROM etf_daily WHERE symbol=? ORDER BY trade_date", [ticker]).df()
            actions = action_tables((distributions / f"{ticker}.html").read_text())
            frame = price_frame(quotes, actions, calendar)
            gross = (frame.open + frame.cash) / frame.open.shift()
            gross.iloc[0] = 1.
            dividend_levels[name] = gross.cumprod()
    dividend_levels = pd.DataFrame(dividend_levels)
    dividend_references = {
        A_INDEXES: ("CSI300ETF含息", "CSI500ETF含息"),
        ("CSI1000",): ("CSI1000ETF含息",),
    }
    broad_results = []
    broad_levels = {}
    if broad_benchmarks is not None:
        broad_levels = {
            "HK": indices[["HSI"]].join(
                yahoo_open(broad_benchmarks / "2800.HK.json", "TraHK", adjusted=True), how="outer"),
            "US": pd.concat([
                indices["NDX"],
                yahoo_open(broad_benchmarks / "^GSPC.json", "SP500"),
                yahoo_open(broad_benchmarks / "SPY.json", "SPY", adjusted=True),
                yahoo_open(broad_benchmarks / "QQQ.json", "QQQ", adjusted=True),
            ], axis=1),
        }

    def add(series, name, period, market="A", references=A_INDEXES, levels=indices, basis="open"):
        results.extend(compare(series, levels, cpi[market], market, name, period, references, basis))
        if market == "A" and basis == "open" and references in dividend_references:
            names = dividend_references[references]
            matched = dividend_levels[list(names)].join(levels[list(references)]).dropna()
            original_pair = series.dropna().index.intersection(levels[list(references)].dropna().index)
            if original_pair[[0, -1]].isin(matched.index).all():
                dividend_rows.extend(compare(series, matched, cpi[market], market, name, period, names, basis))
        if market in broad_levels:
            expanded = broad_levels[market]
            if basis == "index_proxy_open":
                # Preserve the H8 proxy for the index already matched to its original replay.
                expanded = expanded.drop(columns=list(references)).join(levels[list(references)], how="outer")
            broad_results.extend(compare(series, expanded, cpi[market], market, name, period,
                                         tuple(expanded.columns), basis))

    def archive(path, column, name, market="A", header=0, references=A_INDEXES, split=False):
        series = read_nav(root / path, header)[column].dropna()
        add(series, name, "archive", market, references)
        if split:
            date = pd.Timestamp("2019-01-01")
            position = series.index.searchsorted(date)
            if 0 < position < len(series) - 1:
                add(series.iloc[position-1:], name, "2019+", market, references)

    paths = [
        ("round5/H10/returns/equity-value.csv","strategy","H10"),
        ("round5/H11/weekly-equity.csv","strategy","H11"),
        ("round5/H11-A/weekly-equity.csv","strategy","H11-A"),
        ("round5/H11-B/weekly-equity.csv","strategy","H11-B"),
        ("round5/H14/equity-reporting.csv","strategy","H14"),
        ("round6/H19-H22/h19-cold-equity.csv","strategy","H19-cold"),
        ("round6/H19-H22/h22-intersection-equity.csv","strategy","H22"),
        ("round6/H21/weekly-equity.csv","h21","H21"),
        ("round6/H24/weekly-equity.csv","rsi","H24-RSI"),
        ("round6/H24/weekly-equity.csv","rsi_h11","H24-RSI+H11"),
        ("round7/H25/weekly-equity.csv","h25","H25"),
        ("round7/H25/weekly-equity.csv","h25_h11","H25+H11"),
    ]
    for path, column, name in paths:
        archive(path,column,name,split=name!="H14")
    for path in sorted((root / "round5/H12/returns").glob("equity-*.csv")):
        archive(path.relative_to(root),"strategy","H12-"+path.stem.removeprefix("equity-"))
    for path in sorted((root / "round5/H13/archive-returns").glob("equity-*.csv")):
        archive(path.relative_to(root),"strategy","H13-exploratory-"+path.stem.removeprefix("equity-"))
    for idea in ("h1","h3","h7"):
        for period in ("validation","historical_test"):
            archive(f"2026-12-11-slow-and-cost/{idea}-{period}-nav.csv",("strategy","nav"),idea.upper()+"-"+period,header=[0,1])
    for name, path, ref in (
        ("T14-validation","a-exclusion/validation-equity.csv",A_INDEXES),
        ("T14-viewed","a-exclusion/viewed_test-equity.csv",A_INDEXES),
        ("T15-realigned","a-exclusion-holdout-june-aligned/holdout-equity.csv",A_INDEXES),
        ("T16-realigned","csi1000/replay-june-corrected/holdout-equity.csv",("CSI1000",)),
    ):
        archive("2026-12-10-next-steps/"+path,"strategy_nav",name,references=ref)
    for market, refs in (("A",A_INDEXES),("HK",("HSI",)),("US",("NDX",))):
        for path, prefix, columns in (
            (f"2026-12-10-three-market/expanded/{market}/xsection/portfolio_equity.csv","T04-05",("top30_nav","buffer_30_36_nav")),
            (f"pivot-2025-08-22/{market}/portfolio_diagnostics/equity.csv","T06-08",None),
            (f"pivot-2025-08-22/{market}/event_increment/equity.csv","T12",("overlay_nav",)),
            (f"pivot-2025-08-22/{market}/model_diagnostics/portfolio_equity.csv","T09",("ic_weighted","ridge","hgb","ridge_extended")),
        ):
            if not (root/path).exists():
                continue
            frame = read_nav(root/path)
            if columns is None:
                columns = [c for c in frame if c.endswith("_nav") and "broad" not in c]
            for c in columns:
                if c in frame and frame[c].notna().any():
                    add(frame[c],f"{prefix}-{c}","archive",market,refs)
    neutral = read_nav(root/"pivot-2025-08-22/A/neutralization/portfolio_equity.csv")
    add(neutral["neutral"],"T09-neutral","archive")
    for m, name in (("A","SSE"),("HK","HSI"),("US","NDX")):
        for period in ("validation","historical"):
            date = root / f"2026-12-11-roadmap/H8/{name}-{period}.csv"
            frame = pd.read_csv(date, parse_dates=["date","exit_date"])
            funds = frame.set_index("exit_date")[["strategy_nav","benchmark_nav"]]
            origin = pd.DataFrame([[1.,1.]],index=[frame.date.iloc[0]],columns=funds.columns)
            funds = pd.concat([origin,funds]).sort_index()
            add(funds.strategy_nav,"H8",period,m,(name,),funds.rename(columns={"benchmark_nav":name}),"index_proxy_open")
    etfs = pd.read_csv(root/"round6/H20/validation-equity.csv",dtype={"code":str},parse_dates=["date"])
    closes = rows.pivot(index="date",columns="code",values="close").rename(columns=index_names)
    etf_indices = {"510050":"SSE50","510300":"CSI300","510500":"CSI500","512100":"CSI1000"}
    for code, data in etfs.groupby("code"):
        fund = data.set_index("date")[["alternating_1bp","buy_hold"]]
        initial = calendar[calendar.get_loc(fund.index[0])-1]
        fund = pd.concat([pd.DataFrame([[1.,1.]],index=[initial],columns=fund.columns),fund])
        levels = fund.join(closes,how="left")
        names = ("buy_hold", etf_indices[code]) if code in etf_indices else ("buy_hold",)
        add(fund.alternating_1bp,"H20-"+code,"2019+","A",names,levels,"close")
    pd.DataFrame(dividend_rows).to_csv(output/"dividend-etf-sensitivity.csv",index=False)
    if broad_benchmarks is not None:
        pd.DataFrame(broad_results).to_csv(output/"broad-market-sensitivity.csv",index=False)
    result = pd.DataFrame(results)
    result.to_csv(output/"comparison.csv",index=False)
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("root","database","output"):
        parser.add_argument(f"--{name}",type=Path,required=True)
    parser.add_argument("--broad-benchmarks", type=Path, help="Directory containing the four archived Yahoo daily charts")
    args=parser.parse_args()
    print(len(run(**vars(args))),"portfolio-benchmark-period records")
