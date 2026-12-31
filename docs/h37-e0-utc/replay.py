"""Reproduce two archived H37 exits only. Run from the repository root with PYTHONPATH=stock_screener."""
import argparse
import csv
from hashlib import sha256
import io
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.run_h37_fakeout import COST, prepare, run_trades

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "stock_screener/data/research/archives/H37/reg_ext_20261231/raw/4h.csv"
BASELINE = ROOT / "docs/h37-healthcheck/trades_baseline.csv"
D40_HASH = "0cc55522eb9bae4a8b15de7f1a76aaaee40851c16b6c606e8509305ac4768569"
EXT_HASH = "4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983"
TRADES_HASH = "1d9023ed10f5e705fae502f4c796a96edc2594e85dc8b8b143f75b991c8ad97a"
CASES = {
    "cross_utc_day": "2026-12-21T20:00:00+00:00",
    "same_utc_day": "2026-11-14T20:00:00+00:00",
}


def build_evidence():
    archive = DATA.read_bytes()
    prefix = b"".join(archive.splitlines(keepends=True)[:20505])
    baseline = BASELINE.read_bytes()
    assert sha256(archive).hexdigest() == EXT_HASH
    assert sha256(prefix).hexdigest() == D40_HASH
    assert sha256(baseline).hexdigest() == TRADES_HASH
    data = pd.read_csv(io.BytesIO(prefix))
    data.index = pd.to_datetime(data.open_time, unit="ms", utc=True)
    cases = {row["entry_time"]: row for row in csv.DictReader(io.StringIO(baseline.decode()))}
    frames = []
    for case, entry_time in CASES.items():
        row = cases[entry_time]
        signal, trigger = int(row["p"]), int(row["q"])
        settled = trigger + 1
        # Compute original features only over a local window of historical rows.
        start = signal - 350
        life = data.iloc[start:settled + 1]
        prepared = prepare(life)
        assert prepared["flags"][signal - start] and prepared["ma"][trigger - start]
        assert bool(prepared["a6"][signal - start]) == (row["kind"] == "A6")
        prepared["flags"][:] = False
        prepared["flags"][signal - start] = True
        trades, path = run_trades(prepared, "E0")
        assert len(trades) == 1
        trade = trades.iloc[0]
        assert trade.p == signal - start and trade.bars == trigger - signal
        np.testing.assert_allclose(trade.net, float(row["net"]), rtol=0, atol=1e-12)
        assert data.index[settled].isoformat() == row["exit_time"]
        assert life.open.iloc[signal + 1 - start] == float(row["entry_price"])
        assert life.open.iloc[-1] == float(row["exit_price"])

        # Evidence starts at the preceding UTC day so every emitted day has
        # its last candle. It ends at the last available D40 candle or the
        # liquidation day's final candle, whichever comes first.
        visible_from = (data.index[signal].normalize() - pd.Timedelta(days=1))
        exit_day_end = data.index[settled].normalize() + pd.Timedelta(days=1)
        visible = data.loc[(data.index >= visible_from) & (data.index < exit_day_end)]
        eq = pd.Series(path.to_numpy(), index=life.index).reindex(visible.index).ffill()
        result = pd.DataFrame({
            "case": case, "utc_bar_open": visible.index,
            "utc_bar_close": pd.to_datetime(visible.close_time, unit="ms", utc=True),
            "bar_open_price": visible.open, "bar_close_price": visible.close,
            "entry_cost_on_fill": np.where(visible.index == data.index[signal + 1], COST / 2, 0),
            "exit_cost_on_fill": np.where(visible.index == data.index[settled], COST / 2, 0),
            "old_exit_cost_in_nav": np.where(visible.index == data.index[trigger], COST / 2, 0),
            "new_exit_cost_in_nav": np.where(visible.index == data.index[settled], COST / 2, 0),
            "actual_engine_nav": eq,
        })
        result["event"] = ""
        for location, event in [(signal, "entry_signal"), (signal + 1, "entry_fill"),
                                (trigger, "exit_signal"), (settled, "exit_fill")]:
            result.loc[data.index[location], "event"] = event
        settled_nav = 1 + trade.net
        closing_nav = data.close.iloc[trigger] / float(row["entry_price"]) - COST / 2
        # Both versions differ only on the sell-signal bar in these fixtures.
        result["old_nav"] = eq
        result["new_nav"] = eq
        result.loc[data.index[trigger], "old_nav"] = settled_nav
        result.loc[data.index[trigger], "new_nav"] = closing_nav
        frames.append(result)
    return pd.concat(frames)


def save_version(bars, version, output):
    table = bars[["case", "utc_bar_open", "utc_bar_close", "bar_open_price", "bar_close_price",
                  "event", "entry_cost_on_fill", "exit_cost_on_fill", f"{version}_exit_cost_in_nav",
                  f"{version}_nav"]].rename(columns={
                      f"{version}_exit_cost_in_nav": "exit_cost_reflected_in_nav",
                      f"{version}_nav": "nav",
                  })
    daily = table.assign(utc_day=table.utc_bar_open.dt.date).groupby(
        ["case", "utc_day"], sort=False, as_index=False
    ).last()[["case", "utc_day", "utc_bar_open", "utc_bar_close", "nav"]]
    daily["complete_utc_day"] = daily.utc_bar_close.dt.strftime("%H:%M:%S.%f") == "23:59:59.999000"
    table.to_csv(output / f"{version}_bars.csv", index=False, float_format="%.15g")
    daily.to_csv(output / f"{version}_daily.csv", index=False, float_format="%.15g")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for CSVs")
    parser.add_argument("--capture-original", action="store_true", help="Verify the pre-fix engine instead")
    args = parser.parse_args()
    bars = build_evidence()
    verify = "old" if args.capture_original else "new"
    np.testing.assert_allclose(bars.actual_engine_nav, bars[f"{verify}_nav"], rtol=0, atol=1e-12)
    args.output.mkdir()
    save_version(bars, "old", args.output)
    if not args.capture_original:
        save_version(bars, "new", args.output)


if __name__ == "__main__":
    main()
