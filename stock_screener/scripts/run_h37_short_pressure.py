"""FB2A/E. From stock_screener run PYTHONPATH=. .venv/bin/python scripts/run_h37_short_pressure.py --fetch"""

import argparse
import io
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from scipy.stats import fisher_exact

from scripts.run_h37_fakeout import ALL, COST, load_h4, prepare, run_trades, sharpe

ROOT = Path("data/research/archives/H37")
OUT = ROOT / "fb2e"
STEP = pd.Timedelta(hours=4)
sessions = threading.local()


def replay(symbol):
    h = load_h4(symbol).loc[:"2026-12-28 00:00"]
    assert h.index.is_unique and h.index.is_monotonic_increasing
    d = prepare(h)
    dist = (h.close - h.close.rolling(20).mean()) / d["atr"]
    high = (h.close - h.high.shift().rolling(20).max()) / d["atr"]
    rows, stats = [], []
    for version, keep in [
        ("base", np.ones(len(h), bool)),
        ("atr", d["a6"] | (dist.values >= 0.5)),
    ]:
        t, equity = run_trades(dict(d, flags=d["flags"] & keep), "E0")
        equity.index = h.index
        equity = equity.iloc[300:]
        t["symbol"], t["version"] = symbol, version
        t["signal"] = h.index[t.p] + STEP
        t["branch"] = np.where(d["a6"][t.p], "A6", "A1")
        t["distance"], t["prev_high"] = dist.values[t.p], high.values[t.p]
        t["fake"] = (t.bars <= 12) & (t.net <= 0)
        t["ret48"] = [
            r.net if r.bars <= 12 else d["o"][r.p + 13] / d["o"][r.p + 1] - 1 - COST
            for r in t.itertuples()
        ]
        if version == "base":
            base = t.set_index("p")
        matched = t.set_index("p").reindex(base.index)
        missed = base[matched.net.isna()]
        stats.append(
            {
                "symbol": symbol,
                "version": version,
                "n": len(t),
                "fake": t.fake.mean(),
                "win": (t.net > 0).mean(),
                "mean": t.net.mean(),
                "total": equity.iloc[-1] - 1,
                "sharpe": sharpe(equity),
                "dd": (equity / equity.cummax() - 1).min(),
                "top5": base.nlargest(5, "net").index.isin(t.p).sum(),
                "missed": missed.net.sum(),
                "aligned48": matched.ret48.fillna(0).mean(),
            }
        )
        rows.append(t)
    return pd.concat(rows, ignore_index=True), stats


def archive(key, fetch):
    sym, day = key
    path = OUT / "metrics" / f"{sym}-metrics-{day}.zip"
    btc = ROOT / "metrics" / f"{day}.zip"
    if sym == "BTCUSDT" and btc.exists():
        path = btc
    if not path.exists() and fetch:
        if not hasattr(sessions, "http"):
            sessions.http = requests.Session()
        url = f"https://data.binance.vision/data/futures/um/daily/metrics/{sym}/{path.name}"
        for _ in range(2):
            try:
                r = sessions.http.get(url, timeout=15)
                if r.status_code == 404:
                    break
                r.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                    if z.testzip() is None:
                        path.write_bytes(r.content)
                        break
            except (requests.RequestException, zipfile.BadZipFile):
                continue
    if not path.exists():
        return None
    frame = pd.read_csv(path, compression="zip")
    assert frame.symbol.eq(sym).all()
    frame.index = pd.to_datetime(frame.create_time)
    return frame[["sum_open_interest", "sum_toptrader_long_short_ratio"]].rename(
        columns={"sum_open_interest": "oi", "sum_toptrader_long_short_ratio": "ls"}
    )


def attach(t, fetch):
    sym = t.symbol.iloc[0]
    times = [t.signal - pd.Timedelta(minutes=5) - i * STEP for i in range(4)]
    start = "2020-09-01" if sym == "BTCUSDT" else "2021-12-01"
    days = sorted(
        {day for x in times for day in x.dt.strftime("%Y-%m-%d") if day >= start}
    )
    with ThreadPoolExecutor(12) as pool:
        frames = list(pool.map(lambda day: archive((sym, day), fetch), days))
    print(sym, len(days), "missing days", sum(f is None for f in frames), flush=True)
    m = (
        pd.concat(frames).sort_index()
        if any(f is not None for f in frames)
        else pd.DataFrame(columns=["oi", "ls"], dtype=float)
    )
    m = m[~m.index.duplicated()]
    for i, stamp in enumerate(times):
        v = m.reindex(stamp)
        t[f"oi{i}"] = v.oi.where(v.oi > 0).values
        t[f"short{i}"] = 1 / (1 + v.ls.where(v.ls > 0).values)
    for col in ("oi", "short"):
        a = t[[f"{col}{i}" for i in range(4)]]
        t[col] = pd.Series(
            (np.diff(a.values, axis=1) < 0).all(axis=1), index=t.index, dtype="boolean"
        ).where(a.notna().all(axis=1))
    t["both"] = (t.oi & t.short).where(t.oi.notna() & t.short.notna())
    return t


def compare(t):
    rows = []
    for col in ["oi", "short", "both"]:
        yes, no = t[t[col]], t[~t[col]]
        y, n = int(yes.fake.sum()), int(no.fake.sum())
        p = fisher_exact([[y, len(yes) - y], [n, len(no) - n]], alternative="greater")[
            1
        ]
        rows.append(
            {
                "metric": col,
                "up": len(yes),
                "fake_up": y,
                "other": len(no),
                "fake_other": n,
                "missing": t[col].isna().sum(),
                "rate_up": yes.fake.mean(),
                "rate_other": no.fake.mean(),
                "diff": yes.fake.mean() - no.fake.mean(),
                "mean_up": yes.net.mean(),
                "mean_other": no.net.mean(),
                "p": p,
            }
        )
    result = pd.DataFrame(rows).sort_values("p")
    result["holm"] = (result.p * [3, 2, 1]).cummax().clip(upper=1)
    return result


def report(trades, stats):
    trades.to_csv(OUT / "trades.csv", index=False)
    pd.DataFrame(stats).to_csv(OUT / "performance.csv", index=False)
    groups, counts = [], []
    for version, frame in trades.groupby("version"):
        for sym in [*ALL, "alts"]:
            sub = (
                frame[frame.symbol != ALL[0]]
                if sym == "alts"
                else frame[frame.symbol == sym]
            )
            for branch in ["all", "A1", "A6"]:
                t = sub if branch == "all" else sub[sub.branch == branch]
                groups.append(
                    compare(t).assign(version=version, symbol=sym, branch=branch)
                )
                counts.append(
                    {
                        "symbol": sym,
                        "version": version,
                        "branch": branch,
                        "n": len(t),
                        "fake": t.fake.mean(),
                        "win": (t.net > 0).mean(),
                        "mean": t.net.mean(),
                        "distance": t.distance.median(),
                        "prev_high": t.prev_high.median(),
                        "above_high": (t.prev_high > 0).mean(),
                    }
                )
    pd.concat(groups).to_csv(OUT / "pressure.csv", index=False)
    pd.DataFrame(counts).to_csv(OUT / "signals.csv", index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Download missing daily metrics for signal windows",
    )
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    (OUT / "metrics").mkdir(parents=True, exist_ok=True)
    trades, stats = [], []
    for symbol in ALL:
        t, perf = replay(symbol)
        trades.append(attach(t, args.fetch))
        stats.extend(perf)
    report(pd.concat(trades, ignore_index=True), stats)
