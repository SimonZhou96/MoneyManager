"""H37-BOT 熊市中后期做多。

规格见 docs/quant-research-h37-spec.md 的 H37-BOT 一节。复用 D40 缓存和 H37-BEAR 的窗口。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_bottom.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST, late_bear_windows, rsi, rsi_divergence, trade
from scripts.run_h37_regime import build_signals, ema, load, macd, perf

OUT = Path("data/research/archives/H37/bottom")
EXITS = {"持有72h": (18, None, None), "持有168h": (42, None, None), "止盈3%止损6%": (42, 0.03, 0.06),
         "止盈5%止损5%": (42, 0.05, 0.05), "止盈5%止损10%": (42, 0.05, 0.10)}
NAMES = {"A1": "SMA20上穿EMA50且买盘过半", "A2": "MACD底背离后突破确认", "A3": "RSI底背离后突破确认", "A4": "RSI≤25后MACD柱转正",
         "A5": "深度偏离EMA200后收复SMA20", "A6": "三重底背离含近似", "A7": "A2且收在SMA20上方", "A8": "A1/A2/A4合并"}


def atr(h4: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = h4["close"].shift()
    tr = pd.concat([h4["high"] - h4["low"], (h4["high"] - pc).abs(), (h4["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def triple_bottom_approx(hist: pd.Series, low: pd.Series, atr14: pd.Series) -> pd.Series:
    h, lo, a = hist.to_numpy(), low.to_numpy(), atr14.to_numpy()
    out = np.zeros(len(h), bool)
    seg = []  # (位置, 柱值, 匹配低价)
    for i in range(1, len(h) - 1):
        if not h[i] < 0:
            seg = []
            continue
        if h[i] < h[i - 1] and h[i] < h[i + 1]:
            seg.append((i, h[i], lo[i - 1:i + 2].min()))
            if len(seg) >= 3:
                t1, t2, t3 = seg[-3:]
                gaps = 3 <= t2[0] - t1[0] <= 60 and 3 <= t3[0] - t2[0] <= 60
                first = t2[2] < t1[2] and t2[1] > t1[1]
                third = t3[1] > t2[1] and t3[2] <= t2[2] + 0.5 * a[t2[0] + 1]
                if gaps and first and third:
                    out[i + 1] = True
    return pd.Series(out, index=hist.index)


def within(setup: pd.Series, bars: int) -> pd.Series:
    """setup 在当根或此前 bars 根内出现过。"""
    return setup.astype(float).rolling(bars + 1, min_periods=1).max() > 0


def first_after(setup: pd.Series, confirm: pd.Series, bars: int) -> pd.Series:
    """每次 setup 后 bars 根内（含当根）首次 confirm。"""
    s, c = setup.to_numpy(), confirm.to_numpy()
    out = np.zeros(len(s), bool)
    for i in np.flatnonzero(s):
        hit = np.flatnonzero(c[i:i + bars + 1])
        if len(hit):
            out[i + hit[0]] = True
    return pd.Series(out, index=setup.index)


def build_entries(h4: pd.DataFrame) -> pd.DataFrame:
    c = h4["close"]
    base = build_signals(h4)
    r = rsi(c)
    _, hist = macd(c)
    sma20, e200 = c.rolling(20).mean(), ema(c, 200)
    taker = h4["taker_base"] / h4["volume"]
    confirm = (c > h4["high"].shift().rolling(3).max()) & (hist > hist.shift()) & (taker > 0.5)
    e = pd.DataFrame(index=h4.index)
    e["A1"] = base["B1"] & (taker > 0.5)
    e["A2"] = first_after(base["B5"], confirm, 6)
    e["A3"] = first_after(rsi_divergence(r, h4["low"], h4["high"], True), confirm, 6)
    e["A4"] = within(r <= 25, 12) & (hist > 0) & (hist.shift() < 0)
    e["A5"] = within(c < e200 * 0.92, 18) & (c > sma20) & (c.shift() <= sma20.shift()) & (taker > 0.5)
    e["A6"] = triple_bottom_approx(hist, h4["low"], atr(h4))
    e["A7"] = first_after(base["B5"], confirm & (c > sma20), 6)
    e["A8"] = e["A1"] | e["A2"] | e["A4"]
    return e.fillna(False)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    daily, h4 = load("1d"), load("4h")
    o, h, l, c = (h4[k].to_numpy() for k in ("open", "high", "low", "close"))
    close_time = h4.index + pd.Timedelta(hours=4)
    in_window = np.zeros(len(h4), bool)
    episode = np.array([""] * len(h4), dtype=object)
    for peak, start, end, done in late_bear_windows(daily):
        m = (close_time > start) & (close_time <= end + pd.Timedelta(days=1))
        in_window |= m
        episode[m] = f"{peak.year}-{peak.month:02d}" + ("" if done else "至今")
    ep_names = sorted(set(episode[in_window]))
    current = [x for x in ep_names if x.endswith("至今")][0]
    win_pos = np.flatnonzero(in_window)
    years = len(win_pos) / 2190
    entries = build_entries(h4)
    rows, all_trades, curves = [], [], {}
    for ename, (bars, tp, sl) in EXITS.items():
        base = np.array([r[0] for r in (trade(o, h, l, p + 1, 1, bars, tp, sl) for p in win_pos) if r])
        for key in NAMES:
            eq, busy, recs = 1.0, -1, []
            path = np.full(len(h4), np.nan)
            for p in np.flatnonzero(entries[key].to_numpy() & in_window):
                if p + 1 <= busy:
                    continue
                res = trade(o, h, l, p + 1, 1, bars, tp, sl)
                if res is None:
                    continue
                net, q = res
                entry = o[p + 1]
                for i in range(p + 1, q):
                    path[i] = eq * (c[i] / entry - COST / 2)
                eq *= 1 + net
                path[q] = eq
                busy = q
                recs.append({"entry": key, "exit": ename, "signal_bar": h4.index[p], "entry_price": entry, "episode": episode[p], "net": net})
            if not recs:
                continue
            t = pd.DataFrame(recs)
            all_trades.append(t)
            r = t["net"].to_numpy()
            w, ls = r[r > 0], r[r <= 0]
            curve = pd.Series(path).ffill().fillna(1.0).to_numpy()[in_window]
            curves[(key, ename)] = curve
            per_ep = {ep: t[t["episode"] == ep]["net"] for ep in ep_names}
            big = [(x > 0).mean() for x in per_ep.values() if len(x) >= 3]
            cur_net = float(np.prod(1 + per_ep[current]) - 1)
            row = {"entry": key, "name": NAMES[key], "exit": ename, "n": len(r), "per_year": len(r) / years,
                   "win": float((r > 0).mean()), "base_win": float((base > 0).mean()),
                   "payoff": float(w.mean() / abs(ls.mean())) if len(w) and len(ls) else np.nan, "mean": float(r.mean()),
                   "worst": float(r.min()), "net_total": float(np.prod(1 + r) - 1),
                   "maxdd": float((curve / np.maximum.accumulate(curve) - 1).min()),
                   "episodes": "  ".join(f"{ep}:{int((x > 0).sum())}/{len(x)} {np.prod(1 + x) - 1:+.1%}" for ep, x in per_ep.items()),
                   "min_ep_win": min(big) if big else np.nan, "cur_net": cur_net}
            row["candidate"] = bool(row["n"] >= 20 and row["win"] >= 0.65 and row["win"] >= row["base_win"] + 0.10 and row["mean"] > 0
                                    and (not big or min(big) >= 0.5) and cur_net >= 0)
            rows.append(row)
    table = pd.DataFrame(rows)
    table.to_csv(OUT / "summary.csv", index=False)
    pd.concat(all_trades).to_csv(OUT / "trades.csv", index=False)
    pd.set_option("display.width", 280, "display.max_columns", 30, "display.max_colwidth", 140, "display.max_rows", 100)
    cols = ["entry", "name", "exit", "n", "per_year", "win", "base_win", "payoff", "mean", "worst", "net_total", "maxdd", "min_ep_win", "candidate", "episodes"]
    print(f"窗口 {years:.2f} 年；各入场窗口内信号数:", {k: int((entries[k].to_numpy() & in_window).sum()) for k in NAMES})
    print(table.sort_values(["win", "per_year"], ascending=False)[cols].to_string(index=False, float_format=lambda x: f"{x:.3f}"))
    tr = pd.concat(all_trades)
    for _, row in table[table["candidate"]].sort_values("per_year", ascending=False).iterrows():
        t = tr[(tr["entry"] == row["entry"]) & (tr["exit"] == row["exit"])]
        print(f"\n候选 {row['entry']} {row['exit']} 最近 8 笔\n", t.tail(8)[["signal_bar", "entry_price", "net"]].to_string(index=False))


if __name__ == "__main__":
    main()
