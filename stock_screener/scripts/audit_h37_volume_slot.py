"""FB2P: BTC spot volume around confirmed entries. Run from stock_screener."""

from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import mannwhitneyu
from scripts.run_h37_regime import load

DOC = Path(__file__).resolve().parents[2] / "docs/h37-fb2f"


def attach_volume(h, t):
    times = h.index[t.p]
    history = np.column_stack(
        [
            h.volume.reindex(times - pd.Timedelta(days=day)).to_numpy()
            for day in range(1, 31)
        ]
    )
    if not np.isfinite(history).all() or (history.mean(axis=1) <= 0).any():
        raise ValueError("Missing same-slot history or nonpositive 30-day mean")
    for p, volumes in zip(t.p, history, strict=True):
        np.testing.assert_array_equal(
            volumes, h.volume.iloc[p - 180 : p : 6].to_numpy()[::-1]
        )
    t["signal_bjt"] = times.tz_localize("UTC").tz_convert("Asia/Shanghai")
    t["volume_btc"] = h.volume.iloc[t.p].to_numpy()
    t["mean_30d_btc"] = history.mean(axis=1)
    t["ratio_30d"] = t.volume_btc / t.mean_30d_btc
    return t


def main():
    h = load("4h")
    t = (
        pd.read_csv(DOC / "trades.csv")
        .query("variant=='atr_oi' and exit=='sma20'")
        .copy()
    )
    signals = pd.read_csv(DOC / "signals.csv").set_index("p")
    assert (h.index[t.p + 1] == pd.to_datetime(t.entry)).all()
    assert (
        t.fake.equals((t.bars <= 12) & (t.net <= 0))
        and t.fake.sum() == 13
        and len(t) == 39
    )
    t["branch"] = np.where(signals.loc[t.p, "a6"], "A6", "A1")
    attach_volume(h, t)
    assert np.isfinite(t.ratio_30d).all() and t.ratio_30d.is_unique
    rows = []
    for scope, group in [("all", t), *t.groupby("branch")]:
        fake = group.loc[group.fake, "ratio_30d"]
        other = group.loc[~group.fake, "ratio_30d"]
        p_value = mannwhitneyu(
            fake, other, alternative="two-sided", method="exact"
        ).pvalue
        for band, trades in group.groupby(group.ratio_30d >= 1):
            rows.append(
                {
                    "scope": scope,
                    "band": ">=1" if band else "<1",
                    "count": len(trades),
                    "fake_count": trades.fake.sum(),
                    "fake_rate": trades.fake.mean(),
                    "wins": (trades.net > 0).sum(),
                    "win_rate": (trades.net > 0).mean(),
                    "mean_net": trades.net.mean(),
                    "scope_fake_median": fake.median(),
                    "scope_other_median": other.median(),
                    "scope_p": p_value,
                }
            )
    stats = pd.DataFrame(rows)
    print(stats.round(5).to_string(index=False))
    print(t[t.fake].tail(2).to_string(index=False))
    t.to_csv(DOC / "volume-slot-trades.csv", index=False)
    stats.to_csv(DOC / "volume-slot-stats.csv", index=False)


if __name__ == "__main__":
    main()
