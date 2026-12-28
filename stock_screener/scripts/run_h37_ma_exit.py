"""H37-MAX：用收盘跌破均线离场替代 168 小时到期平仓。

规格见 docs/quant-research-h37-spec.md 的 H37-MAX 一节。入场沿用 H37-BOT3（A1 或 A6）。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_ma_exit.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST, late_bear_windows
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_bottom2 import long_trade
from scripts.run_h37_oos import SYMBOLS, load_symbol, sharpe
from scripts.run_h37_regime import ema, load

OUT = Path("data/research/archives/H37/maexit")
SEED = 37
EXITS = [(0.05, 0.08), (0.10, 0.10), (None, 0.08), (None, 0.10), (None, None)]


def cross_below(close: pd.Series, ma: pd.Series) -> np.ndarray:
    """本根收盘低于均线且上一根收盘不低于均线。"""
    below = close < ma
    return (below & ~below.shift(1, fill_value=True) & ma.notna()).to_numpy()


def evaluate(h4: pd.DataFrame, flags: np.ndarray, mask: np.ndarray, concat: bool, tp, sl, trend: np.ndarray) -> dict:
    o, h, l, c = (h4[k].to_numpy() for k in ("open", "high", "low", "close"))
    sl_ = sl if sl is not None else np.inf
    eq, busy, rets, days, kinds = 1.0, -1, [], [], []
    path = np.full(len(o), np.nan)
    for p in np.flatnonzero(flags & mask):
        if p + 1 <= busy or p + 1 >= len(o):
            continue
        res = long_trade(o, h, l, p + 1, tp, sl_, None, trend)
        if res is None:
            continue
        net, q = res
        path[p + 1:q] = eq * (c[p + 1:q] / o[p + 1] - COST / 2)
        eq *= 1 + net
        path[q] = eq
        busy = q
        rets.append(net)
        days.append((q - p) / 6)
        kinds.append("tp" if tp is not None and abs(net - (tp - COST)) < 1e-12 else "sl" if abs(net + sl_ + COST) < 1e-12 else "ma")
    rets = np.array(rets)
    base = np.array([r[0] for r in (long_trade(o, h, l, p + 1, tp, sl_, None, trend) for p in np.flatnonzero(mask) if p + 1 < len(o)) if r])
    idx = pd.date_range("2000-01-01", periods=int(mask.sum()), freq="4h") if concat else h4.index[mask]
    curve = pd.Series(pd.Series(path).ffill().fillna(1.0).to_numpy()[mask], index=idx)
    hold = pd.Series(c[mask], index=idx)
    w, ls = rets[rets > 0], rets[rets <= 0]
    return {"n": len(rets), "win": (rets > 0).mean(), "base_win": (base > 0).mean(), "payoff": w.mean() / abs(ls.mean()) if len(w) and len(ls) else np.nan,
            "mean": rets.mean(), "base_mean": base.mean(), "net_total": curve.iloc[-1] - 1, "sharpe": sharpe(curve), "hold_sharpe": sharpe(hold),
            "maxdd": (curve / curve.cummax() - 1).min(), "worst": rets.min(), "avg_days": np.mean(days),
            "n_tp": kinds.count("tp"), "n_sl": kinds.count("sl"), "n_ma": kinds.count("ma"), "_rets": rets, "_base": base}


def pval(rets, base, rng) -> float:
    sims = np.array([rng.choice(base, len(rets), replace=False).mean() for _ in range(5000)])
    return float((sims >= rets.mean()).mean())


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    windows = late_bear_windows(load("1d"))
    data = {"BTCUSDT": load("4h"), **{s: load_symbol(s) for s in SYMBOLS}}
    prep = {}
    for sym, h4 in data.items():
        e = build_entries(h4)
        ct = h4.index + pd.Timedelta(hours=4)
        win = np.zeros(len(h4), bool)
        for _, start, end, _ in windows:
            win |= (ct > start) & (ct <= end + pd.Timedelta(days=1))
        full = np.ones(len(h4), bool)
        full[:300] = False
        trends = {"SMA20": cross_below(h4["close"], h4["close"].rolling(20).mean()), "EMA50": cross_below(h4["close"], ema(h4["close"], 50))}
        prep[sym] = ((e["A1"] | e["A6"]).to_numpy(), {"window": (win, True), "full": (full, False)}, trends)
    rng = np.random.default_rng(SEED)
    rows = []
    for ma in ("SMA20", "EMA50"):
        for tp, sl in EXITS:
            for scope in ("window", "full"):
                pr, pb, btc = [], [], None
                for sym, h4 in data.items():
                    flags, masks, trends = prep[sym]
                    r = evaluate(h4, flags, *masks[scope], tp, sl, trends[ma])
                    if sym == "BTCUSDT":
                        btc = r
                    else:
                        pr.append(r["_rets"])
                        pb.append(r["_base"])
                    if sym == "ETHUSDT":
                        eth = r
                r7, b7 = np.concatenate(pr), np.concatenate(pb)
                rows.append({"ma": ma, "tp": tp, "sl": sl, "scope": scope, **{k: v for k, v in btc.items() if not k.startswith("_")},
                             "p": pval(btc["_rets"], btc["_base"], rng), "eth_win": eth["win"], "eth_total": eth["net_total"], "eth_sharpe": eth["sharpe"],
                             "alt_n": len(r7), "alt_win": (r7 > 0).mean(), "alt_base_win": (b7 > 0).mean(),
                             "alt_payoff": r7[r7 > 0].mean() / abs(r7[r7 <= 0].mean()), "alt_mean": r7.mean(), "alt_base_mean": b7.mean(), "alt_p": pval(r7, b7, rng)})
    t = pd.DataFrame(rows)
    t.to_csv(OUT / "summary.csv", index=False)
    pd.set_option("display.width", 300, "display.max_columns", 40)
    print(t.to_string(index=False, float_format=lambda x: f"{x:.3f}"))


if __name__ == "__main__":
    main()
