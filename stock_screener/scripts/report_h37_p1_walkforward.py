"""Produce the offline H37-P1-WR five-fold review from the registered snapshots."""
import argparse
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import scipy

from scripts import run_h37_p1_walkforward as wf

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs/h37-p1-wr"
ARCHIVE = ROOT / "docs/h37-p1-fold-replay"
TEST_START = pd.Timestamp("2022-01-01", tz="UTC")
TOL = 1e-12
FEE_BP_PER_SIDE = 10
SLIPPAGE_BP_PER_SIDE = 3


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def methodology_digest():
    raw = (DOC.parent / "quant-research-h37-spec.md").read_bytes()
    return sha256(raw.split("\n### 五折执行结果".encode(), 1)[0]).hexdigest()


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n")


def year_start(year):
    return pd.Timestamp(year=year, month=1, day=1, tz="UTC")


def train_market(bars, cutoff):
    prefix = bars.loc[(bars.index < cutoff) & (bars["close_ts"] < cutoff)]
    data, rules = wf.prepare_market(prefix)
    return prefix, data, rules


def select_evidence(bars, selections, archive_choices):
    fold_rows, rankings, labels = [], [], []
    for selection in selections:
        cutoff = selection.cutoff
        prefix, data, rules = train_market(bars, cutoff)
        replayed = wf.replay(prefix, data, {}, {})
        assert all(wf.TRAIN_START <= t.position.entry_time <= t.exit_time < cutoff for t in replayed.trades)
        assert len(replayed.trades) == selection.settled_labels
        assert max(t.exit_time for t in replayed.trades) == selection.last_label_time
        assert prefix.close_ts.iat[-1] == selection.last_training_close
        choice, pool, scores = wf.rank_rules(replayed.trades, rules)
        assert (choice, pool, scores) == (selection.rule, selection.pool, selection.scores)
        baseline_mean = float(np.mean([t.net for t in replayed.trades]))
        selected_score = next((s for s in scores if s.rule == choice), None)
        fold_rows.append({
            "test_year": cutoff.year,
            "training_start_utc": wf.TRAIN_START,
            "training_end_exclusive_utc": cutoff,
            "training_input_bars_with_warmup": len(prefix),
            "last_training_close_utc": selection.last_training_close,
            "settled_labels": selection.settled_labels,
            "last_label_time_utc": selection.last_label_time,
            "excluded_training_pending_entry": replayed.pending_entry is not None,
            "excluded_training_open_position": replayed.position is not None,
            "excluded_training_pending_exit": replayed.position is not None and replayed.position.exit_trigger is not None,
            "baseline_training_mean_net": baseline_mean,
            "selected_rule": choice,
            "selection_pool": pool,
            "eligible_rules": sum(s.eligible for s in scores),
            "selected_training_kept": selected_score.kept if selected_score else len(replayed.trades),
            "selected_training_removed": selected_score.removed if selected_score else 0,
            "selected_training_mean_net": selected_score.mean_net if selected_score else baseline_mean,
            "old_w_rule": archive_choices.loc[cutoff.year, "selected_rule"],
        })
        rankings.extend({"test_year": cutoff.year, "training_labels": len(replayed.trades), **asdict(s)} for s in scores)
        for trade in replayed.trades:
            p = trade.position.order.signal_bar
            kept_by = [r["name"] for r in rules if r["keep"][p]]
            labels.append({
                "test_year": cutoff.year, "signal_bar": p, "signal_time_utc": trade.position.order.signal_time,
                "entry_time_utc": trade.position.entry_time, "exit_available_utc": trade.exit_time,
                "exit_reason": trade.exit_reason, "net": trade.net,
                "kept_by_rules": "|".join(kept_by), "kept_by_selected": choice == wf.BASELINE or choice in kept_by,
            })
    return pd.DataFrame(fold_rows), pd.DataFrame(rankings), pd.DataFrame(labels)


