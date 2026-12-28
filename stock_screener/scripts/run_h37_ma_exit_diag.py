"""H37-MAX-D：均线离场版本的逐笔低胜率归因。规格见 docs/quant-research-h37-spec.md。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_ma_exit_diag.py [SYMBOL]
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST
from scripts.run_h37_bottom import atr, build_entries
from scripts.run_h37_bottom2 import long_trade
from scripts.run_h37_ma_exit import cross_below
from scripts.run_h37_oos import load_symbol
from scripts.run_h37_regime import ema, load

OUT = Path("data/research/archives/H37/maexit")
SL = 0.08


def trades(h4: pd.DataFrame) -> pd.DataFrame:
    o, h, l, c = (h4[k].to_numpy() for k in ("open", "high", "low", "close"))
    close = h4["close"]
    sma20, ema50, ema200 = close.rolling(20).mean(), ema(close, 50), ema(close, 200)
    e = build_entries(h4)
    flags = (e["A1"] | e["A6"]).to_numpy().copy()
    flags[:300] = False
    trend = cross_below(close, sma20)
    atr_pct = (atr(h4, 14) / close).to_numpy()
    taker = (h4["taker_base"] / h4["volume"]).to_numpy()
    busy, rows = -1, []
    for p in np.flatnonzero(flags):
        if p + 1 <= busy or p + 1 >= len(o):
            continue
        res = long_trade(o, h, l, p + 1, None, SL, None, trend)
        if res is None:
            continue
        net, q = res
        busy = q
        en = o[p + 1]
        fwd = c[p + 42] / en - 1 - COST if p + 42 < len(o) else np.nan
        rows.append({"entry_time": h4.index[p + 1], "kind": "A6" if e["A6"].iloc[p] else "A1", "bars": q - p, "net": net, "gross": net + COST,
                     "mfe": h[p + 1:q + 1].max() / en - 1, "mae": l[p + 1:q + 1].min() / en - 1,
                     "gap_open": en / c[p] - 1, "dist_sma20": c[p] / sma20.iloc[p] - 1, "dist_ema50": c[p] / ema50.iloc[p] - 1,
                     "slope_sma20": sma20.iloc[p] / sma20.iloc[p - 6] - 1, "above_ema200": bool(c[p] > ema200.iloc[p]),
                     "atr_pct": atr_pct[p], "taker": taker[p], "bar_ret": c[p] / o[p] - 1, "hold42": fwd})
    return pd.DataFrame(rows)


def grp(t: pd.DataFrame, key, label: str):
    g = t.groupby(key, observed=True)["net"].agg(n="count", win=lambda x: (x > 0).mean(), mean="mean", total="sum")
    print(f"\n-- {label}\n{g.to_string(float_format=lambda x: f'{x:.4f}')}")


def main():
    sym = sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT"
    t = trades(load("4h") if sym == "BTCUSDT" else load_symbol(sym))
    OUT.mkdir(parents=True, exist_ok=True)
    t.to_csv(OUT / f"diag_trades{'' if sym == 'BTCUSDT' else '_' + sym}.csv", index=False)
    win, lose = t[t["net"] > 0], t[t["net"] <= 0]
    print(f"{sym} {len(t)} 笔 胜 {len(win)} 负 {len(lose)} 胜率 {len(win) / len(t):.3f} 均值 {t['net'].mean():.4f}")
    print(f"亏损单: 均值 {lose['net'].mean():.4f} 中位持有 {lose['bars'].median():.0f} 根; 盈利单: 均值 {win['net'].mean():.4f} 中位持有 {win['bars'].median():.0f} 根")
    grp(t, pd.cut(t["bars"], [0, 3, 6, 12, 24, 1000]), "按持有根数")
    print("\n-- 亏损单按最大浮盈")
    b = pd.cut(lose["mfe"], [-1, 0.01, 0.03, 1], labels=["<1%", "1-3%", ">3%"])
    print(lose.groupby(b, observed=True).agg(n=("net", "count"), mean_net=("net", "mean"), mean_mfe=("mfe", "mean"), bars=("bars", "median")).to_string(float_format=lambda x: f"{x:.4f}"))
    print(f"\n成本: 毛收益为正但净收益为负 {int(((t['gross'] > 0) & (t['net'] <= 0)).sum())} 笔; 毛胜率 {(t['gross'] > 0).mean():.3f}; 亏损在 -1% 以内 {int((lose['net'] > -0.01).sum())} 笔")
    lh = lose.dropna(subset=["hold42"])
    print(f"离场过早: 亏损单改持 42 根后为正 {int((lh['hold42'] > 0).sum())}/{len(lh)}，均值 {lh['hold42'].mean():.4f}（实际 {lh['net'].mean():.4f}）；"
          f"盈利单改持 42 根为正 {int((win['hold42'] > 0).sum())}/{int(win['hold42'].notna().sum())}，均值 {win['hold42'].mean():.4f}（实际 {win['net'].mean():.4f}）")
    grp(t, "kind", "入场类型")
    grp(t, "above_ema200", "收盘高于 EMA200")
    for col, lab in (("dist_sma20", "信号柱收盘离 SMA20"), ("slope_sma20", "SMA20 六根斜率"), ("atr_pct", "ATR 占比"), ("bar_ret", "信号柱涨幅"), ("taker", "买盘占比"), ("gap_open", "次开相对信号收盘")):
        grp(t, pd.qcut(t[col], 3, duplicates="drop"), f"{lab} 三分位")
    grp(t, t["entry_time"].dt.year, "年份")


if __name__ == "__main__":
    main()
