"""H37-BUYFLOW：只对 A1 增加两柱买盘占比持续性过滤。

规格与结果见 docs/quant-research-h37-buyflow.md。只读 D40，不改线上规则。

用法（在 stock_screener 下）：
    PYTHONPATH=. python3 scripts/run_h37_live_buyflow.py \
        --archive-root /path/to/MoneyManager/stock_screener/data/research/archives/H37/reg
"""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import run_h37_regime as regime
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_fakeout import load_h4, prepare, run_trades
from scripts.run_h37_live_exits import json_clean, replay, summarize


END = "2026-12-28 00:00"
START_2022 = pd.Timestamp("2022-01-01 00:00:00")
WARMUP = 300
OUT = Path(__file__).resolve().parents[2] / "docs/h37-buyflow"
WINFLOW_RULES = Path(__file__).resolve().parents[2] / "docs/h37-winrate/rules.csv"


def align(base: pd.DataFrame, cand: pd.DataFrame, h: pd.DataFrame, entries: pd.DataFrame,
          base_flags: np.ndarray, cand_flags: np.ndarray, scope: str) -> pd.DataFrame:
    base_map = {int(r.p): r for r in base.itertuples(index=False)}
    cand_map = {int(r.p): r for r in cand.itertuples(index=False)}
    all_p = sorted(set(base_map) | set(cand_map))
    rows = []
    for p in all_p:
        b, r = base_map.get(p), cand_map.get(p)
        base_executed = b is not None
        cand_executed = r is not None
        base_net = float(b.net) if b is not None else np.nan
        cand_net = float(r.net) if r is not None else np.nan
        candidate_closed = bool(r.closed) if r is not None else False
        if cand_executed:
            status = "executed_closed" if candidate_closed else "executed_open"
        elif base_executed and not bool(cand_flags[p]):
            status = "skipped_filter"
        elif base_executed:
            status = "skipped_occupied"
        else:
            status = "not_executed"
        rows.append({
            "scope": scope, "p": p,
            "signal_time": h.index[p] if 0 <= p < len(h) else pd.NaT,
            "kind": "A6" if entries["A6"].iloc[p] else ("A1" if entries["A1"].iloc[p] else "other"),
            "baseline_executed": base_executed, "candidate_executed": cand_executed,
            "candidate_closed": candidate_closed, "status": status,
            "baseline_net": base_net, "candidate_net_final": cand_net,
            "baseline_win": bool(base_executed and base_net > 0),
            "candidate_win_final": bool(cand_executed and cand_net > 0),
            "baseline_fast_loss": bool(base_executed and b.bars <= 12 and base_net <= 0),
            "candidate_fast_loss": bool(cand_executed and candidate_closed and r.bars <= 12 and cand_net <= 0),
            "new_on_release": bool(cand_executed and not base_executed),
            "win_to_loss": bool(base_executed and cand_executed and base_net > 0 and cand_net <= 0),
            "loss_to_win": bool(base_executed and cand_executed and base_net <= 0 and cand_net > 0),
            "lost_original_winner": bool(base_executed and base_net > 0 and (not cand_executed or cand_net <= 0)),
            "retained_original_winner": bool(base_executed and base_net > 0 and cand_executed and cand_net > 0),
        })
    return pd.DataFrame(rows)