def trade_rows(result, bars, kinds):
    close_to_open = dict(zip(bars["close_ts"], bars.index))
    rows = []
    for trade in result.trades:
        pos = trade.position
        p = pos.order.signal_bar
        rows.append({
            "signal_p": p, "signal_open_utc": bars.index[p], "signal_close_utc": pos.order.signal_time,
            "entry_rule": pos.order.rule, "kind": "A6" if kinds[p] else "A1",
            "entry_fill_utc": pos.entry_time, "entry_price": pos.entry_price,
            "exit_trigger_open_utc": close_to_open[trade.exit_trigger], "exit_trigger_close_utc": trade.exit_trigger,
            "exit_fill_utc": trade.exit_time, "exit_price": trade.exit_price, "exit_reason": trade.exit_reason,
            "stop_timestamp_is_proxy": trade.exit_reason == "stop",
            "cross_utc_exit": trade.exit_trigger.date() != trade.exit_time.date(),
            "fee_per_side_bp": FEE_BP_PER_SIDE, "slippage_per_side_bp": SLIPPAGE_BP_PER_SIDE,
            "round_trip_cost": wf.COST, "gross": trade.exit_price / pos.entry_price - 1, "net": trade.net,
        })
    return pd.DataFrame(rows)


def sharpe(returns):
    std = returns.std(ddof=1)
    return float(returns.mean() / std * np.sqrt(365)) if np.isfinite(std) and std > 0 else None


def drawdown(values, anchor):
    path = np.r_[anchor, values]
    return float(np.min(path / np.maximum.accumulate(path) - 1))


def metrics(result, start, end):
    nav = result.nav
    segment = nav.loc[(nav.index >= start) & (nav.index < end)]
    anchor = float(nav.loc[nav.index < start].iat[-1])
    daily = wf.daily_equity(wf.Replay(segment, [], None, None))
    daily.iloc[0, daily.columns.get_loc("day_return")] = daily["nav"].iat[0] / anchor - 1
    entry_settled = [t for t in result.trades if start <= t.position.entry_time <= t.exit_time < end]
    exited = [t for t in result.trades if start <= t.exit_time < end]
    nets = np.array([t.net for t in entry_settled])
    stats = {
        "start_utc": start, "end_exclusive_utc": end, "last_close_utc": segment.index[-1],
        "bars": len(segment), "days": len(daily), "incomplete_days": int(daily.incomplete_day.sum()),
        "anchor_nav": anchor, "end_nav": float(segment.iat[-1]),
        "cumulative_return": float(segment.iat[-1]) / anchor - 1,
        "daily_sharpe_365": sharpe(daily.day_return),
        "daily_sharpe_legacy_omit_first": sharpe(daily.day_return.iloc[1:]),
        "max_drawdown_daily": drawdown(daily.nav, anchor), "max_drawdown_4h": drawdown(segment, anchor),
        "settled_entry_trades": len(entry_settled), "settled_entry_wins": int((nets > 0).sum()),
        "exit_trades": len(exited), "carry_in_closed_trades": len(exited) - len(entry_settled),
        "settled_entry_mean_net": float(nets.mean()) if len(nets) else None,
    }
    return stats, daily


def boundary_state(prefix, replayed, cohort, boundary):
    return {
        "cohort": cohort, "boundary_utc": boundary, "last_close_utc": str(prefix.close_ts.iat[-1]),
        "nav": float(replayed.nav.iat[-1]),
        "pending_entry": asdict(replayed.pending_entry) if replayed.pending_entry else None,
        "position": asdict(replayed.position) if replayed.position else None,
    }


def audit_boundaries(bars, accounts, selections, frozen_end, updated_end):
    states = []
    by_year = {s.cutoff.year: s.rule for s in selections}
    points = sorted({year_start(year) for year in wf.TEST_YEARS} | {frozen_end, updated_end})
    for point in points:
        prefix, data, rules = train_market(bars, point)
        keep = {r["name"]: r["keep"] for r in rules}
        for cohort, actual in accounts.items():
            isolated = wf.replay(prefix, data, keep, by_year if cohort == "walkforward" else {})
            pdt = actual.nav.loc[actual.nav.index < point]
            pd.testing.assert_series_equal(isolated.nav, pdt, check_exact=True)
            assert isolated.trades == [trade for trade in actual.trades if trade.exit_time < point]
            states.append(boundary_state(prefix, isolated, cohort, point))
    return states


def archive_table(name, hashes):
    path = ARCHIVE / name
    if digest(path) != hashes[name]:
        raise ValueError(f"Signed P1 artifact changed: {name}")
    return pd.read_csv(path, float_precision="round_trip")


