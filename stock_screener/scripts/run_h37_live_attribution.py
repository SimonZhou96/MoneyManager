"""H37-LIVE-D：线上生效版 103 笔的胜率归因，逐个已有指标检验能否区分胜负。

规格见 docs/quant-research-h37-spec.md 的 H37-LIVE-D 一节。BTC 2018 至 2026-12-28 全部为已查看数据，
只做描述性检验，不选参数、不产生新规则。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_live_attribution.py
"""

from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import fisher_exact, mannwhitneyu

from scripts.run_h37_bear import rsi
from scripts.run_h37_fakeout import load_h4, prepare, run_trades
from scripts.run_h37_regime import ema, macd

DOC = Path(__file__).resolve().parents[2] / "docs/h37-live-d"
END = "2026-12-28 00:00"
FAKE_BARS = 12
FEATURES = ["dist_sma20_atr", "rsi", "macd_hist_atr", "vol_ratio20", "taker", "atr_pct",
            "sma20_slope6", "ema50_vs_ema200", "close_vs_ema200", "ret30"]


def build():
    h = load_h4("BTCUSDT").loc[:END]
    d = prepare(h)
    t, _ = run_trades(d, "E0")
    c, vol = h.close, h.volume
    sma20, ema50, ema200 = c.rolling(20).mean(), ema(c, 50), ema(c, 200)
    atr = pd.Series(d["atr"], index=h.index)
    _, hist = macd(c)
    values = {
        "dist_sma20_atr": (c - sma20) / atr,
        "rsi": rsi(c),
        "macd_hist_atr": hist / atr,
        "vol_ratio20": vol / vol.shift().rolling(20).mean(),
        "taker": h.taker_base / vol,
        "atr_pct": atr / c * 100,
        "sma20_slope6": (sma20 / sma20.shift(6) - 1) * 100,
        "ema50_vs_ema200": (ema50 / ema200 - 1) * 100,
        "close_vs_ema200": (c / ema200 - 1) * 100,
        "ret30": (c / c.shift(30) - 1) * 100,
    }
    p = t.p.to_numpy()
    out = pd.DataFrame({"entry": h.index[p + 1], "kind": np.where(d["a6"][p], "A6", "A1"),
                        "bars": t.bars.to_numpy(), "net": t.net.to_numpy()})
    for name, series in values.items():
        out[name] = series.to_numpy()[p]
    out["win"] = out.net > 0
    out["fast"] = out.bars <= FAKE_BARS
    out["mfe"] = [d["h"][a + 1:a + b + 1].max() / d["o"][a + 1] - 1 for a, b in zip(t.p, t.bars)]
    return out


def holm(p):
    order = np.argsort(p)
    adjusted, running = np.empty(len(p)), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, p[i] * (len(p) - rank)))
        adjusted[i] = running
    return adjusted


def indicators(t):
    rows = []
    for name in FEATURES:
        tier = pd.qcut(t[name], 3, labels=["low", "mid", "high"])
        row = {"feature": name}
        for label in ("low", "mid", "high"):
            part = t[tier == label]
            row.update({f"{label}_n": len(part), f"{label}_wins": int(part.win.sum()),
                        f"{label}_win": part.win.mean(), f"{label}_mean": part.net.mean(),
                        f"{label}_fast": part.fast.mean(),
                        f"{label}_lo": part[name].min(), f"{label}_hi": part[name].max()})
        low, high = t[tier == "low"], t[tier == "high"]
        row["fisher_p"] = fisher_exact([[low.win.sum(), (~low.win).sum()],
                                        [high.win.sum(), (~high.win).sum()]])[1]
        row["mwu_p"] = mannwhitneyu(t.loc[t.win, name], t.loc[~t.win, name], alternative="two-sided").pvalue
        rows.append(row)
    result = pd.DataFrame(rows)
    result["fisher_holm"] = holm(result.fisher_p.to_numpy())
    result["mwu_holm"] = holm(result.mwu_p.to_numpy())
    return result


def position(t):
    """价格与 EMA50 相对 EMA200 的位置组合。"""
    t = t.assign(price_above=t.close_vs_ema200 > 0, ema50_above=t.ema50_vs_ema200 > 0)
    table = t.groupby(["price_above", "ema50_above"]).agg(
        n=("net", "size"), wins=("win", "sum"), win=("win", "mean"), mean=("net", "mean"),
        total=("net", "sum"), fast=("fast", "mean")).reset_index()
    above, below = t[t.price_above], t[~t.price_above]
    p = fisher_exact([[above.win.sum(), (~above.win).sum()], [below.win.sum(), (~below.win).sum()]])[1]
    return table, p, above, below


def main():
    t = build()
    assert len(t) == 103 and t.win.sum() == 45, (len(t), t.win.sum())
    DOC.mkdir(exist_ok=True)
    ind = indicators(t)
    table, p_above, above, below = position(t)
    t.to_csv(DOC / "trades.csv", index=False)
    ind.to_csv(DOC / "indicators.csv", index=False)
    table.to_csv(DOC / "position.csv", index=False)
    lose = t[~t.win]
    print(f"{len(t)} 笔 {t.win.sum()} 胜 胜率 {t.win.mean():.4f} 均值 {t.net.mean():.4f}")
    print(f"亏损 {len(lose)}：12 根内离场 {int(lose.fast.sum())}，最大浮盈 <1% {int((lose.mfe < .01).sum())}，"
          f"1%–3% {int(((lose.mfe >= .01) & (lose.mfe < .03)).sum())}，≥3% {int((lose.mfe >= .03).sum())}，"
          f"亏损 1% 以内 {int((lose.net > -.01).sum())}，触发 8% 止损 {int((lose.net <= -.08).sum())}")
    print(ind[["feature", "low_win", "mid_win", "high_win", "fisher_p", "fisher_holm", "mwu_p", "mwu_holm"]]
          .round(4).to_string(index=False))
    print(table.round(4).to_string(index=False))
    print(f"价格在 EMA200 上 {len(above)} 笔 {above.win.mean():.1%} / 下 {len(below)} 笔 {below.win.mean():.1%}，"
          f"Fisher p={p_above:.4f}")
    print(t.groupby(t.entry.dt.year).agg(n=("net", "size"), wins=("win", "sum")).T.to_string())


if __name__ == "__main__":
    main()
