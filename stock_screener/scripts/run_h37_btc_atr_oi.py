"""BTC-only FB2F. Run from stock_screener with PYTHONPATH=. .venv/bin/python scripts/run_h37_btc_atr_oi.py."""

import numpy as np
import pandas as pd

from scripts.run_h37_bottom_yearly import replay
from scripts.run_h37_fakeout import load_h4, prepare, run_trades, sharpe, simulate
from scripts.run_h37_short_pressure import ROOT, STEP, attach

START = pd.Timestamp("2020-09-02")
OUT = ROOT / "fb2f"


def filters(s):
    valid = s.oi.notna()
    atr = valid & (s.a6 | (s.distance >= 0.5))
    return {"base": valid, "atr": atr, "atr_oi": atr & ~s.oi.fillna(True)}


def payoff_stats(net):
    """Use net returns after costs, with break-even trades in the non-winning group."""
    win = net[net > 0].mean()
    loss = net[net <= 0].mean()
    return {
        "avg_win": win,
        "avg_loss": loss,
        "payoff": win / -loss if loss < 0 else np.nan,
        "breakeven_win": -loss / (win - loss) if win > 0 and loss <= 0 else np.nan,
    }


def main():
    h = load_h4("BTCUSDT").loc[:"2026-12-28 00:00"]
    d = prepare(h)
    pos = np.flatnonzero(d["flags"] & (h.index >= START))
    pos = pos[pos + 1 < len(h)]
    assert (h.index[pos] + STEP == h.index[pos + 1]).all()
    distance = (h.close - h.close.rolling(20).mean()) / d["atr"]
    signals = attach(
        pd.DataFrame(
            {
                "symbol": "BTCUSDT",
                "signal": h.index[pos + 1],
                "p": pos,
                "a6": d["a6"][pos],
                "distance": distance.values[pos],
            }
        ),
        False,
    )
    if not signals.oi.notna().any():
        raise ValueError("No valid BTC OI windows. Check D38/D43 caches.")
    signals = signals.assign(**filters(signals))
    OUT.mkdir(exist_ok=True)
    signals.to_csv(OUT / "signals.csv", index=False)
    rows, trades = [], []
    for variant in ("base", "atr", "atr_oi"):
        flags = np.zeros(len(h), dtype=bool)
        flags[signals.loc[signals[variant], "p"]] = True
        for exit_type in ("sma20", "fixed"):
            if exit_type == "sma20":
                t, curve = run_trades(dict(d, flags=flags), "E0")
                curve.index = h.index
                curve = curve.loc[START:]
            else:
                raw, curve, _ = replay(h, flags, d["a6"], START, h.index[-1] + STEP)
                curve.index = h.loc[START:].index
                curve = curve / 10000
                t = pd.DataFrame(
                    {
                        "p": h.index.get_indexer(raw.entry_time) - 1,
                        "net": raw.net,
                        "bars": (raw.days * 6).round().astype(int),
                    }
                )
            t["entry"] = h.index[t.p + 1]
            t["fake"] = (t.bars <= 12) & (t.net <= 0)
            t["sma_fake"] = [
                (res[1] - p <= 12 and res[0] <= 0)
                if (res := simulate(d, p + 1, "E0"))
                else np.nan
                for p in t.p
            ]
            t["variant"], t["exit"] = variant, exit_type
            trades.append(t)
            rows.append(
                {
                    "variant": variant,
                    "exit": exit_type,
                    "n": len(t),
                    "wins": (t.net > 0).sum(),
                    "win": (t.net > 0).mean(),
                    "fake_n": t.fake.sum(),
                    "fake": t.fake.mean(),
                    "sma_fake": t.sma_fake.mean(),
                    "mean": t.net.mean(),
                    **payoff_stats(t.net),
                    "total": curve.iloc[-1] - 1,
                    "maxdd": (curve / curve.cummax() - 1).min(),
                    "sharpe": sharpe(curve),
                }
            )
    pd.concat(trades).to_csv(OUT / "trades.csv", index=False)
    report = pd.DataFrame(rows)
    report.to_csv(OUT / "summary.csv", index=False)
    print(report.round(4).to_string(index=False))


if __name__ == "__main__":
    main()
