"""H37-BEAR-P 顶背离做空的合约回放。

规格见 docs/quant-research-h37-spec.md 的 H37-BEAR-P 一节。信号用现货 4 小时线，
永续成交并计入实际资金费。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_bear_perp.py --fetch
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import build_entries, late_bear_windows
from scripts.run_h37_regime import load, perf

FAPI = "https://fapi.binance.com/fapi/v1"
OUT = Path("data/research/archives/H37/bear")
SIDE_COST = 0.0008  # 单边 5bp 费加 3bp 滑点
START = 10000.0
EXITS = {"止盈2%止损4%": (42, 0.02, 0.04), "止盈3%止损6%": (42, 0.03, 0.06), "持有168h": (42, None, None)}


def _get(url: str):
    raw = subprocess.run(["curl", "-sS", "--fail", "-m", "30", url], check=True, capture_output=True).stdout
    return json.loads(raw)


def fetch():
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    now = int(time.time() * 1000)
    start = int(pd.Timestamp("2019-09-01").timestamp() * 1000)
    rows, cur = [], start
    while True:
        batch = _get(f"{FAPI}/klines?symbol=BTCUSDT&interval=4h&limit=1500&startTime={cur}")
        if not batch:
            break
        rows.extend(batch)
        cur = batch[-1][0] + 1
        if len(batch) < 1500:
            break
        time.sleep(0.3)
    k = pd.DataFrame([r[:7] for r in rows], columns=["open_time", "open", "high", "low", "close", "volume", "close_time"])
    k[k["close_time"] < now].drop_duplicates("open_time").to_csv(OUT / "raw" / "perp_4h.csv", index=False)
    rows, cur = [], start
    while True:
        batch = _get(f"{FAPI}/fundingRate?symbol=BTCUSDT&limit=1000&startTime={cur}")
        if not batch:
            break
        rows.extend(batch)
        cur = batch[-1]["fundingTime"] + 1
        if len(batch) < 1000:
            break
        time.sleep(0.3)
    pd.DataFrame(rows)[["fundingTime", "fundingRate"]].drop_duplicates("fundingTime").to_csv(OUT / "raw" / "funding.csv", index=False)


def load_perp():
    k = pd.read_csv(OUT / "raw" / "perp_4h.csv")
    k.index = pd.to_datetime(k["open_time"], unit="ms")
    f = pd.read_csv(OUT / "raw" / "funding.csv")
    # 结算时间戳带毫秒偏移，归到整小时
    f.index = pd.to_datetime(f["fundingTime"], unit="ms").dt.round("h")
    return k[["open", "high", "low", "close"]].astype(float).sort_index(), f["fundingRate"].astype(float).sort_index()


def short_trade(perp, fund_cum, p, bars, tp, sl, side_cost):
    """位置 p 开盘做空。返回 (净收益率, 离场位置, 资金费, 逐柱盯市收益率)。"""
    o, h, l, c = (perp[k].to_numpy() for k in ("open", "high", "low", "close"))
    if p + bars >= len(o):
        return None
    entry, t0 = o[p], perp.index[p]
    f0 = fund_cum.asof(t0)
    f0 = 0.0 if np.isnan(f0) else f0

    def funding_until(t, inclusive):
        v = fund_cum.asof(t if inclusive else t - pd.Timedelta(seconds=1))
        return (0.0 if np.isnan(v) else v) - f0

    marks = []
    for q in range(p, p + bars):
        if tp is not None:
            gross = None
            if h[q] / entry - 1 >= sl:
                gross = -sl
            elif 1 - l[q] / entry >= tp:
                gross = tp
            if gross is not None:
                fd = funding_until(perp.index[q], True)
                net = gross + fd - 2 * side_cost
                return net, q, fd, marks + [net]
        nxt = perp.index[q] + pd.Timedelta(hours=4)
        marks.append(1 - c[q] / entry + funding_until(nxt, False) - side_cost)
    fd = funding_until(perp.index[p + bars], False)
    net = 1 - o[p + bars] / entry + fd - 2 * side_cost
    marks[-1] = net
    return net, p + bars - 1, fd, marks


def backtest(perp, fund_cum, sig_pos, in_window, episode, bars, tp, sl, side_cost):
    equity = np.full(len(perp), np.nan)
    eq, busy, trades = START, -1, []
    path = {}
    for p in sig_pos:
        e = p + 1
        if e <= busy:
            continue
        res = short_trade(perp, fund_cum, e, bars, tp, sl, side_cost)
        if res is None:
            continue
        net, q, fd, marks = res
        for i, m in enumerate(marks):
            path[e + i] = eq * (1 + m)
        trades.append({"signal_bar": perp.index[p], "entry_time": perp.index[e], "entry": perp["open"].iloc[e], "exit_bar": perp.index[q],
                       "episode": episode[p], "net": net, "funding": fd, "equity_before": eq})
        eq *= 1 + net
        busy = q
    cur = START
    for i in range(len(perp)):
        if i in path:
            cur = path[i]
        equity[i] = cur
    return pd.DataFrame(trades), pd.Series(equity, index=perp.index)


def summarize(trades, equity, in_window, years, base_win, label):
    r = trades["net"].to_numpy()
    w, ls = r[r > 0], r[r <= 0]
    eq_w = equity[in_window]
    # 各段窗口首尾相接计算回撤和夏普，窗口外空仓不计
    p = perf(pd.Series(eq_w.to_numpy(), index=pd.date_range("2000-01-01", periods=len(eq_w), freq="4h")))
    per_ep = trades.groupby("episode")["net"].agg(lambda x: f"{int((x > 0).sum())}/{len(x)} {np.prod(1 + x) - 1:+.1%}")
    return {"组": label, "n": len(r), "per_year": len(r) / years, "win": (r > 0).mean(), "base_win": base_win,
            "payoff": w.mean() / abs(ls.mean()) if len(w) and len(ls) else np.nan, "mean": r.mean(),
            "funding_mean": trades["funding"].mean(), "net_total": equity.iloc[-1] / START - 1, "maxdd": p["maxdd"],
            "sharpe": p["sharpe"], "worst": r.min(), "episodes": "  ".join(f"{k}:{v}" for k, v in per_ep.items()),
            "min_ep_net": min(np.prod(1 + g["net"]) - 1 for _, g in trades.groupby("episode"))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true")
    args = ap.parse_args()
    if args.fetch:
        fetch()
    out = OUT / "perp"
    out.mkdir(parents=True, exist_ok=True)
    daily, spot = load("1d"), load("4h")
    perp, funding = load_perp()
    fund_cum = funding.cumsum()
    gaps = perp.index.to_series().diff()
    print(f"永续 4h {perp.index[0]} ~ {perp.index[-1]} {len(perp)} 根，缺 {int((gaps[gaps > pd.Timedelta(hours=4)] / pd.Timedelta(hours=4) - 1).sum())} 根；资金费 {len(funding)} 条 {funding.index[0]} ~ {funding.index[-1]}")
    sig = build_entries(spot)["S5"].reindex(perp.index).fillna(False).to_numpy()
    close_time = perp.index + pd.Timedelta(hours=4)
    in_window = np.zeros(len(perp), bool)
    episode = np.array([""] * len(perp), dtype=object)
    for peak, start, end, done in late_bear_windows(daily):
        m = (close_time > start) & (close_time <= end + pd.Timedelta(days=1))
        if m.sum():
            in_window |= m
            episode[m] = f"{peak.year}-{peak.month:02d}" + ("" if done else "至今")
            print(f"顶 {peak.date()} 窗口 {start.date()} ~ {end.date()} {int(m.sum())} 根")
    years = in_window.sum() / 2190
    sig_pos = np.flatnonzero(sig & in_window)
    win_pos = np.flatnonzero(in_window)
    rows = []
    for ename, (bars, tp, sl) in EXITS.items():
        base = [short_trade(perp, fund_cum, p + 1, bars, tp, sl, SIDE_COST) for p in win_pos]
        base = np.array([b[0] for b in base if b])
        for mult, tag in ((1, "正常成本"), (2, "双倍成本")):
            trades, equity = backtest(perp, fund_cum, sig_pos, in_window, episode, bars, tp, sl, SIDE_COST * mult)
            row = summarize(trades, equity, in_window, years, float((base > 0).mean()), f"{ename} {tag}")
            row["base_mean"] = float(base.mean())
            rows.append(row)
            if mult == 1:
                trades.to_csv(out / f"trades_{ename}.csv", index=False)
                equity[in_window].to_csv(out / f"equity_{ename}.csv")
                yearly = trades.groupby(trades["entry_time"].dt.year)["net"].agg(["count", lambda x: (x > 0).mean(), lambda x: np.prod(1 + x) - 1])
                yearly.columns = ["笔数", "胜率", "净收益"]
                print(f"\n{ename} 分年\n", yearly.to_string(float_format=lambda x: f"{x:.3f}"))
    table = pd.DataFrame(rows)
    table["pass"] = False
    for ename in EXITS:
        a, b = table[table["组"] == f"{ename} 正常成本"].iloc[0], table[table["组"] == f"{ename} 双倍成本"].iloc[0]
        table.loc[table["组"].str.startswith(ename), "pass"] = bool(a["win"] >= 0.70 and a["net_total"] > 0 and b["net_total"] > 0 and a["min_ep_net"] >= 0)
    table.to_csv(out / "summary.csv", index=False)
    pd.set_option("display.width", 260, "display.max_columns", 30, "display.max_colwidth", 120)
    print(f"\n窗口合计 {years:.2f} 年，信号 {len(sig_pos)} 个")
    print(table.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    last = pd.read_csv(out / "trades_持有168h.csv").tail(8)
    print("\n最近 8 笔（持有168h）\n", last[["entry_time", "entry", "net", "funding"]].to_string(index=False))


if __name__ == "__main__":
    main()
