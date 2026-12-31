"""Compare pre-fix and corrected H37 E0 on the frozen BTCUSDT archives."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import platform
import subprocess
from types import ModuleType

import numpy as np
import pandas as pd

from scripts import run_h37_fakeout as current
from scripts import run_h37_live_healthcheck as healthcheck

ROOT = Path.cwd()
ARCHIVE = "stock_screener/data/research/archives/H37/reg_ext_20261231/raw/4h.csv"
BASELINE = "docs/h37-healthcheck/trades_baseline.csv"
W_TRADES = "docs/h37-winrate/walkforward_oos_trades.csv"
W_SUMMARY = "docs/h37-winrate/summary.json"
HC_SUMMARY = "docs/h37-healthcheck/summary.json"
HC_NAV = "docs/h37-healthcheck/nav_daily.csv"
HC_METRICS = "docs/h37-healthcheck/benchmark_summary.csv"
FIXED_SUMMARY = "docs/h37-buyflow/ret20_recheck.csv"
CODE = "stock_screener/scripts/run_h37_fakeout.py"
OLD_COMMIT = "bf5363bfac03af443f882771eb970a6789241c77"
OLD_SHA = "55794d91a0660066af057d244422b4b51881323322216e923e7ef26c838a745a"
D40_SHA = "0cc55522eb9bae4a8b15de7f1a76aaaee40851c16b6c606e8509305ac4768569"
SOURCE_SHAS = {
    ARCHIVE: "4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983",
    BASELINE: "1d9023ed10f5e705fae502f4c796a96edc2594e85dc8b8b143f75b991c8ad97a",
    W_TRADES: "e8799bbf56f57023222070b42b690966c9360327219df95b63f7b4c78ca05a9a",
}
START_2022 = pd.Timestamp("2022-01-01", tz="UTC")
ATOL = 1e-12


def digest(contents):
    return hashlib.sha256(contents).hexdigest()


def close_enough(actual, expected):
    np.testing.assert_allclose(actual, expected, atol=ATOL, rtol=0)


def get_inputs():
    raw = {name: (ROOT / name).read_bytes() for name in
           (ARCHIVE, BASELINE, W_TRADES, W_SUMMARY, HC_SUMMARY, HC_NAV, HC_METRICS, FIXED_SUMMARY)}
    for name, expected in SOURCE_SHAS.items():
        assert digest(raw[name]) == expected, name
    prefix = b"".join(raw[ARCHIVE].splitlines(keepends=True)[:20505])
    assert digest(prefix) == D40_SHA
    old_source = subprocess.check_output(["git", "show", f"{OLD_COMMIT}:{CODE}"], cwd=ROOT)
    assert digest(old_source) == OLD_SHA
    old = ModuleType("h37_e0_frozen_original")
    exec(compile(old_source, f"{OLD_COMMIT}:{CODE}", "exec"), old.__dict__)
    assert old.COST == current.COST == healthcheck.COST == 0.0026
    h = pd.read_csv(io.BytesIO(raw[ARCHIVE]))
    h.index = pd.to_datetime(h.open_time, unit="ms", utc=True)
    h["close_ts"] = pd.to_datetime(h.close_time, unit="ms", utc=True)
    assert len(h) == 20522 and h.index.is_unique and h.index.is_monotonic_increasing
    assert h.index[20503] == pd.Timestamp("2026-12-28", tz="UTC")
    assert h.index[-1] == pd.Timestamp("2026-12-31", tz="UTC")
    return old, h, raw


def reconcile_trades(old, data, h, old_trades, new_trades, archive):
    pd.testing.assert_frame_equal(old_trades, new_trades, check_exact=True)
    benchmark = archive.set_index("p").loc[old_trades.p]
    rows = []
    for trade, reference in zip(old_trades.itertuples(index=False), benchmark.itertuples()):
        p, b, q = trade.p, trade.p + 1, trade.p + trade.bars
        entry = h.open.iat[b]
        old_net, old_q = old.simulate(data, b, "E0")
        was_stop = data["l"][old_q] <= entry * (1 - old.SL)
        old_fill_bar = old_q if was_stop else old_q + 1
        new_net, new_q, new_fill_bar = current._simulate_exit(data, b, "E0")
        new_stop = new_q == new_fill_bar
        assert old_q == new_q == q == reference.q and b == reference.b
        assert old_fill_bar == new_fill_bar and was_stop == new_stop
        close_enough([old_net, new_net], [trade.net, reference.net])
        old_fill = entry * (1 - old.SL) if was_stop else h.open.iat[old_fill_bar]
        new_fill = entry * (1 - current.SL) if new_stop else h.open.iat[new_fill_bar]
        close_enough([entry, old_fill, new_fill], [reference.entry_price, reference.exit_price, reference.exit_price])
        close_enough([old_net, new_net], [old_fill / entry - 1 - old.COST, new_fill / entry - 1 - current.COST])
        old_time = h.close_ts.iat[old_q] if was_stop else h.index[old_fill_bar]
        new_time = h.close_ts.iat[new_q] if new_stop else h.index[new_fill_bar]
        assert old_time == new_time == reference.exit_time and h.index[b] == reference.entry_time
        kind = "A6" if data["a6"][p] else "A1"
        assert kind == reference.kind and reference.closed
        rows.append({
            "signal_p": p, "kind": kind, "entry_signal_open_utc": h.index[p],
            "entry_fill_utc": h.index[b], "entry_price_usdt": entry,
            "exit_trigger_open_utc": h.index[q],
            "old_exit_fill_utc": old_time, "new_exit_fill_utc": new_time,
            "exit_reason": "stop" if was_stop else "SMA20_next_open",
            "stop_timestamp_is_proxy": was_stop,
            "old_exit_price_usdt": old_fill, "new_exit_price_usdt": new_fill,
            "fee_per_side_bp": 10, "slippage_per_side_bp": 3,
            "old_round_trip_cost_fraction": old.COST, "new_round_trip_cost_fraction": current.COST,
            "old_net_return": old_net, "new_net_return": new_net, "archived_net_return": reference.net,
            "crosses_utc_day_at_exit": h.index[q].normalize() != h.index[new_fill_bar].normalize(),
        })
    return pd.DataFrame(rows)


def series_stats(marks, daily):
    r = daily.pct_change().dropna()
    bar_dd = marks / marks.cummax() - 1
    day_dd = daily / daily.cummax() - 1
    return {
        "cumulative_return": marks.iloc[-1] / marks.iloc[0] - 1,
        "daily_sharpe_365": r.mean() / r.std() * np.sqrt(365),
        "max_drawdown_4h": bar_dd.min(), "trough_4h_open_utc": bar_dd.idxmin(),
        "max_drawdown_daily": day_dd.min(), "trough_daily_utc": day_dd.idxmin(),
    }


def replay(old, h, prepared, flags, start, archived_trades):
    data = dict(prepared, flags=flags)
    old_trades, old_path = old.run_trades(data, "E0")
    new_trades, new_path = current.run_trades(data, "E0")
    trades = reconcile_trades(old, data, h, old_trades, new_trades, archived_trades)
    close_enough(old_path.iloc[-1], (1 + trades.old_net_return).prod())
    close_enough(new_path.iloc[-1], old_path.iloc[-1])
    assert trades.entry_fill_utc.min() >= start

    marks = pd.DataFrame({"old_nav": old_path.to_numpy(), "new_nav": new_path.to_numpy()}, index=h.index)
    marks = marks.loc[start:].copy()
    assert np.equal(marks.iloc[0].to_numpy(), [1, 1]).all()
    marks["delta_nav"] = marks.new_nav - marks.old_nav
    marks["changed"] = marks.delta_nav.abs() > ATOL
    changes = marks.loc[marks.changed].join(
        trades.loc[trades.exit_reason == "SMA20_next_open"].set_index("exit_trigger_open_utc"),
        how="left", validate="one_to_one",
    )
    assert changes.signal_p.notna().all()
    changes["utc_close"] = h.close_ts.loc[changes.index]
    assert len(changes) <= (trades.exit_reason == "SMA20_next_open").sum()

    obs = marks.assign(last_observed_open_utc=marks.index, last_observed_close_utc=h.close_ts)
    daily = obs.resample("D").last().dropna(subset=["old_nav", "new_nav"])
    last_mark_changed = daily.pop("changed").astype(bool)
    daily["bars_observed"] = marks.old_nav.resample("D").count().reindex(daily.index)
    daily["complete_utc_day"] = daily.bars_observed.eq(6) & daily.last_observed_close_utc.dt.strftime(
        "%H:%M:%S.%f").eq("23:59:59.999000")
    daily[["old_day_return", "new_day_return"]] = daily[["old_nav", "new_nav"]].pct_change()
    daily["delta_day_return"] = daily.new_day_return - daily.old_day_return
    changed_return = daily.delta_day_return.abs() > ATOL
    daily["affected_by"] = np.select(
        [last_mark_changed, changed_return, marks.changed.resample("D").max().reindex(daily.index).fillna(False)],
        ["cross_utc_exit_signal", "prior_day_denominator", "intraday_marks_only"],
        default="none",
    )
    cross = changes.loc[changes.crosses_utc_day_at_exit]
    altered_day_opens = pd.DatetimeIndex(daily.loc[last_mark_changed, "last_observed_open_utc"])
    assert altered_day_opens.isin(cross.index).all()
    # A same-day correction may change an intraday mark but not the day close.
    assert not daily.loc[daily.affected_by == "intraday_marks_only", "delta_nav"].abs().gt(ATOL).any()

    stats = {version: series_stats(marks[f"{version}_nav"], daily[f"{version}_nav"])
             for version in ("old", "new")}
    summary = {
        "trades": len(trades), "wins": int((trades.old_net_return > 0).sum()),
        "sma20_exits": int((trades.exit_reason == "SMA20_next_open").sum()),
        "stop_exits": int((trades.exit_reason == "stop").sum()),
        "sma20_exits_crossing_utc_day": int(trades.crosses_utc_day_at_exit.sum()),
        "changed_4h_marks": len(changes), "changed_utc_day_end_nav": int(last_mark_changed.sum()),
        "changed_utc_day_returns": int(changed_return.sum()),
        "days_with_only_intraday_mark_change": int((daily.affected_by == "intraday_marks_only").sum()),
        "max_abs_nav_delta": changes.delta_nav.abs().max(),
        "max_abs_day_end_nav_delta": daily.delta_nav.abs().max(),
        "start_utc": start, "last_observed_close_utc": h.close_ts.iloc[-1],
    }
    return stats, summary, trades, changes, daily, marks


def check_published(actual, row, *, cumulative_key, dd_key, day_dd=False):
    comparisons = {"cumulative_return": cumulative_key, "daily_sharpe_365": "sharpe",
                   "max_drawdown_daily" if day_dd else "max_drawdown_4h": dd_key}
    for key, published in comparisons.items():
        close_enough(actual[key], row[published])


def export(output):
    old, extended, raw = get_inputs()
    d40 = extended.iloc[:20504]
    d40_prep = current.prepare(d40)
    ext_prep = current.prepare(extended)
    for h, prep in ((d40, d40_prep), (extended, ext_prep)):
        original_prep = old.prepare(h)
        for key in ("flags", "ma", "a6"):
            np.testing.assert_array_equal(prep[key], original_prep[key])
    archive = pd.read_csv(io.BytesIO(raw[BASELINE]))
    archive["entry_time"] = pd.to_datetime(archive.entry_time, utc=True, format="ISO8601")
    archive["exit_time"] = pd.to_datetime(archive.exit_time, utc=True, format="ISO8601")
    w_folds = pd.read_csv(io.BytesIO(raw[W_TRADES]))
    w = json.loads(raw[W_SUMMARY])
    hc = json.loads(raw[HC_SUMMARY])["reproduction"]
    fixed = pd.read_csv(io.BytesIO(raw[FIXED_SUMMARY])).set_index("scope")
    d40_seg_flags = np.isin(np.arange(len(d40)), archive.loc[archive.entry_time >= START_2022, "p"])
    w_flags = np.isin(np.arange(len(d40)), w_folds.p)
    ret20 = (d40.close / d40.close.shift(20) - 1) * 100
    fixed_flags = d40_prep["flags"] & (ret20 < 15).to_numpy()
    full = d40.index[300]
    cases = [
        ("d40_full_baseline", d40, d40_prep, d40_prep["flags"], full, w["baseline"], "compound", 103),
        ("d40_2022_26_baseline", d40, d40_prep, d40_seg_flags, START_2022, w["walkforward"]["baseline"], "compound", 52),
        ("d40_2022_26_w_frozen_selection", d40, d40_prep, w_flags, START_2022, w["walkforward"]["filtered"], "compound", 37),
        ("d40_full_fixed_ret20", d40, d40_prep, fixed_flags, full, fixed.loc["full"], "account_return", 96),
        ("d40_2022_26_fixed_ret20", d40, d40_prep, fixed_flags & (d40.index >= START_2022), START_2022,
         fixed.loc["2022_2026"], "account_return", 51),
        ("healthcheck_d40_ext_baseline", extended, ext_prep, ext_prep["flags"], full,
         hc["extended_existing_convention"], "account_return", 103),
    ]
    metrics, impacts, trade_tables, mark_tables, daily_tables = [], [], [], [], []
    for scope, h, prep, flags, start, published, cumulative_key, expected_n in cases:
        stats, impact, trades, changes, daily, marks = replay(old, h, prep, flags, start, archive)
        assert len(trades) == expected_n, scope
        check_published(stats["old"], published, cumulative_key=cumulative_key, dd_key="max_drawdown")
        if scope == "d40_2022_26_w_frozen_selection":
            np.testing.assert_array_equal(trades.signal_p, w_folds.p)
            close_enough(trades.old_net_return, w_folds.net)
        if scope == "healthcheck_d40_ext_baseline":
            hc_trades, hc_marks = healthcheck.replay(h, healthcheck.build_entries(h))
            np.testing.assert_array_equal(hc_trades.p, trades.signal_p)
            close_enough(hc_marks.loc[start:], marks.old_nav)
            archived_nav = pd.read_csv(io.BytesIO(raw[HC_NAV]))
            published_daily = pd.read_csv(io.BytesIO(raw[HC_METRICS])).set_index("series").loc["H37-LIVE"]
            for version in ("old", "new"):
                # Healthcheck's UTC day-end series adds one start anchor and
                # labels partial day-end observations at the nominal day end.
                anchored_values = np.r_[marks[f"{version}_nav"].iloc[0], daily[f"{version}_nav"].to_numpy()]
                anchored = pd.Series(anchored_values, index=pd.DatetimeIndex(
                    [start, *(daily.index + pd.Timedelta(days=1, milliseconds=-1))]))
                anchored_stats = series_stats(marks[f"{version}_nav"], anchored)
                metrics.append({"scope": scope, "method": "healthcheck_daily_with_start_anchor",
                                "version": version, **anchored_stats})
                if version == "old":
                    close_enough(anchored, archived_nav["H37-LIVE"])
                    check_published(anchored_stats, published_daily, cumulative_key="cumulative_return",
                                    dd_key="max_drawdown", day_dd=True)
                daily[f"{version}_return_with_start_anchor"] = anchored.pct_change().iloc[1:].to_numpy()
        for version, row in stats.items():
            metrics.append({"scope": scope, "method": "utc_daily_no_start_anchor",
                            "version": version, **row})
        impacts.append({"scope": scope, **impact})
        trade_tables.append(trades.assign(scope=scope))
        mark_tables.append(changes.rename_axis("utc_bar_open").reset_index().assign(scope=scope))
        daily_tables.append(daily.rename_axis("utc_day").reset_index().assign(scope=scope))

    output.mkdir()
    for name, table in [
        ("metrics", pd.DataFrame(metrics)), ("impact", pd.DataFrame(impacts)),
        ("trades", pd.concat(trade_tables, ignore_index=True)),
        ("changed_bars", pd.concat(mark_tables, ignore_index=True)),
        ("daily", pd.concat(daily_tables, ignore_index=True)),
    ]:
        table.to_csv(output / f"{name}.csv", index=False, float_format="%.16g")
    manifest = {
        "python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__,
        "old_git_commit": OLD_COMMIT, "old_source_sha256": OLD_SHA, "d40_prefix_sha256": D40_SHA,
        "market_rows_d40": len(d40), "market_rows_extended": len(extended),
        "first_open_utc": extended.index[0].isoformat(), "first_performance_open_utc": full.isoformat(),
        "d40_last_open_utc": d40.index[-1].isoformat(), "d40_last_close_utc": d40.close_ts.iloc[-1].isoformat(),
        "ext_last_open_utc": extended.index[-1].isoformat(), "ext_last_close_utc": extended.close_ts.iloc[-1].isoformat(),
        "input_sha256": {name: digest(content) for name, content in raw.items()},
        "source_sha256": {name: digest((ROOT / name).read_bytes()) for name in (
            CODE, "stock_screener/scripts/run_h37_bottom.py", "stock_screener/scripts/run_h37_regime.py",
            "stock_screener/scripts/run_h37_live_healthcheck.py", "stock_screener/scripts/run_h37_ma_exit.py",
            "stock_screener/scripts/run_h37_bear.py",
        )},
        "numerical_tolerance_absolute": ATOL,
        "frozen_fee_bp_per_side": 10, "frozen_slippage_bp_per_side": 3,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print("Six replay scopes reconciled to their old archives and each corrected trade.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="A new directory for evidence files")
    export(parser.parse_args().output)
