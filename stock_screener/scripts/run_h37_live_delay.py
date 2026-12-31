"""H37-LIVE-T：延迟一根与确认否决的只读离线复核。"""

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import run_h37_regime as regime
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_fakeout import load_h4, prepare, run_trades


END = "2026-12-28 00:00"
START_2022 = pd.Timestamp("2022-01-01 00:00:00")
WARMUP = 300
COST = 0.0026
HALF_COST = 0.0013
STOP = 0.08
OUT = Path(__file__).resolve().parents[2] / "docs/h37-delay"


def json_clean(value):
    if isinstance(value, dict):
        return {k: json_clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_clean(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        value = float(value)
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def basic_stats(t: pd.DataFrame) -> dict:
    r = t["net"].to_numpy(dtype=float)
    if len(r) == 0:
        return {"n_closed": 0, "wins": 0, "losses": 0, "win_rate": np.nan,
                "avg_win": np.nan, "avg_loss": np.nan, "payoff": np.nan,
                "mean_net": np.nan, "closed_compound": np.nan}
    wins, losses = r[r > 0], r[r <= 0]
    return {
        "n_closed": len(r), "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins) / len(r),
        "avg_win": wins.mean() if len(wins) else np.nan,
        "avg_loss": losses.mean() if len(losses) else np.nan,
        "payoff": wins.mean() / abs(losses.mean()) if len(wins) and len(losses) else np.nan,
        "mean_net": r.mean(), "closed_compound": np.prod(1 + r) - 1,
    }


def account_stats(path: np.ndarray, index: pd.DatetimeIndex, start=None) -> dict:
    curve = pd.Series(np.asarray(path), index=index).ffill().fillna(1.0)
    curve = curve.loc[start:] if start is not None else curve.iloc[WARMUP:]
    daily = curve.resample("D").last().dropna().pct_change().dropna()
    return {
        "account_return": float(curve.iloc[-1] - 1),
        "sharpe": float(daily.mean() / daily.std() * np.sqrt(365)) if daily.std() > 0 else np.nan,
        "max_drawdown": float((curve / curve.cummax() - 1).min()),
    }


def summarize(t: pd.DataFrame, path: np.ndarray, index: pd.DatetimeIndex, *, start=None) -> dict:
    closed = t.loc[t["closed"]]
    opened = t.loc[~t["closed"]]
    row = basic_stats(closed)
    row.update(account_stats(path, index, start=start))
    row["open_n"] = len(opened)
    row["open_bars_at_end"] = float(opened["hold_bars"].iloc[-1]) if len(opened) else 0.0
    row["open_mtm_net"] = float(opened["net"].iloc[-1]) if len(opened) else np.nan
    row["avg_hold_bars"] = float(closed["hold_bars"].mean()) if len(closed) else np.nan
    row["avg_hold_days"] = float(closed["hold_bars"].mean() / 6) if len(closed) else np.nan
    return row


def simulate_delayed(d: dict, p: int, veto: np.ndarray):
    o, h, l, c = d["o"], d["h"], d["l"], d["c"]
    n = len(o)
    b = p + 2
    if b >= n:
        return None, "skipped_end"
    if bool(veto[p]):
        return None, "skipped_veto"
    entry = o[b]
    stop = entry * (1 - STOP)
    for q in range(b, n - 1):
        if l[q] <= stop:
            return (stop / entry - 1 - COST, q, b, "8%止损", True), "executed"
        if d["ma"][q]:
            return (o[q + 1] / entry - 1 - COST, q, b, "收盘跌破SMA20", True), "executed"
    # 无平仓触发：按最后收盘盯市，并扣卖出边成本后作为期末未平列出。
    return (c[n - 1] / entry - 1 - COST, n - 1, b, "期末未平（最后收盘估值）", False), "executed_open"


def replay_delayed(d: dict, h: pd.DataFrame, entries: pd.DataFrame, veto: np.ndarray,
                   cohort_mask: np.ndarray, rule: str) -> tuple[pd.DataFrame, np.ndarray, dict]:
    n = len(h)
    o, c = d["o"], d["c"]
    busy = -1
    rows = []
    path = np.full(n, np.nan)
    eq = 1.0
    raw = np.flatnonzero(d["flags"] & cohort_mask)
    for p in raw:
        res, status = simulate_delayed(d, int(p), veto)
        if res is None:
            continue
        if p + 2 <= busy:
            continue
        net, q, b, reason, closed = res
        if closed:
            path[b:q] = eq * (c[b:q] / o[b] - HALF_COST)
            eq *= 1 + net
            path[q] = eq
            busy = int(q)
        else:
            last = n - 1
            path[b:last] = eq * (c[b:last] / o[b] - HALF_COST)
            path[last] = eq * (c[last] / o[b] - COST)
            busy = last
        rows.append({
            "rule": rule, "p": int(p), "signal_time": h.index[p],
            "entry_time": h.index[b], "entry_bar": int(b),
            "exit_trigger_bar": int(q), "closed": bool(closed), "exit_reason": reason,
            "kind": "A6" if entries["A6"].iloc[p] else "A1",
            "entry_price": float(o[b]),
            "exit_price": float(o[b] * (1 - STOP) if reason == "8%止损" else (c[last] if not closed else o[q + 1])),
            "net": float(net), "hold_bars": int(q - b + 1),
        })
    t = pd.DataFrame(rows)
    return t, path, {"raw_signals_in_cohort": len(raw), "executed_entries": len(t)}


def baseline_replay(d: dict, h: pd.DataFrame, entries: pd.DataFrame, cohort_mask: np.ndarray,
                    run_trades) -> tuple[pd.DataFrame, np.ndarray]:
    d_seg = dict(d)
    d_seg["flags"] = d["flags"] & cohort_mask
    t, path = run_trades(d_seg, "E0")
    rows = []
    for row in t.itertuples(index=False):
        p = int(row.p)
        rows.append({
            "rule": "baseline", "p": p, "signal_time": h.index[p],
            "entry_time": h.index[p + 1], "entry_bar": p + 1,
            "exit_trigger_bar": int(p + int(row.bars)), "closed": True,
            "exit_reason": "8%止损" if np.isclose(row.net, -0.0826, atol=1e-12) else "收盘跌破SMA20",
            "kind": "A6" if entries["A6"].iloc[p] else "A1",
            "entry_price": float(d["o"][p + 1]),
            "exit_price": np.nan,
            "net": float(row.net), "hold_bars": int(row.bars),
        })
    return pd.DataFrame(rows), path


def align(raw_p: np.ndarray, base: pd.DataFrame, cand: pd.DataFrame, veto: np.ndarray,
          h: pd.DataFrame, entries: pd.DataFrame, rule: str, scope: str) -> pd.DataFrame:
    base_map = {int(r.p): r for r in base.itertuples(index=False)}
    cand_map = {int(r.p): r for r in cand.itertuples(index=False)}
    rows = []
    for p in raw_p:
        p = int(p)
        b = base_map.get(p)
        r = cand_map.get(p)
        if b is None:
            continue
        base_win = b.net > 0
        cand_executed = r is not None
        cand_net = float(r.net) if r is not None else np.nan
        cand_closed = bool(r.closed) if r is not None else False
        cand_win = bool(cand_executed and cand_net > 0)
        if r is not None:
            status = "executed_closed" if cand_closed else "executed_open"
        elif p + 2 >= len(h):
            status = "skipped_end"
        elif bool(veto[p]):
            status = "skipped_veto"
        else:
            status = "skipped_busy"
        rows.append({
            "scope": scope, "rule": rule, "p": p,
            "signal_time": h.index[p], "entry_time": h.index[p + 2] if p + 2 < len(h) else pd.NaT,
            "kind": "A6" if entries["A6"].iloc[p] else "A1",
            "veto_true": bool(veto[p]), "status": status,
            "baseline_win": base_win, "baseline_net": float(b.net),
            "candidate_executed": cand_executed, "candidate_closed": cand_closed,
            "candidate_net_final": cand_net,
            "candidate_win_final": cand_win,
            "new_entry": p not in base_map,
            "skipped": not cand_executed,
            "win_to_loss_closed": bool(base_win and r is not None and cand_closed and cand_net <= 0),
            "win_to_nonprofit_final": bool(base_win and r is not None and cand_net <= 0),
            "loss_to_win_closed": bool((not base_win) and r is not None and cand_closed and cand_net > 0),
            "loss_to_win_final": bool((not base_win) and r is not None and cand_net > 0),
            "lost_original_winner_final": bool(base_win and (r is None or cand_net <= 0)),
            "retained_original_winner_final": bool(base_win and r is not None and cand_net > 0),
        })
    return pd.DataFrame(rows)


def alignment_summary(a: pd.DataFrame, baseline_summary: dict) -> dict:
    original_wins = a.loc[a["baseline_win"]]
    original_losses = a.loc[~a["baseline_win"]]
    skipped = a.loc[a["skipped"]]
    retained = a.loc[a["retained_original_winner_final"]]
    retained_base_sum = original_wins.loc[retained.index, "baseline_net"].sum() if len(retained) else 0.0
    original_win_sum = original_wins["baseline_net"].sum()
    retained_profit_sum = retained["candidate_net_final"].sum() if len(retained) else 0.0
    return {
        "baseline_wins": len(original_wins), "baseline_losses": len(original_losses),
        "skipped_n": len(skipped), "skipped_original_wins": len(skipped.loc[skipped["baseline_win"]]),
        "skipped_original_losses": len(skipped.loc[~skipped["baseline_win"]]),
        "skipped_original_win_sum": skipped.loc[skipped["baseline_win"], "baseline_net"].sum(),
        "skipped_original_loss_sum": skipped.loc[~skipped["baseline_win"], "baseline_net"].sum(),
        "veto_skips": int((skipped["status"] == "skipped_veto").sum()),
        "busy_skips": int((skipped["status"] == "skipped_busy").sum()),
        "end_skips": int((skipped["status"] == "skipped_end").sum()),
        "new_entries": int(a["new_entry"].sum()),
        "executed_closed": int(a["candidate_closed"].sum()),
        "executed_open": int(((a["candidate_executed"]) & (~a["candidate_closed"])).sum()),
        "win_to_loss_closed": int(a["win_to_loss_closed"].sum()),
        "win_to_nonprofit_final": int(a["win_to_nonprofit_final"].sum()),
        "loss_to_win_closed": int(a["loss_to_win_closed"].sum()),
        "loss_to_win_final": int(a["loss_to_win_final"].sum()),
        "lost_original_winners_final": int(a["lost_original_winner_final"].sum()),
        "retained_original_wins_final": len(retained),
        "original_win_count": len(original_wins),
        "win_count_retention_ratio": len(retained) / len(original_wins) if len(original_wins) else np.nan,
        "original_win_profit_sum": original_win_sum,
        "retained_win_profit_sum": retained_profit_sum,
        "win_profit_retention_ratio": retained_profit_sum / original_win_sum if original_win_sum else np.nan,
        "retained_same_id_baseline_sum": retained_base_sum,
        "retained_same_id_profit_ratio": retained_profit_sum / retained_base_sum if retained_base_sum else np.nan,
        "baseline_win_rate": baseline_summary["win_rate"],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive-root", required=True)
    ap.add_argument("--output", default=str(OUT))
    args = ap.parse_args()

    regime.OUT = Path(args.archive_root)
    h = load_h4("BTCUSDT").loc[:END].copy()
    if len(h) != 20504 or h.index.min() != pd.Timestamp("2017-08-17 04:00:00") or h.index.max() != pd.Timestamp(END):
        raise ValueError(f"D40 数据范围不符：{len(h)}, {h.index.min()}, {h.index.max()}")
    d = prepare(h)
    entries = build_entries(h)
    assert d["flags"].sum() == 103

    base_full, base_path_full = run_trades(d, "E0")
    base_basic = basic_stats(base_full)
    base_account = account_stats(base_path_full, h.index)
    assert len(base_full) == 103 and base_basic["wins"] == 45
    assert np.isclose(base_basic["mean_net"], 0.015843727064750946, atol=1e-9)

    sma20 = h["close"].rolling(20).mean()
    all_mask = np.ones(len(h), dtype=bool)
    seg_mask = np.asarray(h.index >= START_2022)
    veto = {
        "rule3_unconditional_delay": np.zeros(len(h), dtype=bool),
    }
    veto["rule1_t1_below_sma20"] = np.zeros(len(h), dtype=bool)
    veto["rule2_t1_below_signal_low"] = np.zeros(len(h), dtype=bool)
    for p in range(len(h) - 1):
        veto["rule1_t1_below_sma20"][p] = bool(h["close"].iloc[p + 1] < sma20.iloc[p + 1])
        veto["rule2_t1_below_signal_low"][p] = bool(h["close"].iloc[p + 1] < h["low"].iloc[p])

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)

    summaries_full = [{"scope": "full", "rule": "baseline", **summarize(
        pd.concat([pd.DataFrame([{"closed": True, "net": r.net, "hold_bars": int(r.bars)} for r in base_full.itertuples(index=False)])], ignore_index=True),
        base_path_full, h.index)}]
    summaries_seg = []
    base_seg, base_path_seg = baseline_replay(d, h, entries, seg_mask, run_trades)
    exp_seg_tmp = pd.DataFrame([{"closed": True, "net": r["net"], "hold_bars": r["hold_bars"]} for _, r in base_seg.iterrows()])
    summaries_seg.append({"scope": "2022_2026", "rule": "baseline", **summarize(exp_seg_tmp, base_path_seg, h.index, start=START_2022)})

    alignment_frames_full, alignment_frames_seg = [], []
    for rule, veto_arr in veto.items():
        t, path, _ = replay_delayed(d, h, entries, veto_arr, all_mask, rule)
        summaries_full.append({"scope": "full", "rule": rule, **summarize(t, path, h.index)})
        a = align(np.flatnonzero(d["flags"]), pd.DataFrame([{"p": int(r.p), "net": float(r.net)} for r in base_full.itertuples(index=False)]),
                  t, veto_arr, h, entries, rule, "full")
        alignment_frames_full.append(a)

        t_seg, path_seg, _ = replay_delayed(d, h, entries, veto_arr, seg_mask, rule)
        summaries_seg.append({"scope": "2022_2026", "rule": rule, **summarize(t_seg, path_seg, h.index, start=START_2022)})
        a_seg = align(np.flatnonzero(d["flags"] & seg_mask), base_seg, t_seg, veto_arr, h, entries, rule, "2022_2026")
        alignment_frames_seg.append(a_seg)

        pd.concat([t, t_seg.assign(rule=rule + "_segment")], ignore_index=True).to_csv(
            out / f"trades_{rule}.csv", index=False)

    summary_full = pd.DataFrame(summaries_full)
    summary_seg = pd.DataFrame(summaries_seg)
    al_full = pd.concat(alignment_frames_full, ignore_index=True)
    al_seg = pd.concat(alignment_frames_seg, ignore_index=True)

    align_summary_rows = []
    for rule in veto:
        sub_full = al_full.loc[al_full["rule"] == rule]
        sub_seg = al_seg.loc[al_seg["rule"] == rule]
        align_summary_rows.append({"scope": "full", "rule": rule,
                                   **alignment_summary(sub_full, summary_full.loc[summary_full["rule"] == "baseline"].iloc[0].to_dict())})
        align_summary_rows.append({"scope": "2022_2026", "rule": rule,
                                   **alignment_summary(sub_seg, summary_seg.loc[summary_seg["rule"] == "baseline"].iloc[0].to_dict())})
    align_summary = pd.DataFrame(align_summary_rows)

    full_lost_map = align_summary.loc[align_summary["scope"] == "full"].set_index("rule")["lost_original_winners_final"].to_dict()
    target_rows = []
    for scope, sm, am in [("full", summary_full, align_summary), ("2022_2026", summary_seg, align_summary)]:
        base_row = sm.loc[sm["rule"] == "baseline"].iloc[0]
        for rule in veto:
            row = sm.loc[(sm["scope"] == scope) & (sm["rule"] == rule)].iloc[0]
            a = am.loc[(am["scope"] == scope) & (am["rule"] == rule)].iloc[0]
            win_gt = bool(row["win_rate"] > base_row["win_rate"])
            payoff_ge1 = bool(row["payoff"] >= 1.0)
            lost_full45 = int(full_lost_map[rule])
            lost_le4 = bool(lost_full45 <= 4)
            primary = win_gt and payoff_ge1 and lost_le4
            target_rows.append({
                "scope": scope, "rule": rule,
                "baseline_win_rate": base_row["win_rate"], "candidate_win_rate": row["win_rate"],
                "win_rate_gt_baseline_same_period": win_gt,
                "payoff": row["payoff"], "payoff_ge1": payoff_ge1,
                "lost_original_45_winners_final": lost_full45,
                "lost_original_winners_le4": lost_le4,
                "lost_same_period_winners_final": int(a["lost_original_winners_final"]),
                "primary_target_pass": primary,
                "win_rate_ge50": bool(row["win_rate"] >= 0.50),
                "sharpe_gt1": bool(row["sharpe"] > 1.0),
                "all_extended_target_pass": bool(primary and row["win_rate"] >= 0.50 and row["sharpe"] > 1.0),
            })
    targets = pd.DataFrame(target_rows)

    summary_full.to_csv(out / "summary_full.csv", index=False)
    summary_seg.to_csv(out / "summary_2022_2026.csv", index=False)
    al_full.to_csv(out / "alignment_full.csv", index=False)
    al_seg.to_csv(out / "alignment_2022_2026.csv", index=False)
    align_summary.to_csv(out / "alignment_summary.csv", index=False)
    targets.to_csv(out / "targets.csv", index=False)
    summary = {
        "status": "审核版、历史事后探索、未验证、不改线上",
        "data_rows": len(h), "data_start": str(h.index.min()), "data_end": str(h.index.max()),
        "raw_signals": int(d["flags"].sum()), "baseline_full": base_basic,
        "summary_full": summary_full.to_dict("records"),
        "summary_2022_2026": summary_seg.to_dict("records"),
        "alignment_summary": align_summary.to_dict("records"),
        "targets": targets.to_dict("records"),
    }
    (out / "summary.json").write_text(json.dumps(json_clean(summary), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    pd.set_option("display.width", 320)
    pd.set_option("display.max_columns", 40)
    print("SUMMARY FULL")
    print(summary_full.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nSUMMARY 2022_2026")
    print(summary_seg.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nALIGNMENT")
    print(align_summary.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nTARGETS")
    print(targets.to_string(index=False))


if __name__ == "__main__":
    main()
