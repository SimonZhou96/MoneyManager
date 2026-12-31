"""H37-FB：假突破的事前识别（A）与买入后的高点离场（B）。

规格见 docs/quant-research-h37-spec.md 的 H37-FB 一节。基准规则为 A1 或 A6 入场，
收盘跌破 SMA20 离场，止损 8%，不设止盈。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_fakeout.py --part B
    PYTHONPATH=. .venv/bin/python scripts/run_h37_fakeout.py --part A   # 需先下载 D43
"""

import argparse
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST, rsi
from scripts.run_h37_bottom import atr, build_entries
from scripts.run_h37_ma_exit import cross_below
from scripts.run_h37_oos import SYMBOLS, load_symbol, sharpe
from scripts.run_h37_regime import load, macd

OUT = Path("data/research/archives/H37/fb")
SEED, SL, FAKE_BARS = 37, 0.08, 12
ALL = ["BTCUSDT", *SYMBOLS]
EXITS = ["E0", "E1", "E2", "E3a", "E3b", "E4", "E5", "E6"]
METRIC_COLS = {"sum_open_interest": "oi", "count_long_short_ratio": "ls_acct", "sum_toptrader_long_short_ratio": "top_pos",
               "count_toptrader_long_short_ratio": "top_acct", "sum_taker_long_short_vol_ratio": "taker_ls"}


def load_h4(sym: str) -> pd.DataFrame:
    return load("4h") if sym == "BTCUSDT" else load_symbol(sym)


def prepare(h4: pd.DataFrame) -> dict:
    """各离场规则在每根收盘时的触发标记，以及模拟所需数组。"""
    c, hi, lo, op, vol = (h4[k] for k in ("close", "high", "low", "open", "volume"))
    sma20, sd = c.rolling(20).mean(), c.rolling(20).std(ddof=0)
    r = rsi(c)
    _, hist = macd(c)
    upper = sma20 + 2 * sd
    vol_avg = vol.shift().rolling(20).mean()
    sig = {
        "E1": (r < 70) & (r.shift() >= 70),
        "E2": (hist > 0) & (hist < hist.shift()) & (hist.shift() < hist.shift(2)) & (hist.shift(2) < hist.shift(3)),
        "E4": ((hi >= upper) | (hi.shift() >= upper.shift())) & (c < upper) & (c < op),
        "E5": (vol > 2.5 * vol_avg) & (hi >= hi.rolling(20).max()) & (c < (hi + lo) / 2),
    }
    e = build_entries(h4)
    flags = (e["A1"] | e["A6"]).to_numpy().copy()
    flags[:300] = False
    return {"o": op.to_numpy(), "h": hi.to_numpy(), "l": lo.to_numpy(), "c": c.to_numpy(), "atr": atr(h4).to_numpy(),
            "ma": cross_below(c, sma20), "flags": flags, "a6": e["A6"].to_numpy(),
            **{k: v.fillna(False).to_numpy() for k, v in sig.items()}}


def simulate(d: dict, p: int, mode: str):
    """位置 p 开盘买入，返回 (净收益, 离场柱位置)；数据不足返回 None。"""
    result = _simulate_exit(d, p, mode)
    if result is None:
        return None
    net, trigger, _ = result
    return net, trigger


def _simulate_exit(d: dict, p: int, mode: str):
    """返回净收益、退出触发柱和实际成交所在柱。"""
    o, h, l, c = d["o"], d["h"], d["l"], d["c"]
    entry, n = o[p], len(o)
    hh, armed = -np.inf, False
    extra = d.get(mode)
    k = {"E3a": 2.0, "E3b": 3.0}.get(mode)
    for q in range(p, n - 1):
        stop = entry if armed else entry * (1 - SL)
        if l[q] <= stop:
            return stop / entry - 1 - COST, q, q
        hh = max(hh, h[q])
        if mode == "E6" and hh / entry - 1 >= 0.03:
            armed = True
        if d["ma"][q] or (extra is not None and extra[q]) or (k is not None and c[q] < hh - k * d["atr"][q]):
            return o[q + 1] / entry - 1 - COST, q, q + 1
    return None


