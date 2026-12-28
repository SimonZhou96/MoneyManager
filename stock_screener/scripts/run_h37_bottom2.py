"""H37-BOT2 熊市中后期做多的出场网格与合并账户。

规格见 docs/quant-research-h37-spec.md 的 H37-BOT2 一节。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_bottom2.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST, late_bear_windows
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_regime import build_signals, load

OUT = Path("data/research/archives/H37/bottom/grid")
LEVELS = (0.03, 0.05, 0.08, 0.10)
EXITS = {f"止盈{int(tp * 100)}%止损{int(sl * 100)}%": (tp, sl, 42, False) for tp in LEVELS for sl in LEVELS}
EXITS.update({f"趋势出场止损{int(sl * 100)}%": (None, sl, None, True) for sl in (0.05, 0.08, 0.10)})


def long_trade(o, h, l, p, tp, sl, max_bars, trend_exit):
    """位置 p 开盘买入。trend_exit 为各柱收盘时的离场标记。返回 (扣费收益, 离场位置)。"""
    entry, n = o[p], len(o)
    q = p
    while q < n:
        if 1 - l[q] / entry >= sl:
            return -sl - COST, q
        if tp is not None and h[q] / entry - 1 >= tp:
            return tp - COST, q
        nxt = q + 1
        if nxt >= n:
            return None
        if (max_bars is not None and nxt - p >= max_bars) or (trend_exit is not None and trend_exit[q]):
            return o[nxt] / entry - 1 - COST, q
        q = nxt
    return None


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
    years = in_window.sum() / 2190
    e = build_entries(h4)
    entries = {"A1": e["A1"].to_numpy(), "A6": e["A6"].to_numpy(), "A1或A6": (e["A1"] | e["A6"]).to_numpy()}
    cross_down = build_signals(h4)["S1"].to_numpy()
    rows, all_trades = [], []
    for ename, (tp, sl, max_bars, trend) in EXITS.items():
        for key, flags in entries.items():
            eq, busy, recs = 1.0, -1, []
            path = np.full(len(h4), np.nan)
            for p in np.flatnonzero(flags & in_window):
                if p + 1 <= busy or p + 1 >= len(o):
                    continue
                res = long_trade(o, h, l, p + 1, tp, sl, max_bars, cross_down if trend else None)
                if res is None:
                    continue
                net, q = res
                entry = o[p + 1]
                path[p + 1:q] = eq * (c[p + 1:q] / entry - COST / 2)
                eq *= 1 + net
                path[q] = eq
                busy = q
                recs.append({"entry": key, "exit": ename, "signal_bar": h4.index[p], "entry_price": entry, "episode": episode[p],
                             "net": net, "bars": q - p})
            t = pd.DataFrame(recs)
            all_trades.append(t)
            r = t["net"].to_numpy()
            w, ls = r[r > 0], r[r <= 0]
            curve = pd.Series(path).ffill().fillna(1.0).to_numpy()[in_window]
            per_ep = {ep: t[t["episode"] == ep]["net"] for ep in ep_names}
            row = {"entry": key, "exit": ename, "n": len(r), "per_year": len(r) / years, "win": float((r > 0).mean()),
                   "payoff": float(w.mean() / abs(ls.mean())) if len(w) and len(ls) else np.nan, "mean": float(r.mean()),
                   "net_total": float(np.prod(1 + r) - 1), "maxdd": float((curve / np.maximum.accumulate(curve) - 1).min()),
                   "worst": float(r.min()), "avg_days": float(t["bars"].mean() / 6),
                   "cur_net": float(np.prod(1 + per_ep[current]) - 1),
                   "episodes": "  ".join(f"{ep}:{int((x > 0).sum())}/{len(x)} {np.prod(1 + x) - 1:+.1%}" for ep, x in per_ep.items() if len(x))}
            row["candidate"] = bool(row["per_year"] >= 5 and row["win"] >= 0.65 and row["payoff"] >= 1 and row["mean"] > 0 and row["cur_net"] >= 0)
            rows.append(row)
    table = pd.DataFrame(rows)
    table.to_csv(OUT / "summary.csv", index=False)
    pd.concat(all_trades).to_csv(OUT / "trades.csv", index=False)
    pd.set_option("display.width", 280, "display.max_columns", 30, "display.max_colwidth", 150, "display.max_rows", 100)
    cols = ["entry", "exit", "n", "per_year", "win", "payoff", "mean", "net_total", "maxdd", "worst", "avg_days", "cur_net", "candidate", "episodes"]
    fmt = lambda x: f"{x:.3f}"
    print(f"窗口 {years:.2f} 年")
    ok = table[(table["per_year"] >= 5) & (table["mean"] > 0)]
    print("\n候选\n", table[table["candidate"]].sort_values(["win", "payoff"], ascending=False)[cols].to_string(index=False, float_format=fmt))
    print("\n年均≥5笔且均值为正，按胜率、盈亏比\n", ok.sort_values(["win", "payoff"], ascending=False)[cols].to_string(index=False, float_format=fmt))
    print("\nA6 全部（年均不足5笔）\n", table[table["entry"] == "A6"].sort_values(["win", "payoff"], ascending=False)[cols[:-1]].head(8).to_string(index=False, float_format=fmt))
    print("\n年均≥5笔但均值为负的组数:", int(((table["per_year"] >= 5) & (table["mean"] <= 0)).sum()), "/", int((table["per_year"] >= 5).sum()))


if __name__ == "__main__":
    main()
