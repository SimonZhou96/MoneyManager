"""H37-OOS 冻结参数的跨币种检验。

规格见 docs/quant-research-h37-spec.md 的 H37-OOS 一节。规则与 H37-BOT3 完全相同，不改参数。

用法（在 stock_screener/ 下）：
    PYTHONPATH=. .venv/bin/python scripts/run_h37_oos.py --fetch
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_bear import COST, late_bear_windows
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_bottom2 import long_trade
from scripts.run_h37_bottom_yearly import MAX_BARS, SL, TP
from scripts.run_h37_regime import API, COLS, load

OUT = Path("data/research/archives/H37/oos")
SYMBOLS = ["ETHUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "LTCUSDT", "SOLUSDT", "DOGEUSDT"]
SEED = 37


def fetch(symbol: str):
    now, start, rows = int(time.time() * 1000), int(pd.Timestamp("2017-08-01").timestamp() * 1000), []
    while True:
        url = f"{API}?symbol={symbol}&interval=4h&limit=1000&startTime={start}"
        batch = json.loads(subprocess.run(["curl", "-sS", "--fail", "-m", "30", url], check=True, capture_output=True).stdout)
        if not batch:
            break
        rows.extend(batch)
        start = batch[-1][0] + 1
        if len(batch) < 1000:
            break
        time.sleep(0.25)
    df = pd.DataFrame([r[:11] for r in rows], columns=COLS)
    df[df["close_time"] < now].drop_duplicates("open_time").to_csv(OUT / "raw" / f"{symbol}.csv", index=False)


def load_symbol(symbol: str) -> pd.DataFrame:
    df = pd.read_csv(OUT / "raw" / f"{symbol}.csv")
    df.index = pd.to_datetime(df["open_time"], unit="ms")
    return df[["open", "high", "low", "close", "volume", "taker_base"]].astype(float).sort_index()


def sharpe(curve: pd.Series) -> float:
    r = curve.resample("D").last().dropna().pct_change().dropna()
    return float(r.mean() / r.std() * np.sqrt(365)) if r.std() > 0 else np.nan


def evaluate(symbol: str, h4: pd.DataFrame, mask: np.ndarray, concat: bool, rng) -> tuple:
    o, h, l, c = (h4[k].to_numpy() for k in ("open", "high", "low", "close"))
    e = build_entries(h4)
    flags = (e["A1"] | e["A6"]).to_numpy() & mask
    eq, busy, rets = 1.0, -1, []
    path = np.full(len(o), np.nan)
    for p in np.flatnonzero(flags):
        if p + 1 <= busy or p + 1 >= len(o):
            continue
        res = long_trade(o, h, l, p + 1, TP, SL, MAX_BARS, None)
        if res is None:
            continue
        net, q = res
        path[p + 1:q] = eq * (c[p + 1:q] / o[p + 1] - COST / 2)
        eq *= 1 + net
        path[q] = eq
        busy = q
        rets.append(net)
    rets = np.array(rets)
    base = np.array([r[0] for r in (long_trade(o, h, l, p + 1, TP, SL, MAX_BARS, None) for p in np.flatnonzero(mask) if p + 1 < len(o)) if r])
    idx = pd.date_range("2000-01-01", periods=int(mask.sum()), freq="4h") if concat else h4.index[mask]
    curve = pd.Series(pd.Series(path).ffill().fillna(1.0).to_numpy()[mask], index=idx)
    hold = pd.Series(c[mask], index=idx)
    sd, hd = (x.resample("D").last().dropna().pct_change().dropna() for x in (curve, hold))
    k = sd.std() / hd.std() if hd.std() > 0 else 0.0
    years = mask.sum() / 2190
    w, ls = rets[rets > 0], rets[rets <= 0]
    row = {"symbol": symbol, "years": years, "n": len(rets), "per_year": len(rets) / years if years else np.nan,
           "win": float((rets > 0).mean()) if len(rets) else np.nan,
           "payoff": float(w.mean() / abs(ls.mean())) if len(w) and len(ls) else np.nan,
           "mean": float(rets.mean()) if len(rets) else np.nan, "net_total": float(curve.iloc[-1] - 1),
           "sharpe": sharpe(curve), "maxdd": float((curve / curve.cummax() - 1).min()),
           "base_win": float((base > 0).mean()), "base_mean": float(base.mean()),
           "hold_total": float(hold.iloc[-1] / hold.iloc[0] - 1), "hold_sharpe": sharpe(hold),
           "volmatch_scale": float(k), "volmatch_hold_total": float(np.prod(1 + k * hd) - 1)}
    if 0 < len(rets) < len(base):
        sims = np.array([rng.choice(base, len(rets), replace=False).mean() for _ in range(5000)])
        row["p_vs_random"] = float((sims >= rets.mean()).mean())
    return row, rets, base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true")
    args = ap.parse_args()
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    if args.fetch:
        for sym in SYMBOLS:
            fetch(sym)
    windows = late_bear_windows(load("1d"))
    data = {"BTCUSDT": load("4h"), **{s: load_symbol(s) for s in SYMBOLS}}
    rng = np.random.default_rng(SEED)
    pd.set_option("display.width", 260, "display.max_columns", 30)
    fmt = lambda x: f"{x:.3f}"
    for label, use_window in (("熊市中后期窗口", True), ("全部历史", False)):
        rows, pooled, pooled_base = [], [], []
        for sym, h4 in data.items():
            if use_window:
                ct = h4.index + pd.Timedelta(hours=4)
                mask = np.zeros(len(h4), bool)
                for _, start, end, _ in windows:
                    mask |= (ct > start) & (ct <= end + pd.Timedelta(days=1))
            else:
                mask = np.ones(len(h4), bool)
                mask[:300] = False  # 指标预热
            row, rets, base = evaluate(sym, h4, mask, use_window, rng)
            gaps = h4.index.to_series().diff()
            row["first_bar"] = str(h4.index[0].date())
            row["missing_bars"] = int((gaps[gaps > pd.Timedelta(hours=4)] / pd.Timedelta(hours=4) - 1).sum())
            rows.append(row)
            if sym != "BTCUSDT":
                pooled.append(rets)
                pooled_base.append(base)
        t = pd.DataFrame(rows)
        t.to_csv(OUT / f"summary_{'window' if use_window else 'full'}.csv", index=False)
        r, b = np.concatenate(pooled), np.concatenate(pooled_base)
        sims = np.array([rng.choice(b, len(r), replace=False).mean() for _ in range(5000)])
        oos = t[t["symbol"] != "BTCUSDT"]
        print(f"\n===== {label} =====")
        print(t[["symbol", "first_bar", "missing_bars", "years", "n", "per_year", "win", "base_win", "payoff", "mean", "base_mean", "p_vs_random",
                 "net_total", "volmatch_hold_total", "hold_total", "sharpe", "hold_sharpe", "maxdd"]].to_string(index=False, float_format=fmt))
        w, ls = r[r > 0], r[r <= 0]
        print(f"七币种合并: {len(r)} 笔 胜率 {(r > 0).mean():.3f}（随机 {(b > 0).mean():.3f}） 盈亏比 {w.mean() / abs(ls.mean()):.2f} 均值 {r.mean():+.4f}（随机 {b.mean():+.4f}） "
              f"p {(sims >= r.mean()).mean():.4f}；夏普高于持有 {int((oos['sharpe'] > oos['hold_sharpe']).sum())}/7；"
              f"累计高于等波动持有 {int((oos['net_total'] > oos['volmatch_hold_total']).sum())}/7；累计为正 {int((oos['net_total'] > 0).sum())}/7")


if __name__ == "__main__":
    main()