def alignment_summary(a: pd.DataFrame, baseline_summary: dict) -> dict:
    base_exec = a.loc[a["baseline_executed"]]
    skipped = base_exec.loc[~base_exec["candidate_executed"]]
    base_wins = base_exec.loc[base_exec["baseline_win"]]
    retained = a.loc[a["retained_original_winner"]]
    original_win_sum = base_wins["baseline_net"].sum()
    retained_profit_sum = retained["candidate_net_final"].sum()
    retained_same_base_sum = base_wins.loc[retained.index, "baseline_net"].sum()
    base_fast_ids = set(base_exec.loc[base_exec["baseline_fast_loss"], "p"])
    cand_fast_ids = set(a.loc[a["candidate_fast_loss"], "p"])
    return {
        "baseline_wins": len(base_wins),
        "baseline_losses": int((~base_exec["baseline_win"]).sum()),
        "skipped_n": len(skipped),
        "skipped_original_wins": int(skipped["baseline_win"].sum()),
        "skipped_original_losses": int((~skipped["baseline_win"]).sum()),
        "skipped_original_win_sum": float(skipped.loc[skipped["baseline_win"], "baseline_net"].sum()),
        "skipped_original_loss_sum": float(skipped.loc[~skipped["baseline_win"], "baseline_net"].sum()),
        "new_entries": int(a["new_on_release"].sum()),
        "win_to_loss": int(a["win_to_loss"].sum()),
        "loss_to_win": int(a["loss_to_win"].sum()),
        "lost_original_winners": int(a["lost_original_winner"].sum()),
        "retained_original_winners": len(retained),
        "original_win_count": len(base_wins),
        "win_count_retention_ratio": len(retained) / len(base_wins) if len(base_wins) else np.nan,
        "original_win_profit_sum": float(original_win_sum),
        "retained_win_profit_sum": float(retained_profit_sum),
        "win_profit_retention_ratio": float(retained_profit_sum / original_win_sum) if original_win_sum else np.nan,
        "retained_same_id_baseline_sum": float(retained_same_base_sum),
        "retained_same_id_profit_ratio": float(retained_profit_sum / retained_same_base_sum) if retained_same_base_sum else np.nan,
        "baseline_fast_losses": len(base_fast_ids),
        "avoided_baseline_fast_losses": len(base_fast_ids - cand_fast_ids),
        "new_fast_losses": len(cand_fast_ids - base_fast_ids),
        "candidate_fast_losses": len(cand_fast_ids),
        "baseline_win_rate": baseline_summary["win_rate"],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive-root", default="data/research/archives/H37/reg")
    ap.add_argument("--output", default=str(OUT))
    args = ap.parse_args()
    regime.OUT = Path(args.archive_root)
    h = load_h4("BTCUSDT").loc[:END].copy()
    if len(h) != 20504 or h.index.min() != pd.Timestamp("2017-08-17 04:00:00") or h.index.max() != pd.Timestamp(END):
        raise ValueError(f"D40 数据范围不符：{len(h)} {h.index.min()} {h.index.max()}")
    d = prepare(h)
    entries = build_entries(h)
    warm = np.arange(len(h)) >= WARMUP
    base_flags = d["flags"].astype(bool).copy()
    raw_union = ((entries["A1"] | entries["A6"]).to_numpy(dtype=bool) & warm)
    assert np.array_equal(base_flags, raw_union)
    assert base_flags.sum() == 103

    taker = (h["taker_base"] / h["volume"]).astype(float)
    taker_prev = taker.shift(1)
    a1_raw = entries["A1"].to_numpy(dtype=bool) & base_flags
    a6_raw = entries["A6"].to_numpy(dtype=bool) & base_flags
    a1_pass = a1_raw & (taker > 0.5).to_numpy(dtype=bool) & (taker_prev > 0.5).fillna(False).to_numpy(dtype=bool)
    a1_fail = a1_raw & ~a1_pass
    cand_flags = (a1_pass | a6_raw).astype(bool)
    same_bar_a1_fail_a6_pass = int((a1_fail & a6_raw).sum())
    assert a6_raw.sum() == 16

    d_base = dict(d); d_base["flags"] = base_flags
    d_cand = dict(d); d_cand["flags"] = cand_flags

    base_t, base_path = replay(d_base, signal_low=False, reason="收盘跌破SMA20")
    cand_t, cand_path = replay(d_cand, signal_low=False, reason="收盘跌破SMA20")
    base_ref, base_ref_path = run_trades(d, "E0")
    assert len(base_t) == 103 and int((base_t["net"] > 0).sum()) == 45
    assert np.array_equal(base_t["p"].to_numpy(), base_ref["p"].to_numpy())
    assert np.allclose(base_t["bars"].to_numpy(), base_ref["bars"].to_numpy())
    assert np.allclose(base_t["net"].to_numpy(), base_ref["net"].to_numpy())

    base_full = summarize(base_t, base_path, h)
    cand_full = summarize(cand_t, cand_path, h)
    assert len(base_t) == 103 and int(base_t["closed"].sum()) == 103

    seg_mask = np.asarray(h.index >= START_2022)
    d_base_seg = dict(d); d_base_seg["flags"] = base_flags & seg_mask
    d_cand_seg = dict(d); d_cand_seg["flags"] = cand_flags & seg_mask
    base_seg_t, base_seg_path = replay(d_base_seg, signal_low=False, reason="收盘跌破SMA20")
    cand_seg_t, cand_seg_path = replay(d_cand_seg, signal_low=False, reason="收盘跌破SMA20")
    base_seg = summarize(base_seg_t, base_seg_path, h, start=START_2022)
    cand_seg = summarize(cand_seg_t, cand_seg_path, h, start=START_2022)
    assert len(base_seg_t) == 52

    a_full = align(base_t, cand_t, h, entries, base_flags, cand_flags, "full")
    a_seg = align(base_seg_t, cand_seg_t, h, entries, base_flags, cand_flags, "2022_2026")
    sum_full = alignment_summary(a_full, base_full)
    sum_seg = alignment_summary(a_seg, base_seg)

    targets = []
    for scope, base_row, cand_row, a_sum, full_sum in [
        ("full", base_full, cand_full, sum_full, sum_full),
        ("2022_2026", base_seg, cand_seg, sum_seg, sum_full),
    ]:
        targets.append({
            "scope": scope,
            "baseline_win_rate": base_row["win_rate"], "candidate_win_rate": cand_row["win_rate"],
            "win_rate_gt_baseline_same_period": bool(cand_row["win_rate"] > base_row["win_rate"]),
            "payoff": cand_row["payoff"], "payoff_ge1": bool(cand_row["payoff"] >= 1),
            "sharpe": cand_row["sharpe"], "sharpe_gt1": bool(cand_row["sharpe"] > 1),
            "lost_original_45_winners_full": full_sum["lost_original_winners"],
            "lost_original_45_le4": bool(full_sum["lost_original_winners"] <= 4),
            "lost_same_period_winners": a_sum["lost_original_winners"],
            "win_rate_ge50_reference_only": bool(cand_row["win_rate"] >= 0.50),
            "target_pass": bool(cand_row["win_rate"] > base_row["win_rate"] and cand_row["payoff"] >= 1
                                and cand_row["sharpe"] > 1 and full_sum["lost_original_winners"] <= 4),
        })
    target_df = pd.DataFrame(targets)

    # 复核 H37-LIVE-W 的事后第 20 条：近 20 根涨幅 >=15% 跳过。
    ret20 = (h["close"] / h["close"].shift(20) - 1) * 100
    keep_ret20 = (ret20 < 15).fillna(False).to_numpy(dtype=bool)
    ret_full_flags = base_flags & keep_ret20
    ret_seg_flags = base_flags & keep_ret20 & seg_mask
    d_ret_full = dict(d); d_ret_full["flags"] = ret_full_flags
    d_ret_seg = dict(d); d_ret_seg["flags"] = ret_seg_flags
    ret_full_t, ret_full_path = replay(d_ret_full, signal_low=False, reason="收盘跌破SMA20")
    ret_seg_t, ret_seg_path = replay(d_ret_seg, signal_low=False, reason="收盘跌破SMA20")
    ret_full_sum = summarize(ret_full_t, ret_full_path, h)
    ret_seg_sum = summarize(ret_seg_t, ret_seg_path, h, start=START_2022)
    ret_align_full = align(base_t, ret_full_t, h, entries, base_flags, ret_full_flags, "full")
    ret_align_seg = align(base_seg_t, ret_seg_t, h, entries, base_flags, ret_seg_flags, "2022_2026")
    ret_as_full = alignment_summary(ret_align_full, base_full)
    ret_as_seg = alignment_summary(ret_align_seg, base_seg)
    ret20_rows = []
    for scope, base_row, cand_row, a_global, a_local in [
        ("full", base_full, ret_full_sum, ret_as_full, ret_as_full),
        ("2022_2026", base_seg, ret_seg_sum, ret_as_full, ret_as_seg),
    ]:
        ret20_rows.append({
            "scope": scope,
            **cand_row,
            "win_rate_gt_baseline": bool(cand_row["win_rate"] > base_row["win_rate"]),
            "payoff_ge1": bool(cand_row["payoff"] >= 1),
            "sharpe_gt1": bool(cand_row["sharpe"] > 1),
            "lost_original_45_winners": a_global["lost_original_winners"],
            "lost_original_45_le4": bool(a_global["lost_original_winners"] <= 4),
            "lost_same_period_winners": a_local["lost_original_winners"],
            "target_pass_same_four_criteria": bool(
                cand_row["win_rate"] > base_row["win_rate"] and cand_row["payoff"] >= 1
                and cand_row["sharpe"] > 1 and a_global["lost_original_winners"] <= 4
            ),
        })
    ret20_df = pd.DataFrame(ret20_rows)
    if WINFLOW_RULES.exists():
        saved = pd.read_csv(WINFLOW_RULES)
        saved = saved.loc[saved["name"] == "skip_ret20_ge15"].iloc[0]
        assert abs(ret_full_sum["payoff"] - float(saved["payoff"])) < 1e-12
        assert abs(ret_full_sum["mean_net"] - float(saved["mean_net"])) < 1e-12

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    summary_full = pd.DataFrame([
        {"scope": "full", "rule": "baseline", **base_full},
        {"scope": "full", "rule": "H37-BUYFLOW", **cand_full},
    ])
    summary_seg = pd.DataFrame([
        {"scope": "2022_2026", "rule": "baseline", **base_seg},
        {"scope": "2022_2026", "rule": "H37-BUYFLOW", **cand_seg},
    ])
    alignment_summary_df = pd.DataFrame([
        {"scope": "full", **sum_full},
        {"scope": "2022_2026", **sum_seg},
    ])
    fast_loss = pd.DataFrame([
        {"scope": "full", **{k: sum_full[k] for k in [
            "baseline_fast_losses", "avoided_baseline_fast_losses", "new_fast_losses", "candidate_fast_losses"]}},
        {"scope": "2022_2026", **{k: sum_seg[k] for k in [
            "baseline_fast_losses", "avoided_baseline_fast_losses", "new_fast_losses", "candidate_fast_losses"]}},
    ])
    summary_full.to_csv(out / "summary_full.csv", index=False)
    summary_seg.to_csv(out / "summary_2022_2026.csv", index=False)
    alignment_summary_df.to_csv(out / "alignment_summary.csv", index=False)
    a_full.to_csv(out / "alignment_full.csv", index=False)
    a_seg.to_csv(out / "alignment_2022_2026.csv", index=False)
    fast_loss.to_csv(out / "fast_loss_summary.csv", index=False)
    target_df.to_csv(out / "targets.csv", index=False)
    ret20_df.to_csv(out / "ret20_recheck.csv", index=False)
    pd.DataFrame(base_t).to_csv(out / "trades_baseline_full.csv", index=False)
    pd.DataFrame(cand_t).to_csv(out / "trades_buyflow_full.csv", index=False)
    pd.DataFrame(base_seg_t).to_csv(out / "trades_baseline_2022_2026.csv", index=False)
    pd.DataFrame(cand_seg_t).to_csv(out / "trades_buyflow_2022_2026.csv", index=False)
    summary = {
        "status": "审核版、历史事后验证、未验证、不改线上",
        "data_rows": len(h), "data_start": str(h.index.min()), "data_end": str(h.index.max()),
        "raw_base_signals": int(base_flags.sum()), "raw_a1": int(a1_raw.sum()), "raw_a6": int(a6_raw.sum()),
        "a1_pass": int(a1_pass.sum()), "a1_filtered": int(a1_fail.sum()),
        "same_bar_a1_fail_a6_pass": same_bar_a1_fail_a6_pass,
        "summary_full": summary_full.to_dict("records"),
        "summary_2022_2026": summary_seg.to_dict("records"),
        "alignment_summary": alignment_summary_df.to_dict("records"),
        "fast_loss": fast_loss.to_dict("records"),
        "targets": target_df.to_dict("records"),
        "ret20_recheck": ret20_df.to_dict("records"),
    }
    (out / "summary.json").write_text(json.dumps(json_clean(summary), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    pd.set_option("display.width", 300)
    pd.set_option("display.max_columns", 40)
    print("SUMMARY FULL")
    print(summary_full.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nSUMMARY 2022_2026")
    print(summary_seg.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nALIGNMENT")
    print(alignment_summary_df.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nFAST LOSS")
    print(fast_loss.to_string(index=False))
    print("\nTARGETS")
    print(target_df.to_string(index=False))
    print("\nRET20 RECHECK")
    print(ret20_df.to_string(index=False, float_format=lambda x: f"{x:.4f}"))


if __name__ == "__main__":
    main()