def compare_old_w(bars, trades, rankings, archive_choices, lock, signed_hash):
    old_trades_path = ROOT / "docs/h37-winrate/trades.csv"
    if digest(old_trades_path) != signed_hash:
        raise ValueError("Archived W training trades changed")
    old = pd.read_csv(old_trades_path)
    year = pd.to_datetime(old.entry_time, format="mixed").dt.year.to_numpy()
    signals = old.p.to_numpy()
    _, rules = wf.prepare_market(bars)
    rows = []
    for fold in lock["folds"]:
        test_year = fold["test_year"]
        old_train = signals[year < test_year]
        old_eligible = set()
        for rule in rules:
            kept = int(rule["keep"][old_train].sum())
            removed_fraction = 1 - kept / len(old_train)
            if kept >= 20 and 0.05 <= removed_fraction <= 0.20:
                old_eligible.add(rule["name"])
        assert len(old_eligible) == archive_choices.loc[test_year, "eligible_rules"]
        current_eligible = set(rankings.loc[rankings.eligible & rankings.test_year.eq(test_year), "rule"])
        actual = set(trades.loc[trades.entry_fill_utc.dt.year.eq(test_year), "signal_p"])
        signed = set(fold["test_w_kept_p"])
        rows.append({
            "test_year": test_year, "old_train_labels": len(old_train),
            "old_eligible": len(old_eligible), "current_eligible": len(current_eligible),
            "newly_eligible": "|".join(sorted(current_eligible - old_eligible)),
            "no_longer_eligible": "|".join(sorted(old_eligible - current_eligible)),
            "signed_w_signals": len(signed), "actual_signals": len(actual),
            "new_signals": "|".join(map(str, sorted(actual - signed))),
            "missing_signals": "|".join(map(str, sorted(signed - actual))),
        })
    return pd.DataFrame(rows)


def compare_baseline(trades, daily, result_metrics, hashes):
    signed_trades = archive_table("trades.csv", hashes).query("cohort == 'baseline'").set_index("signal_p")
    actual = trades.loc[trades.entry_fill_utc >= TEST_START].set_index("signal_p")
    both = signed_trades.index.intersection(actual.index)
    signed_days = archive_table("daily.csv", hashes).query("cohort == 'baseline'").set_index("utc_day")
    signed_days.index = pd.to_datetime(signed_days.index, utc=True, format="mixed")
    normalized = daily.nav / result_metrics.loc["all", "anchor_nav"]
    day_join = pd.concat([signed_days.new_nav.rename("signed"), normalized.rename("actual")], axis=1)
    delta = normalized - signed_days.new_nav
    fields = ["kind", "entry_fill_utc", "exit_trigger_open_utc", "exit_fill_utc", "exit_reason", "stop_timestamp_is_proxy"]
    signed_trades[["entry_fill_utc", "exit_trigger_open_utc", "exit_fill_utc"]] = signed_trades[
        ["entry_fill_utc", "exit_trigger_open_utc", "exit_fill_utc"]
    ].apply(pd.to_datetime, utc=True, format="mixed")
    field_mismatches = {}
    for field in fields:
        mismatched = actual.loc[both, field].ne(signed_trades.loc[both, field])
        if mismatched.any():
            field_mismatches[field] = both[mismatched].tolist()
    numeric = {
        field: float((actual.loc[both, field] - signed_trades.loc[both, ref]).abs().max())
        for field, ref in (("entry_price", "entry_price"), ("exit_price", "exit_price"), ("net", "new_net"))
    }
    reference_metrics = archive_table("metrics.csv", hashes).query("cohort == 'baseline' and version == 'new'").set_index("year")
    rows = []
    for year, reference in reference_metrics.iterrows():
        current = result_metrics.loc[year]
        rows.append({
            "year": year,
            "trade_count_difference": int(current.settled_entry_trades - reference.trades),
            "net_return_difference": current.cumulative_return - reference.cumulative_return,
            "sharpe_legacy": reference.daily_sharpe_365,
            "sharpe_current": current.daily_sharpe_365,
            "sharpe_current_omit_first": current.daily_sharpe_legacy_omit_first,
            "sharpe_matched_sampling_difference": current.daily_sharpe_legacy_omit_first - reference.daily_sharpe_365,
            "daily_drawdown_difference": current.max_drawdown_daily - reference.max_drawdown_daily,
            "4h_drawdown_difference": current.max_drawdown_4h - reference.max_drawdown_4h,
        })
    comparison = {
        "matched_trades": len(both),
        "missing_signals": signed_trades.index.difference(actual.index).tolist(),
        "additional_signals": actual.index.difference(signed_trades.index).tolist(),
        "field_mismatches": field_mismatches,
        "numeric_max_abs_error": numeric,
        "days_compared": int(day_join.notna().all(axis=1).sum()),
        "unmatched_days_utc": [str(day) for day in day_join.index[day_join.isna().any(axis=1)]],
        "max_abs_normalized_daily_nav_error": float(delta.abs().max()),
        "days_over_tolerance_utc": [str(day) for day in delta.index[delta.abs() > TOL]],
    }
    return comparison, pd.DataFrame(rows)


