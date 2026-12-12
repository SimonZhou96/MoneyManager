"""H33 资产配置回放：风险均衡配置及杠杆、趋势、做空四个变体。

规格见 docs/quant-research-allocation-plan.md。只读公开 ETF 日线，不触碰筛选器和生产。

用法（在 stock_screener/ 下）：
    python3 -m scripts.run_h33_allocation --fetch --output data/research/archives/allocation/H33
    python3 -m scripts.run_h33_allocation --output data/research/archives/allocation/H33
"""

import argparse
import hashlib
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

# 产品清单在开跑前冻结。market 决定费率和汇率。
PRODUCTS = {
    "510300.SS": ("A", "沪深300ETF"),
    "510500.SS": ("A", "中证500ETF"),
    "2800.HK": ("HK", "盈富基金"),
    "QQQ": ("US", "纳指100ETF"),
    "SPY": ("US", "标普500ETF"),
    "TQQQ": ("US", "纳指100三倍做多"),
    "PSQ": ("US", "纳指100一倍反向"),
    "7300.HK": ("HK", "恒指一倍反向"),
    "511010.SS": ("A", "国债ETF"),
    "IEF": ("US", "美国中期国债ETF"),
    "518880.SS": ("A", "黄金ETF"),
}
FX_SYMBOLS = ["CNY=X", "HKD=X"]  # 美元兑人民币、美元兑港币
FEE = {"A": 0.0005, "HK": 0.0010, "US": 0.0005}  # 单边，规格 §3.3 的假设
EQUITY = ["510300.SS", "510500.SS", "2800.HK", "QQQ"]
CLASSES = {"equity": EQUITY, "cn_bond": ["511010.SS"], "us_bond": ["IEF"], "gold": ["518880.SS"]}
DEFENSIVE = ["511010.SS", "IEF", "518880.SS"]
TREND = {"QQQ": "PSQ", "2800.HK": "7300.HK"}  # 标的 -> 反向产品
VOL_WINDOW = 250
MA_WINDOW = 200
SCHEMES = ["A", "B", "C", "D", "E", "ALL_EQUITY", "SIXTY_FORTY"]


