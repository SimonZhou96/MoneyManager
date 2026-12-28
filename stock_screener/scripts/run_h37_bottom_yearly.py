"""H37-BOT3 当前候选做多规则的分年与近一年回放。

规格见 docs/quant-research-h37-spec.md 的 H37-BOT3 一节。规则固定为 A1 或 A6 入场，
止盈 5%、止损 8%、最长 168 小时，全年交易，不限熊市窗口。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_bottom_yearly.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_bottom2 import long_trade
from scripts.run_h37_regime import load

OUT = Path("data/research/archives/H37/bottom/yearly")
TP, SL, MAX_BARS, START = 0.05, 0.08, 42, 10000.0


def replay(h4: pd.DataFrame, flags: np.ndarray, kinds: np.ndarray, start, end):
    """[start, end) 内出现的信号，从 START 起每笔满仓复利。返回 (逐笔, 盯市净值)。"""
    o, h, l, c = (h4[k].to_numpy() for k in ("open", "high", "low", "close"))
    mask = (h4.index >= start) & (h4.index < end)
    idx = np.flatnonzero(mask)
    eq, busy, rows = START, -1, []
    path = np.full(len(o), np.nan)
    for p in np.flatnonzero(flags & mask):
        if p + 1 <= busy or p + 1 > idx[-1]:
            continue
        res = long_trade(o, h, l, p + 1, TP, SL, MAX_BARS, None)
        if res is None:
            continue
        net, q = res
        path[p + 1:q] = eq * (c[p + 1:q] / o[p + 1] - COST / 2)
        rows.append({"entry_time": h4.index[p + 1], "kind": kinds[p], "entry_price": o[p + 1], "exit_bar": h4.index[q],
                     "days": (q - p) / 6, "net": net, "equity_before": eq, "equity_after": eq * (1 + net)})
        eq *= 1 + net
        path[q] = eq
        busy = q
    curve = pd.Series(path[idx[0]:max(busy, idx[-1]) + 1]).ffill().fillna(START)
    return pd.DataFrame(rows), curve, c[idx[-1]] / o[idx[0]] - 1


def stats(t: pd.DataFrame, curve: pd.Series, hold: float) -> dict:
    r = t["net"].to_numpy()
    w, ls = r[r > 0], r[r <= 0]
    return {"end_equity": t["equity_after"].iloc[-1], "ret": t["equity_after"].iloc[-1] / START - 1, "hold": hold, "n": len(r),
            "n_triple": int((t["kind"] == "三重底").sum()), "wins": len(w), "win": len(w) / len(r),
            "payoff": w.mean() / abs(ls.mean()) if len(ls) else np.nan, "maxdd": (curve / curve.cummax() - 1).min(),
            "worst": r.min(), "time_in_market": t["days"].sum() / (len(curve) / 6)}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    h4 = load("4h")
    e = build_entries(h4)
    flags = (e["A1"] | e["A6"]).to_numpy()
    kinds = np.where(e["A6"].to_numpy(), "三重底", "均线买盘")
    rows, trades = [], []
    for year in range(2018, h4.index[-1].year + 1):
        t, curve, hold = replay(h4, flags, kinds, pd.Timestamp(f"{year}-01-01"), pd.Timestamp(f"{year + 1}-01-01"))
        rows.append({"year": year, **stats(t, curve, hold)})
        trades.append(t.assign(year=year))
    yearly = pd.DataFrame(rows)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    allt = pd.concat(trades)
    allt.to_csv(OUT / "trades.csv", index=False)
    r = allt["net"].to_numpy()
    pd.set_option("display.width", 220, "display.max_columns", 20)
    print(yearly.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print(f"合计 {len(r)} 笔 胜率 {(r > 0).mean():.4f} 盈亏比 {r[r > 0].mean() / abs(r[r <= 0].mean()):.4f} 均值 {r.mean():.4f} "
          f"年末平均 {yearly['end_equity'].mean():.0f} 亏损年 {(yearly['ret'] < 0).sum()}")
    end = h4.index[-1] + pd.Timedelta(hours=4)
    start = end - pd.Timedelta(days=365)
    t, curve, hold = replay(h4, flags, kinds, start, end)
    t.to_csv(OUT / "last_365d_trades.csv", index=False)
    print(f"\n近一年 {start} ~ {end}")
    print({k: round(float(v), 4) for k, v in stats(t, curve, hold).items()})
    print(t[["entry_time", "kind", "entry_price", "days", "net", "equity_after"]].to_string(index=False, float_format=lambda x: f"{x:.4f}"))


if __name__ == "__main__":
    main()
