"""Replay just the three locked P1 cohorts. All times are UTC."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import socket
import sys

LOCK = "docs/h37-p1-fold-lock/manifest.json"
LOCK_SHA = "cd7c822b3f711342be69ca00be870be06f82f44d46dd24e2813098b6b50b29ae"
OLD = "docs/h37-e0-full/"
COMPARISONS = {
    OLD + "daily.csv": "658925fdb16425f01924d8e07aa1a57c6f4bea362ad27d78a3f10cef072fcf08",
    OLD + "changed_bars.csv": "48057c0d65bb29a77eef97ced8e8bd5bcdcd1da44588a93f9eb430ca345f688e",
}
COHORTS = {
    "baseline": "test_baseline_p",
    "w_frozen_selection": "test_w_kept_p",
    "fixed_ret20": "test_fixed20_kept_p",
}
ATOL = 1e-12


def read_verified(path, expected):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch: {path}")
    return raw


def input_hashes(root):
    lock = json.loads(read_verified(root / LOCK, LOCK_SHA))
    hashes = {LOCK: LOCK_SHA, **COMPARISONS}
    hashes.update({v["path"]: v["sha256"] for v in lock["inputs"].values()})
    hashes.update(lock["reference_only_source_sha256"])
    hashes.update(lock["static_e0_python_import_closure_sha256"])
    version = lock["e0_version"]
    assert hashes[version["corrected_path"]] == version["corrected_sha256"]
    return lock, hashes


def stage_inputs(root, stage):
    _, hashes = input_hashes(root)
    for name in hashes:
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, path)


def probe(stage):
    try:
        (stage.parent / "outside").read_bytes()
    except PermissionError:
        pass
    else:
        raise AssertionError("outside read allowed")
    try:
        (stage.parent / "outside-write").write_text("probe")
    except PermissionError:
        pass
    else:
        raise AssertionError("outside write allowed")
    with socket.socket() as client:
        try:
            client.bind(("127.0.0.1", 0))
        except PermissionError:
            pass
        else:
            raise AssertionError("network bind allowed")
    assert Path.home() == stage / "home"
    return {"outside_read_denied": True, "outside_write_denied": True, "loopback_bind_denied": True}


def replay(stage, out):
    isolation = probe(stage)
    lock, hashes = input_hashes(stage)
    inputs = {name: read_verified(stage / name, sha) for name, sha in hashes.items()}
    import numpy as np
    import pandas as pd

    versions = {"python": sys.version.split()[0], "numpy": np.__version__, "pandas": pd.__version__}
    assert versions == lock["e0_version"]["previous_replay_environment"]
    sys.path.insert(0, str(stage / "stock_screener"))
    from scripts import run_h37_fakeout as e0

    def near(actual, expected):
        np.testing.assert_allclose(actual, expected, rtol=0, atol=ATOL)

    def utc(values):
        return pd.to_datetime(values, utc=True, format="mixed")

    def csv(name):
        return pd.read_csv(io.BytesIO(inputs[name]), float_precision="round_trip")

    snap = lock["historical_d40"]
    raw = inputs[snap["container"]].splitlines(keepends=True)
    assert len(raw) == 1 + snap["opening_bars"] + snap["exclude_appended_bars"]
    prefix = b"".join(raw[: 1 + snap["opening_bars"]])
    assert hashlib.sha256(prefix).hexdigest() == snap["d40_prefix_sha256"]
    h = pd.read_csv(io.BytesIO(prefix))
    h.index = pd.to_datetime(h.open_time, unit="ms", utc=True)
    h["close_ts"] = pd.to_datetime(h.close_time, unit="ms", utc=True)
    step = pd.Timedelta(hours=4)
    for actual, key in [
        (h.index[0], "first_open_utc"),
        (h.index[snap["warmup_bars"]], "first_performance_open_utc"),
        (h.index[snap["warmup_bars"] - 1], "last_warmup_open_utc"),
        (h.close_ts.iloc[snap["warmup_bars"] - 1], "last_warmup_close_utc"),
        (h.index[-1], "d40_last_open_utc"),
        (h.close_ts.iloc[-1], "d40_last_close_utc"),
    ]:
        assert actual == pd.Timestamp(snap[key])
    assert h.index.is_unique and h.index.is_monotonic_increasing
    short_bars = h.close_ts.ne(h.index + step - pd.Timedelta(milliseconds=1))
    assert (h.index[-1] - h.index[0]) / step + 1 - len(h) == 16
    folds = lock["folds"]
    start = pd.Timestamp(folds[0]["test_start_utc"])
    end = pd.Timestamp(folds[-1]["test_end_exclusive_utc"])
    assert not short_bars.loc[start:].any()
    assert h.index[h.index >= start].equals(pd.date_range(start, end, freq=step, inclusive="left"))
    assert all(a["test_end_exclusive_utc"] == b["test_start_utc"] for a, b in zip(folds, folds[1:]))
    prepared = e0.prepare(h)
    version = lock["e0_version"]
    fee, slippage = version["unmodified_fee_bp_per_side"], version["unmodified_slippage_bp_per_side"]
    near(e0.COST, 2 * (fee + slippage) / 10000)

    archived_trades = csv(OLD + "trades.csv")
    archived_days = csv(OLD + "daily.csv")
    archived_changes = csv(OLD + "changed_bars.csv")
    archived_metrics = csv(OLD + "metrics.csv")
    health = csv("docs/h37-healthcheck/trades_baseline.csv").set_index("p")
    w_folds = csv("docs/h37-winrate/walkforward.csv").set_index("test_year")
    w_trades = csv("docs/h37-winrate/walkforward_oos_trades.csv").set_index("p")
    assert set(w_trades.index) == {p for f in folds for p in f[COHORTS["w_frozen_selection"]]}
    for f in folds:
        assert f["archived_w_selected_rule_label"] == w_folds.loc[f["test_year"], "selected_rule"]
        assert [p for p in f[COHORTS["baseline"]] if p not in lock["fixed20"]["removed_p"]] == f[COHORTS["fixed_ret20"]]

    exports = {k: [] for k in ("trades", "daily", "changed_bars", "metrics")}
    for cohort, key in COHORTS.items():
        scope = "d40_2022_26_" + cohort
        planned = [p for f in folds for p in f[key]]
        assert sorted(set(planned)) == planned and prepared["flags"][planned].all()
        data = dict(prepared, flags=np.isin(np.arange(len(h)), planned))
        actual, nav = e0.run_trades(data, "E0")
        assert actual.p.tolist() == planned
        expected = archived_trades.loc[archived_trades.scope == scope].set_index("signal_p")
        assert expected.index.tolist() == planned
        records = []
        for trade in actual.itertuples(index=False):
            p = trade.p
            old = expected.loc[p]
            ref = health.loc[p]
            entry_bar = p + 1
            net, trigger, fill = e0._simulate_exit(data, entry_bar, "E0")
            entry_time, entry_price = h.index[entry_bar], h.open.iat[entry_bar]
            stop = trigger == fill
            exit_time = h.close_ts.iat[fill] if stop else h.index[fill]
            exit_price = entry_price * (1 - e0.SL) if stop else h.open.iat[fill]
            cross_day = h.index[trigger].date() != h.index[fill].date()
            kind = "A6" if data["a6"][p] else "A1"
            assert ref.closed and entry_bar == ref.b and trigger == ref.q == p + trade.bars
            assert h.index[p] == utc(old.entry_signal_open_utc)
            assert entry_time == utc(old.entry_fill_utc) == utc(ref.entry_time)
            assert h.index[trigger] == utc(old.exit_trigger_open_utc)
            assert exit_time == utc(old.old_exit_fill_utc) == utc(old.new_exit_fill_utc) == utc(ref.exit_time)
            assert stop == old.stop_timestamp_is_proxy
            assert old.exit_reason == ("stop" if stop else "SMA20_next_open")
            assert cross_day == old.crosses_utc_day_at_exit and kind == old.kind == ref.kind
            assert fee == old.fee_per_side_bp and slippage == old.slippage_per_side_bp
            near([entry_price] * 2, [old.entry_price_usdt, ref.entry_price])
            near([exit_price] * 3, [old.old_exit_price_usdt, old.new_exit_price_usdt, ref.exit_price])
            near([e0.COST] * 2, [old.old_round_trip_cost_fraction, old.new_round_trip_cost_fraction])
            near([net] * 6, [trade.net, old.old_net_return, old.new_net_return,
                             ref.net, old.archived_net_return, exit_price / entry_price - 1 - e0.COST])
            if cohort == "w_frozen_selection":
                w = w_trades.loc[p]
                assert utc(w.entry_time) == entry_time
                near([w.entry_price, w.exit_price, w.net], [entry_price, exit_price, net])
            records.append(dict(cohort=cohort, year=entry_time.year, signal_p=p, kind=kind,
                                entry_fill_utc=entry_time, entry_price=entry_price,
                                exit_trigger_open_utc=h.index[trigger], exit_fill_utc=exit_time,
                                exit_price=exit_price, exit_reason=old.exit_reason,
                                stop_timestamp_is_proxy=stop, cross_utc_exit=cross_day,
                                fee_per_side_bp=fee, slippage_per_side_bp=slippage,
                                round_trip_cost=e0.COST, old_net=old.old_net_return, new_net=net,
                                net_delta=net-old.old_net_return))
        trades = pd.DataFrame(records)
        exports["trades"].append(trades)
        curve = pd.Series(nav.to_numpy(), index=h.index)
        near(curve.loc[:start].iloc[-1], 1.0)
        near(curve.iloc[-1], (1 + trades.new_net).prod())
        marks = pd.DataFrame({"new_nav": curve.loc[start:]})
        changes = archived_changes.loc[archived_changes.scope == scope].set_index("utc_bar_open").copy()
        changes.index = utc(changes.index)
        matched = trades.set_index("exit_trigger_open_utc").loc[changes.index]
        assert changes.index.is_unique and changes.index.isin(marks.index).all()
        # The previous full comparison records exactly one affected mark for each SMA20 exit.
        assert set(changes.index) == set(trades.loc[trades.exit_reason.eq("SMA20_next_open"), "exit_trigger_open_utc"])
        np.testing.assert_array_equal(changes.signal_p, matched.signal_p)
        near(changes.new_nav, marks.loc[changes.index, "new_nav"])
        marks["old_nav"] = marks.new_nav
        marks.loc[changes.index, "old_nav"] = changes.old_nav
        marks["delta_nav"] = marks.new_nav - marks.old_nav
        marks["changed"] = marks.delta_nav.abs() > ATOL
        assert marks.index[marks.changed].equals(changes.index)
        exports["changed_bars"].append(marks.loc[changes.index].assign(
            cohort=cohort, signal_p=matched.signal_p, cross_utc_exit=matched.cross_utc_exit
        ).rename_axis("utc_bar_open").reset_index())
        observed = marks.assign(last_observed_open_utc=marks.index, last_observed_close_utc=h.close_ts)
        daily = observed.resample("D").last()
        daily["bars_observed"] = marks.new_nav.resample("D").count()
        daily["complete_utc_day"] = daily.bars_observed.eq(6)
        daily[["old_day_return", "new_day_return"]] = daily[["old_nav", "new_nav"]].pct_change()
        daily["delta_day_return"] = daily.new_day_return - daily.old_day_return
        daily["affected_by"] = np.select(
            [daily.changed, daily.delta_day_return.abs().gt(ATOL), marks.changed.resample("D").max()],
            ["cross_utc_exit_signal", "prior_day_denominator", "intraday_marks_only"], default="none",
        )
        old_days = archived_days.loc[archived_days.scope == scope].set_index("utc_day").copy()
        old_days.index = utc(old_days.index)
        assert daily.index.equals(old_days.index)
        for col in ["last_observed_open_utc", "last_observed_close_utc"]:
            assert daily[col].eq(utc(old_days[col])).all()
        for col in ["old_nav", "new_nav", "delta_nav", "old_day_return", "new_day_return", "delta_day_return"]:
            near(daily[col], old_days[col])
        for col in ["bars_observed", "complete_utc_day", "affected_by"]:
            assert daily[col].eq(old_days[col]).all()
        assert set(daily.loc[daily.changed, "last_observed_open_utc"]) == set(
            matched.index[matched.cross_utc_exit])
        assert list(daily.index[~daily.complete_utc_day]) == [end.normalize()]
        exports["daily"].append(daily.assign(cohort=cohort, year=daily.index.year)
                                .rename_axis("utc_day").reset_index())

        compound = {"old": 1.0, "new": 1.0}
        final = dict(test_year="all", test_start_utc=start, test_end_exclusive_utc=end, **{key: planned})
        for f in [*folds, final]:
            year = f["test_year"]
            lo, hi = pd.Timestamp(f["test_start_utc"]), pd.Timestamp(f["test_end_exclusive_utc"])
            part = trades.loc[trades.entry_fill_utc.ge(lo) & trades.entry_fill_utc.lt(hi)]
            assert part.signal_p.tolist() == f[key]
            carry_in = trades.entry_fill_utc.lt(lo) & trades.exit_fill_utc.ge(lo)
            carry_out = trades.entry_fill_utc.lt(hi) & trades.exit_fill_utc.ge(hi)
            assert not carry_in.any() and not carry_out.any()
            m = marks.loc[(marks.index >= lo) & (marks.index < hi)]
            d = daily.loc[(daily.index >= lo) & (daily.index < hi)]
            if year != "all" and cohort == "w_frozen_selection":
                near((1 + part.new_net).prod()-1, w_folds.loc[year, "kept_compound"])
            for v in ("old", "new"):
                col = v + "_nav"
                anchor = marks.loc[marks.index < lo, col].iloc[-1] if lo != start else 1.0
                r = d[col].pct_change().dropna()
                bar_dd = m[col] / m[col].cummax() - 1
                day_dd = d[col] / d[col].cummax() - 1
                stats = dict(cumulative_return=m[col].iloc[-1] / anchor - 1,
                             daily_sharpe_365=r.mean() / r.std() * np.sqrt(365) if r.std() > 0 else np.nan,
                             max_drawdown_4h=bar_dd.min(), max_drawdown_daily=day_dd.min())
                near(stats["cumulative_return"], (1 + part.new_net).prod() - 1)
                if year == "all":
                    near(1 + stats["cumulative_return"], compound[v])
                    ref = archived_metrics.loc[(archived_metrics.scope == scope) &
                                               (archived_metrics.version == v) &
                                               (archived_metrics.method == "utc_daily_no_start_anchor")].iloc[0]
                    near(list(stats.values()), [ref[k] for k in stats])
                    assert bar_dd.idxmin() == utc(ref.trough_4h_open_utc)
                    assert day_dd.idxmin() == utc(ref.trough_daily_utc)
                else:
                    compound[v] *= 1 + stats["cumulative_return"]
                exports["metrics"].append(dict(
                    cohort=cohort, year=year, version=v, start_utc=lo, end_exclusive_utc=hi,
                    w_rule=f.get("archived_w_selected_rule_label", "") if cohort == "w_frozen_selection" else "",
                    fixed_rule=lock["fixed20"]["name"] if cohort == "fixed_ret20" else "",
                    train_start_utc=f.get("training_performance_start_utc", ""),
                    train_end_exclusive_utc=f.get("training_end_exclusive_utc", ""),
                    bars=len(m), days=len(d), complete_days=int(d.complete_utc_day.sum()),
                    last_close_utc=d.last_observed_close_utc.iloc[-1], trades=len(part),
                    wins=int(part.new_net.gt(0).sum()), mean_trade_net=part.new_net.mean(),
                    carry_in=int(carry_in.sum()), carry_out=int(carry_out.sum()),
                    cross_utc_exits=int(part.cross_utc_exit.sum()), changed_bars=int(m.changed.sum()),
                    changed_daily_nav=int(d.changed.sum()),
                    changed_daily_return=int(d.delta_day_return.abs().gt(ATOL).sum()),
                    max_abs_bar_nav_delta=m.delta_nav.abs().max(),
                    max_abs_day_nav_delta=d.delta_nav.abs().max(),
                    anchor_nav=anchor, first_bar_nav=m[col].iloc[0], end_nav=m[col].iloc[-1],
                    trough_4h_open_utc=bar_dd.idxmin(), trough_daily_utc=day_dd.idxmin(),
                    **stats,
                ))

    out.mkdir()
    for name, parts in exports.items():
        frame = pd.DataFrame(parts) if name == "metrics" else pd.concat(parts, ignore_index=True)
        frame.to_csv(out / f"{name}.csv", index=False)
    evidence = dict(lock_sha256=LOCK_SHA, verified_sha256=hashes, verified_paths=len(hashes),
                    d40_prefix_sha256=snap["d40_prefix_sha256"], versions=versions,
                    d40_prior_missing_bars=16, d40_prior_nonstandard_close_count=int(short_bars.sum()),
                    isolation=isolation, source_changes="none", legacy_execution="none",
                    evidence_row_counts={name: len(parts) if name == "metrics" else sum(map(len, parts))
                                         for name, parts in exports.items()},
                    cohort_trade_field_discrepancies=0, fold_boundary_position_carries=0,
                    accounting_method="corrected E0; old NAV reconstructed from archived mark deltas",
                    outputs_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                    for p in sorted(out.glob("*.csv"))})
    (out / "verification.json").write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    mode, source, destination = sys.argv[1:]
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if mode == "stage":
        stage_inputs(source, destination)
    elif mode == "replay":
        replay(source, destination)
    else:
        raise ValueError(mode)