def run_trades(d: dict, mode: str):
    busy, rows = -1, []
    path = np.full(len(d["o"]), np.nan)
    eq = 1.0
    for p in np.flatnonzero(d["flags"]):
        if p + 1 <= busy or p + 1 >= len(d["o"]):
            continue
        res = _simulate_exit(d, p + 1, mode)
        if res is None:
            continue
        net, q, fill_bar = res
        # E0 只在成交柱实现退出；其他审核版保留原曲线口径。
        mark_end = fill_bar if mode == "E0" else q
        path[p + 1:mark_end] = eq * (d["c"][p + 1:mark_end] / d["o"][p + 1] - COST / 2)
        eq *= 1 + net
        path[mark_end] = eq
        busy = q
        rows.append((p, q - p, net))
    return pd.DataFrame(rows, columns=["p", "bars", "net"]), pd.Series(path).ffill().fillna(1.0)


def part_b():
    rng = np.random.default_rng(SEED)
    data = {s: load_h4(s) for s in ALL}
    prep = {s: prepare(h) for s, h in data.items()}
    rows = []
    for mode in EXITS:
        alt_r, alt_b, row = [], [], {"exit": mode}
        for s in ALL:
            d = prep[s]
            t, curve = run_trades(d, mode)
            r = t["net"].to_numpy()
            if s == "BTCUSDT":
                curve.index = data[s].index
                cv = curve.iloc[300:]
                w, ls = r[r > 0], r[r <= 0]
                row.update(n=len(r), win=(r > 0).mean(), payoff=w.mean() / abs(ls.mean()), mean=r.mean(), total=cv.iloc[-1] - 1,
                           sharpe=sharpe(cv), maxdd=(cv / cv.cummax() - 1).min(), avg_days=t["bars"].mean() / 6)
            else:
                base = [simulate(d, p, mode) for p in range(300, len(d["o"]) - 1, 3)]
                alt_r.append(r)
                alt_b.append(np.array([x[0] for x in base if x]))
        r7, b7 = np.concatenate(alt_r), np.concatenate(alt_b)
        sims = np.array([rng.choice(b7, len(r7), replace=False).mean() for _ in range(5000)])
        row.update(alt_n=len(r7), alt_win=(r7 > 0).mean(), alt_payoff=r7[r7 > 0].mean() / abs(r7[r7 <= 0].mean()), alt_mean=r7.mean(),
                   alt_base_win=(b7 > 0).mean(), alt_base_mean=b7.mean(), alt_p=(sims >= r7.mean()).mean(),
                   alt_pos_coins=int(sum(x.mean() > 0 for x in alt_r)))
        rows.append(row)
        print(row, flush=True)
    t = pd.DataFrame(rows)
    t.to_csv(OUT / "exits.csv", index=False)
    print(t.to_string(index=False, float_format=lambda x: f"{x:.4f}"))


def load_metrics(sym: str) -> pd.DataFrame:
    """D43 聚合到 4h：各比值取柱内最后一个值，主动买卖量比取柱内均值。索引为柱开盘时间。"""
    cache = OUT / f"metrics_4h_{sym}.csv"
    if cache.exists():
        return pd.read_csv(cache, index_col=0, parse_dates=True)
    parts = []
    for f in sorted((OUT / "metrics").glob(f"{sym}-*.zip")):
        try:
            with zipfile.ZipFile(f) as z:
                parts.append(pd.read_csv(z.open(z.namelist()[0])))
        except (zipfile.BadZipFile, IndexError, pd.errors.EmptyDataError):
            continue
    m = pd.concat(parts)
    m.index = pd.to_datetime(m["create_time"]).dt.floor("5min")
    m = m[list(METRIC_COLS)].apply(pd.to_numeric, errors="coerce").rename(columns=METRIC_COLS).sort_index()
    m = m[~m.index.duplicated()]
    g = m.resample("4h", closed="right", label="left")
    out = g.last()
    out["taker_ls"] = g["taker_ls"].mean()
    out["days_files"] = len(parts)
    out.to_csv(cache)
    return out


