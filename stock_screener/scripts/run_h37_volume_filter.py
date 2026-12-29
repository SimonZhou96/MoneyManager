"""FB2Q. Replay every eligible BTC signal with and without the A1 volume gate."""

import numpy as np
import pandas as pd
from scripts.audit_h37_volume_slot import DOC, attach_volume
from scripts.run_h37_btc_atr_oi import START, filters, payoff_stats
from scripts.run_h37_fakeout import load_h4, prepare, run_trades, sharpe


def main():
    h = load_h4("BTCUSDT").loc[:"2026-12-28 00:00"]
    data = prepare(h)
    signals = pd.read_csv(DOC / "signals.csv")
    positions = np.flatnonzero(data["flags"] & (h.index >= START))
    np.testing.assert_array_equal(positions[positions + 1 < len(h)], signals.p)
    np.testing.assert_array_equal(data["a6"][signals.p], signals.a6)
    assert (h.index[signals.p + 1] == pd.to_datetime(signals.signal)).all()
    np.testing.assert_array_equal(filters(signals)["atr_oi"], signals.atr_oi)
    eligible = attach_volume(h, signals[signals.atr_oi].copy()).set_index("p")
    assert np.isfinite(eligible.ratio_30d).all()
    selected = eligible[eligible.a6 | (eligible.ratio_30d >= 1)]
    reports, runs = [], {}
    for name, candidates in [("baseline", eligible), ("a1_volume", selected)]:
        flags = np.zeros(len(h), dtype=bool)
        flags[candidates.index] = True
        trades, curve = run_trades(dict(data, flags=flags), "E0")
        curve.index = h.index
        curve = curve.loc[START:]
        trades["fake"] = (trades.bars <= 12) & (trades.net <= 0)
        runs[name] = trades.set_index("p")
        reports.append(
            {
                "variant": name,
                "signals": len(candidates),
                "n": len(trades),
                "wins": (trades.net > 0).sum(),
                "win": (trades.net > 0).mean(),
                "fake_n": trades.fake.sum(),
                "fake": trades.fake.mean(),
                "mean": trades.net.mean(),
                **payoff_stats(trades.net),
                "total": curve.iloc[-1] - 1,
                "maxdd": (curve / curve.cummax() - 1).min(),
                "sharpe": sharpe(curve),
            }
        )
        np.testing.assert_allclose((1 + trades.net).prod(), curve.iloc[-1])
    report = pd.DataFrame(reports)
    query = "variant=='atr_oi' and exit=='sma20'"
    ref = pd.read_csv(DOC / "trades.csv").query(query)
    np.testing.assert_array_equal(runs["baseline"].index, ref.p)
    np.testing.assert_allclose(runs["baseline"].net, ref.net, atol=1e-12, rtol=0)
    summary = pd.read_csv(DOC / "summary.csv").query(query)
    for key in report.columns[2:]:
        np.testing.assert_allclose(
            report[key].iloc[0], summary[key].iloc[0], atol=1e-12, rtol=0
        )
    detail = eligible[
        ["signal", "a6", "signal_bjt", "volume_btc", "mean_30d_btc", "ratio_30d"]
    ].copy()
    detail["passes"] = detail.index.isin(selected.index)
    for name, trades in runs.items():
        detail = detail.join(trades.add_prefix(name + "_"))
    print(report.round(6).to_string(index=False))
    print(pd.crosstab(detail.baseline_net.notna(), detail.a1_volume_net.notna()))
    detail.to_csv(DOC / "volume-filter-signals.csv")
    report.to_csv(DOC / "volume-filter-summary.csv", index=False)


if __name__ == "__main__":
    main()
