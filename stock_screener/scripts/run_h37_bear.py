"""H37-BEAR 熊市中后期的买卖信号。

规格见 docs/quant-research-h37-spec.md 的 H37-BEAR 一节。复用 H37-REG 的 D40 缓存，
只用 4 小时现货的 MA、EMA、MACD、RSI 和主动买入量。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_bear.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_regime import BEAR, BULL, DROP, build_signals, ema, load, macd, reference_cycles

OUT = Path("data/research/archives/H37/bear")
COST = 0.0026  # 双边
MAX_BARS = 42  # 168 小时
BARS_PER_YEAR = 2190
EXITS = {  # 名称 -> (固定根数, 止盈, 止损)
    "持有24h": (6, None, None), "持有72h": (18, None, None), "持有168h": (42, None, None),
    "止盈2%止损4%": (MAX_BARS, 0.02, 0.04), "止盈3%止损6%": (MAX_BARS, 0.03, 0.06),
    "止盈5%止损10%": (MAX_BARS, 0.05, 0.10), "止盈3%无止损": (MAX_BARS, 0.03, None),
}
ENTRY_NAMES = {
    "L1": "RSI下穿30", "L2": "RSI回到30上方", "L3": "RSI下穿25", "L4": "MACD二重底背离",
    "L5": "MACD二重底背离且RSI≤40", "L6": "MACD三重底背离", "L7": "SMA20上穿EMA50且买盘过半", "L8": "RSI底背离",
    "S1": "RSI上穿70", "S2": "RSI回到70下方", "S3": "EMA200下方RSI上穿65", "S4": "触及EMA200收在下方",
    "S5": "MACD二重顶背离", "S6": "SMA20下穿EMA50且卖盘过半", "S7": "RSI顶背离",
}


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    down = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + up / down)


def rsi_divergence(r: pd.Series, low: pd.Series, high: pd.Series, bottom: bool) -> pd.Series:
    """相邻两个已确认 RSI 极值的背离，True 位于右侧第 2 根确认柱。"""
    x = (-r if bottom else r).to_numpy()
    px = (low if bottom else high).to_numpy()
    level = -40 if bottom else 60
    out = np.zeros(len(x), bool)
    prev = None
    for i in range(2, len(x) - 2):
        w = x[i - 2:i + 3]
        if np.isnan(w).any() or x[i] <= level or x[i] < w.max() or (w == x[i]).sum() > 1:
            continue
        win = px[i - 1:i + 2]
        price = win.min() if bottom else win.max()
        if prev is not None and 3 <= i - prev[0] <= 60 and x[i] < prev[1]:
            if (price < prev[2]) if bottom else (price > prev[2]):
                out[i + 2] = True
        prev = (i, x[i], price)
    return pd.Series(out, index=r.index)


def build_entries(h4: pd.DataFrame) -> pd.DataFrame:
    c = h4["close"]
    r = rsi(c)
    base = build_signals(h4)
    e200 = ema(c, 200)
    taker = h4["taker_base"] / h4["volume"]
    e = pd.DataFrame(index=h4.index)
    e["L1"] = (r < 30) & (r.shift() >= 30)
    e["L2"] = (r > 30) & (r.shift() <= 30)
    e["L3"] = (r < 25) & (r.shift() >= 25)
    e["L4"] = base["B5"]
    e["L5"] = base["B5"] & (r <= 40)
    e["L6"] = base["B6"]
    e["L7"] = base["B1"] & (taker > 0.5)
    e["L8"] = rsi_divergence(r, h4["low"], h4["high"], True)
    e["S1"] = (r > 70) & (r.shift() <= 70)
    e["S2"] = (r < 70) & (r.shift() >= 70)
    e["S3"] = (r > 65) & (r.shift() <= 65) & (c < e200)
    e["S4"] = (h4["high"] >= e200) & (c < e200) & (c.shift() < e200.shift())
    e["S5"] = base["S5"]
    e["S6"] = base["S1"] & (taker < 0.5)
    e["S7"] = rsi_divergence(r, h4["low"], h4["high"], False)
    return e.fillna(False)


def late_bear_windows(daily: pd.DataFrame):
    """返回 [(顶部日, 起点日, 终点日, 是否已见底)]。"""
    close = daily["close"]
    _, turns, _ = reference_cycles(close)
    out = []
    for k, (when, state) in enumerate(turns):
        if state != BEAR:
            continue
        end = turns[k + 1][0] if k + 1 < len(turns) else close.index[-1]
        seg = close[(close.index > when) & (close.index <= end)]
        hit = seg[seg <= close[when] * (1 - DROP)]
        if len(hit):
            out.append((when, hit.index[0] + pd.Timedelta(days=1), end, k + 1 < len(turns)))
    return out


def trade(o, h, l, p, side, bars, tp, sl):
    """从位置 p 的开盘入场。返回 (扣费收益, 离场位置)，数据不足返回 None。"""
    if p + bars >= len(o):
        return None
    entry = o[p]
    if tp is not None:
        for q in range(p, p + bars):
            fav = (h[q] / entry - 1) if side == 1 else (1 - l[q] / entry)
            adv = (1 - l[q] / entry) if side == 1 else (h[q] / entry - 1)
            if sl is not None and adv >= sl:
                return -sl - COST, q
            if fav >= tp:
                return tp - COST, q
    return side * (o[p + bars] / entry - 1) - COST, p + bars


def run(h4, entries, in_window, episode):
    o, h, l = (h4[k].to_numpy() for k in ("open", "high", "low"))
    win_pos = np.flatnonzero(in_window)
    years = len(win_pos) / BARS_PER_YEAR
    rows, trades = [], []
    base_cache = {}
    for key in ENTRY_NAMES:
        side = 1 if key.startswith("L") else -1
        sig_pos = np.flatnonzero(entries[key].to_numpy() & in_window)
        for ename, (bars, tp, sl) in EXITS.items():
            if (side, ename) not in base_cache:
                res = [trade(o, h, l, p + 1, side, bars, tp, sl) for p in win_pos]
                base_cache[(side, ename)] = float(np.mean([r[0] > 0 for r in res if r]))
            rets, eps, busy_until = [], [], -1
            for p in sig_pos:
                if p + 1 <= busy_until:
                    continue
                res = trade(o, h, l, p + 1, side, bars, tp, sl)
                if res is None:
                    continue
                rets.append(res[0])
                eps.append(episode[p])
                busy_until = res[1]
                trades.append({"entry": key, "exit": ename, "signal_bar": h4.index[p], "episode": episode[p], "net": res[0],
                               "bars_held": res[1] - p - 1})
            rets, eps = np.array(rets), np.array(eps)
            row = {"side": "多" if side == 1 else "空", "entry": key, "name": ENTRY_NAMES[key], "exit": ename, "n": len(rets),
                   "per_year": len(rets) / years, "base_win": base_cache[(side, ename)]}
            if len(rets):
                w, ls = rets[rets > 0], rets[rets <= 0]
                row.update({"win": float((rets > 0).mean()), "mean": float(rets.mean()),
                            "payoff": float(w.mean() / abs(ls.mean())) if len(w) and len(ls) else np.nan})
                per_ep = {ep: (int((rets[eps == ep] > 0).sum()), int((eps == ep).sum())) for ep in sorted(set(episode[in_window]))}
                row["episodes"] = " ".join(f"{ep}:{a}/{b}" for ep, (a, b) in per_ep.items())
                big = [a / b for a, b in per_ep.values() if b >= 3]
                row["min_ep_win"] = min(big) if big else np.nan
                row["candidate"] = bool(len(rets) >= 20 and row["win"] >= 0.70 and row["win"] >= row["base_win"] + 0.05
                                        and row["mean"] > 0 and (not big or min(big) >= 0.60))
            rows.append(row)
    return pd.DataFrame(rows), pd.DataFrame(trades), years


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    daily, h4 = load("1d"), load("4h")
    windows = late_bear_windows(daily)
    close_time = h4.index + pd.Timedelta(hours=4)
    in_window = np.zeros(len(h4), bool)
    episode = np.array([""] * len(h4), dtype=object)
    for peak, start, end, done in windows:
        m = (close_time > start) & (close_time <= end + pd.Timedelta(days=1))
        in_window |= m
        episode[m] = str(peak.year) + ("" if done else "至今")
        print(f"顶 {peak.date()} 窗口 {start.date()} ~ {end.date()} {'已见底' if done else '未见底'} {int(m.sum())} 根")
    entries = build_entries(h4)
    table, trades, years = run(h4, entries, in_window, episode)
    table.to_csv(OUT / "summary.csv", index=False)
    trades.to_csv(OUT / "trades.csv", index=False)
    pd.set_option("display.width", 250, "display.max_columns", 30, "display.max_rows", 300)
    fmt = lambda x: f"{x:.3f}"
    cols = ["side", "entry", "name", "exit", "n", "per_year", "win", "base_win", "payoff", "mean", "min_ep_win", "episodes", "candidate"]
    print(f"\n窗口合计 {years:.2f} 年")
    print("\n候选\n", table[table["candidate"] == True].sort_values("per_year", ascending=False)[cols].to_string(index=False, float_format=fmt))
    print("\n全部（笔数≥10，按胜率）\n", table[table["n"] >= 10].sort_values(["side", "win", "per_year"], ascending=[True, False, False])[cols].to_string(index=False, float_format=fmt))

    # 事后组合：同方向候选入场合并，按各出场回放
    for side, prefix in ((1, "L"), (-1, "S")):
        cand = table[(table["candidate"] == True) & table["entry"].str.startswith(prefix)]
        for ename in cand["exit"].unique():
            keys = list(cand[cand["exit"] == ename]["entry"])
            if len(keys) < 2:
                continue
            merged = entries[keys].any(axis=1).to_frame("L1" if side == 1 else "S1")
            global ENTRY_NAMES
            saved, ENTRY_NAMES = ENTRY_NAMES, {merged.columns[0]: "+".join(keys)}
            saved_exits = dict(EXITS)
            for k in list(EXITS):
                if k != ename:
                    del EXITS[k]
            t, _, _ = run(h4, merged, in_window, episode)
            EXITS.clear(); EXITS.update(saved_exits)
            ENTRY_NAMES = saved
            print("\n合并\n", t[["side", "name", "exit", "n", "per_year", "win", "base_win", "payoff", "mean", "episodes"]].to_string(index=False, float_format=fmt))


if __name__ == "__main__":
    main()