def features(sym: str) -> pd.DataFrame:
    h4 = load_h4(sym)
    d = prepare(h4)
    t, _ = run_trades(d, "E0")
    vol, taker = h4["volume"], h4["taker_base"] / h4["volume"]
    avg20 = vol.shift().rolling(20).mean()
    m = load_metrics(sym).reindex(h4.index)
    f = pd.DataFrame({"vol_ratio": vol / avg20, "vol6_ratio": vol.rolling(6).mean() / vol.shift(6).rolling(20).mean(),
                      "taker": taker, "taker6": h4["taker_base"].rolling(6).sum() / vol.rolling(6).sum(),
                      "ls_acct": m["ls_acct"], "top_pos": m["top_pos"], "top_acct": m["top_acct"], "taker_ls": m["taker_ls"],
                      "oi_chg24": m["oi"] / m["oi"].shift(6) - 1, "ls_chg24": m["ls_acct"] / m["ls_acct"].shift(6) - 1})
    out = f.iloc[t["p"].to_numpy()].reset_index(drop=True)
    out["symbol"], out["time"], out["net"], out["bars"] = sym, h4.index[t["p"].to_numpy()], t["net"], t["bars"]
    out["fake"] = (out["bars"] <= FAKE_BARS) & (out["net"] <= 0)
    out["a6"] = d["a6"][t["p"].to_numpy()]
    return out


def auc(x: np.ndarray, y: np.ndarray) -> float:
    r = pd.Series(x).rank().to_numpy()
    n1, n0 = y.sum(), (~y).sum()
    return (r[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0) if n1 and n0 else np.nan


def feature_row(t: pd.DataFrame, col: str, rng) -> dict:
    x = t.dropna(subset=[col])
    rank = x.groupby("symbol")[col].rank(pct=True)
    y = x["fake"].to_numpy()
    a = auc(rank.to_numpy(), y)
    sims = np.array([auc(rank.to_numpy(), rng.permutation(y)) for _ in range(5000)])
    row = {"feature": col, "n": len(x), "fake_rate": y.mean(), "auc": a, "p": (np.abs(sims - 0.5) >= abs(a - 0.5)).mean()}
    b = pd.cut(rank, [0, 1 / 3, 2 / 3, 1], labels=["low", "mid", "high"])
    for lab, g in x.groupby(b, observed=True):
        row.update({f"{lab}_n": len(g), f"{lab}_fake": g["fake"].mean(), f"{lab}_win": (g["net"] > 0).mean(), f"{lab}_mean": g["net"].mean()})
    worst = "high" if a > 0.5 else "low"
    kept = x[b != worst]
    row.update(worst=worst, kept_n=len(kept), kept_win=(kept["net"] > 0).mean(), kept_mean=kept["net"].mean(),
               all_win=(x["net"] > 0).mean(), all_mean=x["net"].mean())
    return row


def part_a():
    rng = np.random.default_rng(SEED)
    t = pd.concat([features(s) for s in ALL], ignore_index=True)
    t.to_csv(OUT / "features.csv", index=False)
    cols = ["vol_ratio", "vol6_ratio", "taker", "taker6", "ls_acct", "top_pos", "top_acct", "taker_ls", "oi_chg24", "ls_chg24"]
    cov = t.groupby("symbol").agg(n=("net", "count"), with_metrics=("ls_acct", "count"), fake=("fake", "mean"), win=("net", lambda x: (x > 0).mean()))
    print(cov.to_string(float_format=lambda x: f"{x:.3f}"))
    pd.set_option("display.width", 320, "display.max_columns", 40)
    for label, sub in (("BTC", t[t["symbol"] == "BTCUSDT"]), ("七币种合并", t[t["symbol"] != "BTCUSDT"])):
        res = pd.DataFrame([feature_row(sub, c, rng) for c in cols])
        order = res["p"].sort_values().index
        holm, prev = {}, 0.0
        for k, i in enumerate(order):
            prev = max(prev, min(1.0, res.loc[i, "p"] * (len(res) - k)))
            holm[i] = prev
        res["p_holm"] = pd.Series(holm)
        res.to_csv(OUT / f"features_{'btc' if label == 'BTC' else 'alts'}.csv", index=False)
        print(f"\n===== {label} =====\n{res.to_string(index=False, float_format=lambda x: f'{x:.3f}')}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=["A", "B"], required=True)
    OUT.mkdir(parents=True, exist_ok=True)
    part_a() if ap.parse_args().part == "A" else part_b()