def fetch(output):
    import yfinance as yf

    prices = output / "prices"
    prices.mkdir(parents=True, exist_ok=True)
    manifest = []
    for symbol in list(PRODUCTS) + FX_SYMBOLS:
        frame = yf.Ticker(symbol).history(period="max", auto_adjust=False)
        time.sleep(2.5)  # 逐只间隔，避免触发 Yahoo 频控
        if frame.empty:
            manifest.append({"symbol": symbol, "rows": 0})
            continue
        frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
        path = prices / f"{symbol}.csv"
        frame.to_csv(path)
        manifest.append({
            "symbol": symbol, "rows": len(frame),
            "start": str(frame.index[0].date()), "end": str(frame.index[-1].date()),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    (output / "prices_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    return manifest


def fx_rates(raw, calendar):
    """人民币汇率。Yahoo 的汇率有坏点：美元兑人民币用 11 日滚动中位数剔除偏离 1.5% 以上的值，
    港币按联系汇率区间 7.75 至 7.85 截断后由美元汇率换算。"""
    usd = raw["CNY=X"]["Close"]
    median = usd.rolling(11, center=True, min_periods=3).median()
    usd = usd.where((usd / median - 1).abs() <= 0.015, median).reindex(calendar).ffill()
    hkd = raw["HKD=X"]["Close"].clip(7.75, 7.85).reindex(calendar).ffill()
    return {"US": usd, "HK": usd / hkd}


def load(output):
    """返回人民币计价的复权开盘、复权收盘，以及本币复权收盘。"""
    raw = {}
    for symbol in list(PRODUCTS) + FX_SYMBOLS:
        frame = pd.read_csv(output / "prices" / f"{symbol}.csv", index_col=0, parse_dates=True)
        frame = frame[~frame.index.duplicated()].sort_index()
        raw[symbol] = frame[frame["Close"] > 0]
    calendar = sorted(set().union(*[raw[s].index for s in PRODUCTS]))
    calendar = pd.DatetimeIndex(calendar)
    opens, closes, local, traded = {}, {}, {}, {}
    rates = fx_rates(raw, calendar)
    for symbol, (market, _) in PRODUCTS.items():
        frame = raw[symbol]
        factor = frame["Adj Close"] / frame["Close"]
        rate = 1.0 if market == "A" else rates[market]
        adj_close = frame["Adj Close"].reindex(calendar)
        adj_open = (frame["Open"].where(frame["Open"] > 0, frame["Close"]) * factor).reindex(calendar)
        traded[symbol] = adj_close.notna()
        local[symbol] = adj_close.ffill()
        closes[symbol] = adj_close.ffill() * rate
        # 休市日没有开盘价，用上一收盘价，隔夜和日内收益都记零
        opens[symbol] = adj_open.fillna(adj_close.ffill()) * rate
    return pd.DataFrame(opens), pd.DataFrame(closes), pd.DataFrame(local), pd.DataFrame(traded)


def base_weights(closes, traded, day):
    """规格 §4.1：类别权重与过去 250 个交易日波动率的倒数成正比，股票类内部等权。"""
    inverse = {}
    history = closes.loc[:day]
    for name, members in CLASSES.items():
        if any(int(traded[symbol].loc[:day].sum()) <= VOL_WINDOW for symbol in members):
            return None
        blended = history[members].pct_change().tail(VOL_WINDOW).mean(axis=1)
        inverse[name] = 1.0 / blended.std()
    total = sum(inverse.values())
    weights = {}
    for name, members in CLASSES.items():
        for symbol in members:
            weights[symbol] = inverse[name] / total / len(members)
    return weights


def below_trend(local, traded, symbol, day):
    series = local[symbol][traded[symbol]].loc[:day]
    if len(series) < MA_WINDOW:
        return False
    return bool(series.iloc[-1] < series.tail(MA_WINDOW).mean())


def targets(scheme, closes, local, traded, day):
    base = base_weights(closes, traded, day)
    if base is None:
        return None
    if scheme == "ALL_EQUITY":
        return {symbol: 0.25 for symbol in EQUITY}
    if scheme == "SIXTY_FORTY":
        weights = {symbol: 0.15 for symbol in EQUITY}
        weights.update({"511010.SS": 0.2, "IEF": 0.2})
        return weights
    weights = dict(base)
    if scheme == "B":
        sleeve = weights.pop("QQQ")
        weights["TQQQ"] = sleeve / 3
        defensive = sum(base[s] for s in DEFENSIVE)
        for symbol in DEFENSIVE:
            weights[symbol] += sleeve * 2 / 3 * base[symbol] / defensive
    if scheme == "E":
        weights["TQQQ"] = weights.pop("QQQ")
    if scheme in ("C", "D"):
        for symbol, inverse in TREND.items():
            if below_trend(local, traded, symbol, day):
                sleeve = weights.pop(symbol)
                if scheme == "D":
                    weights[inverse] = sleeve / 2
    return weights


def simulate(scheme, opens, closes, local, traded, start, end):
    days = closes.loc[start:end].index
    quarter_ends = set(pd.Series(days, index=days).groupby(days.to_period("Q")).max())
    symbols = list(closes.columns)
    market = np.array([FEE[PRODUCTS[s][0]] for s in symbols])
    holdings = np.zeros(len(symbols))  # 各产品市值占净值的比例
    cash, nav, pending = 1.0, 1.0, None
    rows, weight_rows, fees, turnover = [], [], 0.0, 0.0
    previous = None
    for day in days:
        if previous is not None:
            # 尚未上市的产品价格为空，收益记零；此时持仓必为零
            overnight = np.nan_to_num((opens.loc[day] / closes.loc[previous]).to_numpy() - 1)
            values = holdings * nav * (1 + overnight)
            nav = values.sum() + cash * nav
            holdings, cash = values / nav, 1 - values.sum() / nav
        if pending is not None:
            target = np.array([pending.get(s, 0.0) for s in symbols])
            trade = np.abs(target - holdings)
            cost = float((trade * market).sum())
            fees += cost * nav
            turnover += float(trade.sum())
            nav *= 1 - cost
            holdings, cash = target, 1 - target.sum()
            weight_rows.append({"date": day, "scheme": scheme, **{s: round(float(w), 6) for s, w in zip(symbols, target) if w}})
            pending = None
        intraday = np.nan_to_num((closes.loc[day] / opens.loc[day]).to_numpy() - 1)
        values = holdings * nav * (1 + intraday)
        nav = values.sum() + cash * nav
        holdings, cash = values / nav, 1 - values.sum() / nav
        rows.append((day, nav))
        if day in quarter_ends or previous is None:
            pending = targets(scheme, closes, local, traded, day)
        previous = day
    series = pd.Series(dict(rows), name=scheme)
    return series, weight_rows, fees, turnover


def drawdown(series):
    peak = series.cummax()
    depth = series / peak - 1
    trough = depth.idxmin()
    top = series.loc[:trough].idxmax()
    later = series.loc[trough:]
    recovered = later[later >= series.loc[top]]
    return float(depth.min()), top, trough, (recovered.index[0] if len(recovered) else None)


def block_interval(values, block=4, draws=2000, seed=33):
    values = np.asarray(values)
    rng = np.random.default_rng(seed)
    count = len(values)
    starts = rng.integers(0, count - block + 1, size=(draws, int(np.ceil(count / block))))
    means = [values[(row[:, None] + np.arange(block)).ravel()[:count]].mean() for row in starts]
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def summarize(navs, fees, turnover, cpi_growth):
    control = navs["ALL_EQUITY"]
    years = (navs.index[-1] - navs.index[0]).days / 365.25
    year_end = navs.groupby(navs.index.year).last()
    yearly = year_end.pct_change()
    yearly.iloc[0] = year_end.iloc[0] / navs.iloc[0] - 1
    monthly = navs.groupby(navs.index.to_period("M")).last().pct_change().dropna()
    weekly = navs.groupby(navs.index.to_period("W")).last().pct_change().dropna()
    down_years = yearly.index[yearly["ALL_EQUITY"] < 0]
    down_months = monthly.index[monthly["ALL_EQUITY"] < 0]
    summary = {}
    for scheme in navs.columns:
        series = navs[scheme]
        daily = series.pct_change().dropna()
        total = float(series.iloc[-1] / series.iloc[0] - 1)
        annual = (1 + total) ** (1 / years) - 1
        vol = float(daily.std() * np.sqrt(252))
        depth, top, trough, recovered = drawdown(series)
        down = yearly.loc[down_years, scheme]
        item = {
            "cumulative_net_return": total,
            "annualized_net_return": annual,
            "real_return": None if cpi_growth is None else (1 + total) / (1 + cpi_growth) - 1,
            "annualized_volatility": vol,
            "sharpe": annual / vol,
            "max_drawdown": depth,
            "drawdown_from": str(top.date()), "drawdown_to": str(trough.date()),
            "drawdown_recovered": None if recovered is None else str(recovered.date()),
            "worst_year": int(yearly[scheme].idxmin()), "worst_year_return": float(yearly[scheme].min()),
            "annual_two_sided_turnover": turnover.get(scheme, 0.0) / years,
            "cumulative_fees_of_initial_nav": fees.get(scheme, 0.0),
            "excess_vs_all_equity_pp": (total - float(control.iloc[-1] / control.iloc[0] - 1)) * 100,
            "weekly_excess_vs_all_equity_ci_bp": [x * 1e4 for x in block_interval((weekly[scheme] - weekly["ALL_EQUITY"]).to_numpy())],
            "control_down_years": [int(y) for y in down_years],
            "return_in_control_down_years": {int(y): float(v) for y, v in down.items()},
            "mean_return_in_control_down_years": float(down.mean()) if len(down) else None,
            "down_month_capture": float(monthly.loc[down_months, scheme].mean() / monthly.loc[down_months, "ALL_EQUITY"].mean()),
        }
        item["goal_positive"] = total > 0 and (cpi_growth is None or item["real_return"] > 0)
        item["goal_beats_market"] = item["excess_vs_all_equity_pp"] > 0
        item["goal_no_loss_when_market_down"] = bool(len(down) and (down >= 0).all())
        summary[scheme] = item
    return summary, yearly


def run(output, start, end, label, fee_scale=1.0, cpi_growth=None, schemes=SCHEMES):
    opens, closes, local, traded = load(output)
    for market in FEE:
        FEE[market] *= fee_scale
    navs, weights, fees, turnover = {}, [], {}, {}
    for scheme in schemes:
        navs[scheme], rows, fees[scheme], turnover[scheme] = simulate(scheme, opens, closes, local, traded, start, end)
        weights += rows
    for market in FEE:
        FEE[market] /= fee_scale
    navs = pd.DataFrame(navs)
    # 评价从首次建仓日起算，建仓前净值恒为 1
    first = pd.DataFrame(weights)["date"].min()
    navs = navs.loc[first:] / navs.loc[first]
    for symbol in ["510300.SS", "2800.HK", "QQQ", "SPY"]:
        navs[f"REF_{symbol}"] = closes[symbol].loc[navs.index] / closes[symbol].loc[navs.index[0]]
    summary, yearly = summarize(navs, fees, turnover, cpi_growth)
    target = output / label
    target.mkdir(parents=True, exist_ok=True)
    navs.to_csv(target / "nav_daily.csv")
    yearly.to_csv(target / "yearly.csv")
    pd.DataFrame(weights).to_csv(target / "weights.csv", index=False)
    (target / "summary.json").write_text(json.dumps(
        {"start": str(navs.index[0].date()), "end": str(navs.index[-1].date()), "fee_scale": fee_scale,
         "cpi_growth": cpi_growth, "schemes": summary}, ensure_ascii=False, indent=1))
    return summary, yearly, navs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--start", default="2012-01-01")
    parser.add_argument("--end", default="2026-12-11")
    parser.add_argument("--label", default="main")
    parser.add_argument("--fee-scale", type=float, default=1.0)
    parser.add_argument("--cpi-growth", type=float, default=None)
    parser.add_argument("--schemes", default=",".join(SCHEMES))
    args = parser.parse_args()
    output = Path(args.output)
    if args.fetch:
        print(json.dumps(fetch(output), ensure_ascii=False, indent=1))
        return
    summary, yearly, navs = run(output, args.start, args.end, args.label, args.fee_scale, args.cpi_growth, args.schemes.split(","))
    print(navs.index[0].date(), navs.index[-1].date())
    print(pd.DataFrame(summary).T[["cumulative_net_return", "annualized_net_return", "max_drawdown", "sharpe",
                                    "excess_vs_all_equity_pp", "down_month_capture"]].round(4).to_string())
    print(yearly.round(4).to_string())


if __name__ == "__main__":
    main()
