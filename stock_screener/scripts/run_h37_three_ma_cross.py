"""H37-3MA-X：SMA20 上穿 EMA50 且两线都在 EMA150 上方才买入。规格见 docs/quant-research-h37-spec.md。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_three_ma_cross.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST
from scripts.run_h37_bottom2 import long_trade
from scripts.run_h37_fakeout import ALL, load_h4, prepare, simulate
from scripts.run_h37_oos import sharpe
from scripts.run_h37_regime import ema

OUT = Path("data/research/archives/H37/3ma")
SEED = 37


def entries(h4: pd.DataFrame) -> dict:
    c = h4["close"]
    s20, e50, e150 = c.rolling(20).mean(), ema(c, 50), ema(c, 150)
    cross = (s20 > e50) & (s20.shift() <= e50.shift())
    aligned = (e50 > e150) & (s20 > e150)
    taker = h4["taker_base"] / h4["volume"] > 0.5
    return {"G1": (cross & aligned).fillna(False).to_numpy(), "G2": (cross & aligned & taker).fillna(False).to_numpy(),
            "pool": aligned.fillna(False).to_numpy()}


def one(d: dict, p: int, fixed: bool):
    return long_trade(d["o"], d["h"], d["l"], p, 0.05, 0.08, 42, None) if fixed else simulate(d, p, "E0")


def run(d: dict, flags: np.ndarray, fixed: bool, index):
    busy, eq, rows = -1, 1.0, []
    path = np.full(len(d["o"]), np.nan)
    for p in np.flatnonzero(flags):
        if p < 300 or p + 1 <= busy or p + 1 >= len(d["o"]):
            continue
        res = one(d, p + 1, fixed)
        if res is None:
            continue
        net, q = res
        path[p + 1:q] = eq * (d["c"][p + 1:q] / d["o"][p + 1] - COST / 2)
        eq *= 1 + net
        path[q] = eq
        busy = q
        rows.append({"entry_time": index[p + 1], "entry_price": d["o"][p + 1], "exit_time": index[min(q + 1, len(index) - 1)], "days": (q - p) / 6, "net": net})
    return pd.DataFrame(rows), pd.Series(path, index=index).ffill().fillna(1.0)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(SEED)
    data = {s: load_h4(s) for s in ALL}
    prep = {s: prepare(h) for s, h in data.items()}
    ent = {s: entries(h) for s, h in data.items()}
    for name, key, fixed in (("G1", "G1", False), ("G2", "G2", False), ("G1-T", "G1", True)):
        alt_r, alt_b = [], []
        for s in ALL:
            d = prep[s]
            t, curve = run(d, ent[s][key], fixed, data[s].index)
            r = t["net"].to_numpy()
            if s == "BTCUSDT":
                cv = curve.iloc[300:]
                w, ls = r[r > 0], r[r <= 0]
                print(f"\n===== {name} BTC {len(r)} 笔 年均 {len(r) / (len(cv) / 2190):.1f} 胜率 {(r > 0).mean():.3f} 盈亏比 {w.mean() / abs(ls.mean()):.2f} 均值 {r.mean():+.4f} "
                      f"盈利均值 {w.mean():+.4f} 亏损均值 {ls.mean():+.4f} 累计 {cv.iloc[-1] - 1:+.3f} 夏普 {sharpe(cv):.2f} 回撤 {(cv / cv.cummax() - 1).min():.3f} 平均持有 {t['days'].mean():.1f} 天")
                yr = t.groupby(t["entry_time"].dt.year)["net"].agg(end=lambda x: 10000 * np.prod(1 + x), n="count", wins=lambda x: (x > 0).sum())
                print("分年 " + " ".join(f"{y}:{v.end:.0f}({int(v.wins)}/{int(v.n)})" for y, v in yr.iterrows()))
                print(t.tail(5).to_string(index=False, float_format=lambda x: f"{x:.4f}"))
                if name == "G1":
                    t.to_csv(OUT / "cross_trades.csv", index=False)
            else:
                pool = np.flatnonzero(ent[s]["pool"])
                base = [one(d, p + 1, fixed) for p in pool[(pool >= 300) & (pool < len(d["o"]) - 2)][::3]]
                alt_r.append(r)
                alt_b.append(np.array([x[0] for x in base if x]))
                print(f"  {s} {len(r)} 笔 胜率 {(r > 0).mean():.3f} 均值 {r.mean():+.4f} 累计 {curve.iloc[-1] - 1:+.3f} 夏普 {sharpe(curve.iloc[300:]):.2f} 持有夏普 {sharpe(data[s]['close'].iloc[300:]):.2f}")
        r7, b7 = np.concatenate(alt_r), np.concatenate(alt_b)
        sims = np.array([rng.choice(b7, len(r7), replace=False).mean() for _ in range(5000)])
        print(f"七币种合并 {len(r7)} 笔 胜率 {(r7 > 0).mean():.3f}（随机 {(b7 > 0).mean():.3f}） 盈亏比 {r7[r7 > 0].mean() / abs(r7[r7 <= 0].mean()):.2f} "
              f"均值 {r7.mean():+.4f}（随机 {b7.mean():+.4f}） p {(sims >= r7.mean()).mean():.4f}")


if __name__ == "__main__":
    main()
