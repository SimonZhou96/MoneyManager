"""H37-3MA：在 SMA20、EMA50 之外加入第三根均线作过滤或离场。规格见 docs/quant-research-h37-spec.md。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_three_ma.py
"""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import late_bear_windows
from scripts.run_h37_fakeout import ALL, load_h4, prepare, run_trades, simulate
from scripts.run_h37_ma_exit import cross_below
from scripts.run_h37_oos import sharpe
from scripts.run_h37_regime import ema, load

OUT = Path("data/research/archives/H37/3ma")
SEED = 37
COMBOS = [("F0", "sma20"), ("F1", "sma20"), ("F2", "sma20"), ("F3", "sma20"), ("F4", "sma20"), ("F5", "sma20"), ("F2", "ema50"), ("F2", "third")]


def variants(h4: pd.DataFrame, n: int) -> tuple:
    c = h4["close"]
    e50, third = ema(c, 50), ema(c, n)
    up = third > third.shift(6)
    filt = {"F0": pd.Series(True, index=c.index), "F1": c > third, "F2": e50 > third, "F3": up, "F4": (e50 > third) & up, "F5": c < third}
    exits = {"ema50": cross_below(c, e50), "third": cross_below(c, third)}
    return {k: (v & third.notna()).to_numpy() for k, v in filt.items()}, exits


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(SEED)
    windows = late_bear_windows(load("1d"))
    data = {s: load_h4(s) for s in ALL}
    prep = {s: prepare(h) for s, h in data.items()}
    rows = []
    for n in (150, 100, 200):
        var = {s: variants(h, n) for s, h in data.items()}
        for f, ex in COMBOS:
            row, alt_r, alt_b = {"third": n, "filter": f, "exit": ex}, [], []
            for s in ALL:
                filt, exits = var[s]
                d = dict(prep[s])
                d["flags"] = prep[s]["flags"] & filt[f]
                if ex != "sma20":
                    d["ma"] = exits[ex]
                t, curve = run_trades(d, "E0")
                r = t["net"].to_numpy()
                if s == "BTCUSDT":
                    idx = data[s].index
                    curve.index = idx
                    cv = curve.iloc[300:]
                    years = len(cv) / 2190
                    ct = idx + pd.Timedelta(hours=4)
                    win = np.zeros(len(idx), bool)
                    for _, a, b, _ in windows:
                        win |= (ct > a) & (ct <= b + pd.Timedelta(days=1))
                    et = idx[t["p"].to_numpy() + 1]
                    inw = win[t["p"].to_numpy()]
                    w, ls = r[r > 0], r[r <= 0]
                    row.update(n=len(r), per_year=len(r) / years, win=(r > 0).mean(), payoff=w.mean() / abs(ls.mean()), mean=r.mean(),
                               total=cv.iloc[-1] - 1, sharpe=sharpe(cv), maxdd=(cv / cv.cummax() - 1).min(), avg_days=t["bars"].mean() / 6,
                               bear_n=int(inw.sum()), bear_win=(r[inw] > 0).mean() if inw.any() else np.nan,
                               bear_mean=r[inw].mean() if inw.any() else np.nan, bear_sum=r[inw].sum(),
                               last365_n=int((et > idx[-1] - pd.Timedelta(days=365)).sum()))
                else:
                    pool = np.flatnonzero(filt[f])
                    base = [simulate(d, p + 1, "E0") for p in pool[(pool >= 300) & (pool < len(d["o"]) - 2)][::3]]
                    alt_r.append(r)
                    alt_b.append(np.array([x[0] for x in base if x]))
            r7, b7 = np.concatenate(alt_r), np.concatenate(alt_b)
            sims = np.array([rng.choice(b7, len(r7), replace=False).mean() for _ in range(5000)])
            row.update(alt_n=len(r7), alt_win=(r7 > 0).mean(), alt_payoff=r7[r7 > 0].mean() / abs(r7[r7 <= 0].mean()), alt_mean=r7.mean(),
                       alt_base_win=(b7 > 0).mean(), alt_base_mean=b7.mean(), alt_p=(sims >= r7.mean()).mean(),
                       alt_pos_coins=int(sum(x.mean() > 0 for x in alt_r if len(x))))
            rows.append(row)
    t = pd.DataFrame(rows)
    t.to_csv(OUT / "summary.csv", index=False)
    pd.set_option("display.width", 320, "display.max_columns", 40)
    print(t.to_string(index=False, float_format=lambda x: f"{x:.3f}"))


if __name__ == "__main__":
    main()