def build_report(updated_path, output):
    stage1_path = DOC / "stage1-verification.json"
    stage1 = json.loads(stage1_path.read_text())
    for rel, expected in stage1["sha256"].items():
        if digest(ROOT / rel) != expected:
            raise ValueError(f"Stage 1 frozen source or evidence changed: {rel}")
    signed_path = ARCHIVE / "verification.json"
    signed = json.loads(signed_path.read_text())
    archive_choices_path = ROOT / "docs/h37-winrate/walkforward.csv"
    archive_choices = pd.read_csv(BytesIO(archive_choices_path.read_bytes())).set_index("test_year")
    assert digest(archive_choices_path) == signed["verified_sha256"]["docs/h37-winrate/walkforward.csv"]
    assert wf.COST == 2 * (FEE_BP_PER_SIDE + SLIPPAGE_BP_PER_SIDE) / 10_000

    frozen = wf.read_snapshot(updated_path, "d40")
    updated = wf.read_snapshot(updated_path, "updated")
    pd.testing.assert_frame_equal(frozen, updated.iloc[:len(frozen)], check_exact=True)
    frozen_end = frozen.close_ts.iat[-1] + pd.Timedelta(milliseconds=1)
    updated_end = updated.close_ts.iat[-1] + pd.Timedelta(milliseconds=1)
    base_f, dynamic_f, selections = wf.replay_walkforward(frozen, 2026)
    base_u, dynamic_u, repeated_selections = wf.replay_walkforward(updated, 2026)
    assert selections == repeated_selections
    for before, after in [(base_f, base_u), (dynamic_f, dynamic_u)]:
        pd.testing.assert_series_equal(before.nav, after.nav.loc[after.nav.index < frozen_end], check_exact=True)
        assert before.trades == [trade for trade in after.trades if trade.exit_time < frozen_end]

    fold_table, rankings, labels = select_evidence(frozen, selections, archive_choices)
    accounts = {"baseline": base_u, "walkforward": dynamic_u}
    states = audit_boundaries(updated, accounts, selections, frozen_end, updated_end)
    prepared, _ = wf.prepare_market(updated)
    snapshots = {
        "d40": (frozen, {"baseline": base_f, "walkforward": dynamic_f}, frozen_end),
        "updated": (updated, accounts, updated_end),
    }
    metrics_rows, daily_tables, trades = [], [], {}
    for snapshot, (bars, cohorts, end) in snapshots.items():
        intervals = [(str(y), year_start(y), min(year_start(y + 1), end)) for y in wf.TEST_YEARS]
        intervals.append(("all", TEST_START, end))
        if snapshot == "updated":
            intervals.append(("append", frozen_end, updated_end))
        for cohort, result in cohorts.items():
            trades[snapshot, cohort] = trade_rows(result, bars, prepared["a6"])
            for period, start, until in intervals:
                stats, day = metrics(result, start, until)
                metrics_rows.append(dict(snapshot=snapshot, cohort=cohort, period=period, **stats))
                if period in ("all", "append"):
                    daily_tables.append(day.assign(snapshot=snapshot, cohort=cohort, segment=period))
    metrics_table = pd.DataFrame(metrics_rows)
    for snapshot in snapshots:
        for cohort in accounts:
            group = metrics_table.query("snapshot == @snapshot and cohort == @cohort").set_index("period")
            year_returns = group.loc[[str(y) for y in wf.TEST_YEARS], "cumulative_return"]
            np.testing.assert_allclose(np.prod(1 + year_returns) - 1, group.loc["all", "cumulative_return"], rtol=0, atol=TOL)

    for cohort in accounts:
        cohort_metrics = metrics_table.loc[metrics_table.cohort.eq(cohort)].set_index("period")
        f = cohort_metrics.loc[cohort_metrics.snapshot.eq("d40")]
        u = cohort_metrics.loc[cohort_metrics.snapshot.eq("updated")]
        assert u.loc["append", "anchor_nav"] == f.loc["all", "end_nav"]
        np.testing.assert_allclose(
            (1 + f.loc["all", "cumulative_return"]) * (1 + u.loc["append", "cumulative_return"]) - 1,
            u.loc["all", "cumulative_return"], rtol=0, atol=TOL,
        )

    decay = metrics_table.loc[metrics_table.period.str.isnumeric()].copy()
    decay["test_year"] = decay.period.astype(int)
    decay = decay.merge(fold_table, on="test_year", validate="many_to_one")
    decay["training_mean_net"] = decay["selected_training_mean_net"].where(
        decay.cohort.eq("walkforward"), decay["baseline_training_mean_net"]
    )
    decay["test_minus_training_mean_net"] = decay["settled_entry_mean_net"] - decay["training_mean_net"]
    decay = decay[["snapshot", "cohort", "test_year", "training_mean_net", "settled_entry_trades",
                   "settled_entry_mean_net", "test_minus_training_mean_net"]]

    daily_table = pd.concat(daily_tables).rename_axis("utc_day").reset_index()
    comp, reference = compare_baseline(
        trades["d40", "baseline"],
        daily_table.query("snapshot == 'd40' and cohort == 'baseline' and segment == 'all'").set_index("utc_day"),
        metrics_table.query("snapshot == 'd40' and cohort == 'baseline'").set_index("period"),
        signed["outputs_sha256"],
    )
    lock = json.loads((ROOT / "docs/h37-p1-fold-lock/manifest.json").read_text())
    old_w_ref = compare_old_w(
        frozen, trades["d40", "walkforward"], rankings, archive_choices, lock,
        signed["verified_sha256"]["docs/h37-winrate/trades.csv"],
    )

    bars_nav = pd.DataFrame({cohort: result.nav for cohort, result in accounts.items()})
    bars_nav.index.name = "close_utc"
    bars_nav.insert(0, "open_utc", updated.index[updated.index >= wf.TRAIN_START])
    bars_nav["included_in_d40"] = bars_nav.index < frozen_end
    trade_table = pd.concat([
        table.assign(snapshot=snapshot, cohort=cohort) for (snapshot, cohort), table in trades.items()
    ], ignore_index=True)

    output.mkdir()
    tables = {
        "folds.csv": fold_table, "candidate_ranks.csv": rankings, "training_labels.csv": labels,
        "metrics.csv": metrics_table, "train_test_decay.csv": decay, "daily.csv": daily_table,
        "equity_4h.csv": bars_nav.reset_index(), "trades.csv": trade_table, "baseline_reference.csv": reference,
        "old_w_reference.csv": old_w_ref,
    }
    for name, table in tables.items():
        table.to_csv(output / name, index=False, lineterminator="\n")
    dump(output / "boundaries.json", states)
    dump(output / "baseline_reference.json", comp)
    dump(output / "manifest.json", {
        "scope": "Previously inspected BTCUSDT historical reconstruction; two frozen snapshots",
        "input_sha256": {
            "d40_4h.csv": wf.D40_SHA256, "updated_4h.csv": digest(updated_path),
            "stage1-verification.json": digest(stage1_path), "specification_before_results": methodology_digest(),
            "report_script": digest(Path(__file__)), **stage1["sha256"],
            "docs/h37-winrate/walkforward.csv": digest(archive_choices_path),
            "docs/h37-winrate/trades.csv": signed["verified_sha256"]["docs/h37-winrate/trades.csv"],
            "docs/h37-p1-wr/data-check.json": digest(DOC / "data-check.json"),
            "stock_screener/tests/test_h37_p1_walkforward_report.py":
                digest(ROOT / "stock_screener/tests/test_h37_p1_walkforward_report.py"),
            **{f"docs/h37-p1-fold-replay/{p}": signed["outputs_sha256"][p] for p in ("trades.csv", "daily.csv", "metrics.csv")},
        },
        "environment": {
            "python": sys.version.split()[0], "numpy": np.__version__, "pandas": pd.__version__, "scipy": scipy.__version__,
        },
        "cost": {"fee_bp_per_side": FEE_BP_PER_SIDE, "slippage_bp_per_side": SLIPPAGE_BP_PER_SIDE,
                 "round_trip_fraction": wf.COST, "stop_fraction": wf.SL},
        "internal_checks": {
            "frozen_and_updated_equal_selection": True, "frozen_and_updated_equal_prefix": True,
            "isolated_boundary_prefix_equity_and_trades": True, "annual_compound_reconciled": True,
            "appended_compound_reconciled": True,
        },
        "appended_raw_entry_signals": int(np.count_nonzero(prepared["flags"][len(frozen):])),
        "outputs_sha256": {p.name: digest(p) for p in sorted(output.iterdir())},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--updated", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    args = parser.parse_args()
    build_report(args.updated, args.output)


if __name__ == "__main__":
    main()
