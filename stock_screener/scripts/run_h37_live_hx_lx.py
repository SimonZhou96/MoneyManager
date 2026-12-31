"""H37-LIVE-HD/HX/LX：信号柱高低价诊断及两类附加提前退出。

规格见 docs/quant-research-h37-spec.md 与 docs/quant-research-h37-hd-hx-lx.md。
只读本地 D40 和独立扩展副本，不改原 D40、线上规则或生产配置。

用法（在 stock_screener 下）：
    PYTHONPATH=. python3 scripts/run_h37_live_hx_lx.py \
        --frozen-root /path/to/H37/reg \
        --archive-root /path/to/H37/reg_ext_20261231
"""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import run_h37_regime as regime
from scripts.run_h37_fakeout import load_h4, prepare
from scripts.run_h37_live_exits import json_clean, replay, summarize


EXPECTED_FROZEN_ROWS = 20504
EXPECTED_FROZEN_HASH = "0cc55522eb9bae4a8b15de7f1a76aaaee40851c16b6c606e8509305ac4768569"
END_OLD = "2026-12-28 00:00"
OLD_LAST_OPEN = pd.Timestamp("2026-12-28 00:00:00")
START_2022 = pd.Timestamp("2022-01-01 00:00:00")
COST = 0.0026
HALF = 0.0013
STOP = 0.08
OUT = Path(__file__).resolve().parents[2] / "docs/h37-hd-hx-lx"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def decorate(t: pd.DataFrame, h: pd.DataFrame, entries: pd.DataFrame, rule: str) -> pd.DataFrame:
    out = t.copy()
    out.insert(0, "rule", rule)
    p = out["p"].to_numpy()
    out.insert(1, "signal_time", h.index[p])
    out.insert(2, "entry_time", h.index[out["entry_bar"].to_numpy()])
    q = out["exit_trigger_bar"].to_numpy()
    closed = out["closed"].to_numpy(dtype=bool)
    stop = out["exit_reason"].to_numpy() == "8%止损"
    exit_time = []
    for qi, is_closed, is_stop in zip(q, closed, stop):
        if not is_closed:
            exit_time.append(h.index[-1])
        elif is_stop:
            exit_time.append(h.index[qi])
        else:
            exit_time.append(h.index[qi + 1])
    out.insert(out.columns.get_loc("exit_reason") + 1, "exit_time", exit_time)
    out["kind"] = np.where(entries["A6"].to_numpy()[p], "A6", "A1")
    out["win"] = out["closed"] & (out["net"] > 0)
    out["loss"] = out["closed"] & (out["net"] <= 0)
    out["fast_loss"] = out["closed"] & (out["bars"] <= 12) & (out["net"] <= 0)
    return out


def simulate_variant(d: dict, p: int, mode: str):
    o, l, c = d["o"], d["l"], d["c"]
    n = len(o)
    b = p + 1
    entry = o[b]
    stop = entry * (1 - STOP)
    sig_high = d["signal_high"][p]
    sig_low = d["signal_low"][p]
    armed = False
    for q in range(b, n - 1):
        if l[q] <= stop:
            return stop / entry - 1 - COST, q, "8%止损", True
        if d["ma"][q]:
            return o[q + 1] / entry - 1 - COST, q, "收盘跌破SMA20", True
        if mode == "HX":
            if armed and c[q] <= sig_high:
                return o[q + 1] / entry - 1 - COST, q, "跌回信号柱最高价", True
            if (not armed) and c[q] > sig_high and c[q] / entry - 1 - COST > 0:
                armed = True
        elif mode == "LX":
            if c[q] < sig_low:
                return o[q + 1] / entry - 1 - COST, q, "收盘跌破信号柱最低价", True
    return None


def replay_variant(d: dict, mode: str) -> tuple[pd.DataFrame, np.ndarray]:
    o, c = d["o"], d["c"]
    n = len(o)
    busy = -1
    rows = []
    path = np.full(n, np.nan)
    eq = 1.0
    for p in np.flatnonzero(d["flags"]):
        if p + 1 <= busy or p + 1 >= n:
            continue
        b = p + 1
        entry = o[b]
        res = simulate_variant(d, int(p), mode)
        if res is None:
            last = n - 1
            path[b:last] = eq * (c[b:last] / entry - HALF)
            path[last] = eq * (c[last] / entry - COST)
            rows.append({
                "p": int(p), "entry_bar": b, "exit_trigger_bar": last, "bars": last - int(p),
                "net": float(c[last] / entry - 1 - COST), "closed": False,
                "exit_reason": "期末未平（最后收盘估值）", "entry_price": entry,
                "exit_price": float(c[last]),
            })
            break
        net, q, reason, closed = res
        path[b:q] = eq * (c[b:q] / entry - HALF)
        eq *= 1 + net
        path[q] = eq
        rows.append({
            "p": int(p), "entry_bar": b, "exit_trigger_bar": int(q), "bars": int(q - int(p)),
            "net": float(net), "closed": closed, "exit_reason": reason,
            "entry_price": float(entry),
            "exit_price": float(entry * (1 - STOP) if reason == "8%止损" else o[q + 1]),
        })
        busy = int(q)
    return pd.DataFrame(rows), path


def trade_map(t: pd.DataFrame) -> dict[int, object]:
    return {int(r.p): r for r in t.itertuples(index=False)}


def hd_diagnose(base: pd.DataFrame, h: pd.DataFrame, entries: pd.DataFrame,
                hx: pd.DataFrame, hx_seg: pd.DataFrame, scope: str) -> pd.DataFrame:
    c, o, hi = h["close"], h["open"], h["high"].to_numpy()
    hx_map = trade_map(hx)
    rows = []
    for r in base.itertuples(index=False):
        p = int(r.p)
        b, q = int(r.entry_bar), int(r.exit_trigger_bar)
        if r.exit_reason == "8%止损":
            close_end = q - 1
        else:
            close_end = q
        first = None
        if close_end >= b:
            for i in range(b, close_end + 1):
                if c.iloc[i] > hi[p] and c.iloc[i] / r.entry_price - 1 - COST > 0:
                    first = i
                    break
        hit = first is not None
        mark_net = float(c.iloc[first] / r.entry_price - 1 - COST) if hit else np.nan
        next_open_net = float(o.iloc[first + 1] / r.entry_price - 1 - COST) if hit and first + 1 < len(h) else np.nan
        hx_row = hx_map.get(p)
        hx_net = float(hx_row.net) if hx_row is not None else np.nan
        rows.append({
            "scope": scope, "p": p, "signal_time": h.index[p],
            "kind": "A6" if entries["A6"].iloc[p] else "A1",
            "baseline_win": bool(r.net > 0), "baseline_net": float(r.net),
            "baseline_bars": int(r.bars), "baseline_exit_reason": r.exit_reason,
            "signal_high": float(hi[p]), "entry_price": float(r.entry_price),
            "hd_hit": hit, "first_hd_bar": first,
            "first_hd_time": h.index[first] if hit else pd.NaT,
            "first_hd_close": float(c.iloc[first]) if hit else np.nan,
            "hd_mark_net": mark_net, "hd_next_open_net": next_open_net,
            "hd_next_open_positive": bool(hit and np.isfinite(next_open_net) and next_open_net > 0),
            "hd_unrealizable_next_open": bool(hit and np.isfinite(next_open_net) and next_open_net <= 0),
            "hx_final_net": hx_net, "hx_final_positive": bool(hit and np.isfinite(hx_net) and hx_net > 0),
            "hd_unrealizable_under_hx": bool(hit and np.isfinite(hx_net) and hx_net <= 0),
        })
    return pd.DataFrame(rows)


def hd_summary(diag: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for label, sub in [
        ("losers", diag.loc[~diag["baseline_win"]]),
        ("winners", diag.loc[diag["baseline_win"]]),
        ("all", diag),
    ]:
        hit = sub.loc[sub["hd_hit"]]
        row = {
            "group": label, "n": len(sub), "hd_hit_n": len(hit),
            "hd_hit_rate": len(hit) / len(sub) if len(sub) else np.nan,
            "next_open_positive_n": int(hit["hd_next_open_positive"].sum()),
            "next_open_positive_rate": float(hit["hd_next_open_positive"].mean()) if len(hit) else np.nan,
            "next_open_nonpositive_n": int(hit["hd_unrealizable_next_open"].sum()),
            "hx_final_positive_n": int(hit["hx_final_positive"].sum()),
            "hx_final_nonpositive_n": int(hit["hd_unrealizable_under_hx"].sum()),
            "mean_mark_net": float(hit["hd_mark_net"].mean()) if len(hit) else np.nan,
            "mean_next_open_net": float(hit["hd_next_open_net"].mean()) if len(hit) else np.nan,
            "mean_next_open_minus_mark": float((hit["hd_next_open_net"] - hit["hd_mark_net"]).mean()) if len(hit) else np.nan,
            "mean_hx_final_net": float(hit["hx_final_net"].mean()) if len(hit) else np.nan,
        }
        rows.append(row)
    return pd.DataFrame(rows)


def align(base: pd.DataFrame, cand: pd.DataFrame, h: pd.DataFrame, scope: str) -> tuple[pd.DataFrame, dict]:
    base_map = trade_map(base)
    cand_map = trade_map(cand)
    all_p = sorted(set(base_map) | set(cand_map))
    rows = []
    for p in all_p:
        b, r = base_map.get(p), cand_map.get(p)
        base_exec, cand_exec = b is not None, r is not None
        bnet = float(b.net) if b is not None else np.nan
        cnet = float(r.net) if r is not None else np.nan
        rows.append({
            "scope": scope, "signal_id": p,
            "signal_time": h.index[p],
            "baseline_executed": base_exec, "candidate_executed": cand_exec,
            "baseline_net": bnet, "candidate_net": cnet,
            "baseline_win": bool(base_exec and bnet > 0),
            "candidate_win": bool(cand_exec and cnet > 0),
            "skipped": bool(base_exec and not cand_exec),
            "new_on_release": bool(cand_exec and not base_exec),
            "loss_to_win": bool(base_exec and cand_exec and bnet <= 0 and cnet > 0),
            "win_to_loss": bool(base_exec and cand_exec and bnet > 0 and cnet <= 0),
            "lost_original_winner": bool(base_exec and bnet > 0 and (not cand_exec or cnet <= 0)),
            "retained_original_winner": bool(base_exec and bnet > 0 and cand_exec and cnet > 0),
        })
    f = pd.DataFrame(rows)
    base_exec = f.loc[f["baseline_executed"]]
    sk = base_exec.loc[f.loc[base_exec.index, "skipped"]]
    base_wins = base_exec.loc[base_exec["baseline_win"]]
    retained = f.loc[f["retained_original_winner"]]
    retained_profit = retained["candidate_net"].sum()
    orig_sum = base_wins["baseline_net"].sum()
    retained_base = base_wins.loc[retained.index, "baseline_net"].sum()
    s = {
        "scope": scope, "baseline_n": len(base_exec), "candidate_n": int(f["candidate_executed"].sum()),
        "new_on_release": int(f["new_on_release"].sum()), "skipped": len(sk),
        "skipped_original_wins": int(sk["baseline_win"].sum()),
        "skipped_original_losses": int((~sk["baseline_win"]).sum()),
        "loss_to_win": int(f["loss_to_win"].sum()), "win_to_loss": int(f["win_to_loss"].sum()),
        "original_wins": len(base_wins), "retained_original_wins": len(retained),
        "lost_original_winners": int(f["lost_original_winner"].sum()),
        "original_win_profit_sum": float(orig_sum), "retained_win_profit_sum": float(retained_profit),
        "win_profit_retention_ratio": float(retained_profit / orig_sum) if orig_sum else np.nan,
        "same_id_profit_retention_ratio": float(retained_profit / retained_base) if retained_base else np.nan,
    }
    return f, s


def big_winner_rows(base: pd.DataFrame, cands: dict[str, pd.DataFrame], scope: str) -> tuple[pd.DataFrame, list[dict]]:
    base_sorted = base.sort_values("net", ascending=False).reset_index(drop=True)
    summaries, details = [], []
    for n in (5, 10):
        top = base_sorted.head(n)
        for name, cand in cands.items():
            cmap = trade_map(cand)
            cvals = [float(cmap[int(p)].net) if int(p) in cmap else 0.0 for p in top["p"]]
            deltas = [c - float(b) for c, b in zip(cvals, top["net"])]
            worst_i = int(np.argmin(deltas))
            summaries.append({
                "scope": scope, "candidate": name, "top_n": n,
                "baseline_profit_sum": float(top["net"].sum()), "candidate_profit_sum": float(sum(cvals)),
                "profit_change": float(sum(cvals) - top["net"].sum()),
                "candidate_positive_count": int(sum(v > 0 for v in cvals)),
                "worst_single_change": float(deltas[worst_i]),
                "worst_signal_time": str(top.iloc[worst_i]["signal_time"]),
            })
            for rank, (row, cv, d) in enumerate(zip(top.itertuples(index=False), cvals, deltas), 1):
                details.append({
                    "scope": scope, "candidate": name, "top_n": n, "rank": rank,
                    "p": int(row.p), "signal_time": row.signal_time,
                    "baseline_net": float(row.net), "candidate_net": cv,
                    "profit_change": d,
                })
    return pd.DataFrame(summaries), details


def latest_empty_row(rule: str) -> dict:
    return {"rule": rule, "raw_signals_after_d40": 0, "trades_after_d40": 0, "open_n": 0,
            "status": "无新信号/空仓"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--frozen-root", default="data/research/archives/H37/reg")
    ap.add_argument("--archive-root", default="data/research/archives/H37/reg_ext_20261231")
    ap.add_argument("--output", default=str(OUT))
    args = ap.parse_args()
    frozen_raw = Path(args.frozen_root) / "raw" / "4h.csv"
    ext_raw = Path(args.archive_root) / "raw" / "4h.csv"
    meta_path = Path(args.archive_root) / "metadata.json"
    frozen_hash_before = sha256(frozen_raw)
    assert frozen_hash_before == EXPECTED_FROZEN_HASH
    manifest = json.loads(meta_path.read_text())
    assert manifest["original_sha256_before"] == frozen_hash_before

    # 旧 D40：严格复现原 103 笔。
    regime.OUT = Path(args.frozen_root)
    h_old = load_h4("BTCUSDT").loc[:END_OLD].copy()
    assert len(h_old) == EXPECTED_FROZEN_ROWS and h_old.index.max() == OLD_LAST_OPEN
    d_old = prepare(h_old)
    base_old_t, base_old_path = replay(d_old, signal_low=False, reason="收盘跌破SMA20")
    old_stats = summarize(base_old_t, base_old_path, h_old)
    assert len(base_old_t) == 103 and int(base_old_t["net"].gt(0).sum()) == 45
    assert np.isclose(old_stats["mean_net"], 0.015843727064750946, atol=1e-9)
    assert np.isclose(old_stats["sharpe"], 0.9583289813396353, atol=1e-4)
    assert np.isclose(old_stats["max_drawdown"], -0.1802250328832936, atol=1e-6)

    # 扩展副本：原始 103 必须逐笔一致；新增柱后续若产生信号才进入最新样本。
    regime.OUT = Path(args.archive_root)
    h = load_h4("BTCUSDT").copy()
    expected_last = pd.Timestamp(manifest["latest_closed_open_utc"])
    if expected_last.tzinfo is not None:
        expected_last = expected_last.tz_convert(None)
    assert len(h) == manifest["extended_rows"] and h.index.max() == expected_last
    d = prepare(h)
    base_t, base_path = replay(d, signal_low=False, reason="收盘跌破SMA20")
    base_map = trade_map(base_t)
    for r in base_old_t.itertuples(index=False):
        r2 = base_map[int(r.p)]
        assert int(r2.bars) == int(r.bars) and np.isclose(r2.net, r.net, atol=1e-12)
    new_base = base_t.loc[base_t["p"] > int((h_old.index == OLD_LAST_OPEN).nonzero()[0][0])]
    assert new_base.empty, "unexpected new baseline trades after D40"

    # 高低价、HX 与 LX；每套从同一完整原始信号序列独立重放。
    d = prepare(h)
    d["signal_high"] = h["high"].to_numpy()
    d["signal_low"] = h["low"].to_numpy()
    rules = {"baseline": (base_t, base_path), "HX": None, "LX": None}
    for name, mode in [("HX", "HX"), ("LX", "LX")]:
        t, path = replay_variant(d, mode)
        rules[name] = (t, path)
        assert len(t) == 103 and int(t["closed"].sum()) == 103

    # 分段：2022-01-01 起使用相同的信号集合，从 1.0 独立开始。
    seg = np.asarray(h.index >= START_2022)
    d_seg = dict(d); d_seg["flags"] = d["flags"] & seg
    base_seg_t, base_seg_path = replay(d_seg, signal_low=False, reason="收盘跌破SMA20")
    seg_rules = {"baseline": (base_seg_t, base_seg_path)}
    for name, mode in [("HX", "HX"), ("LX", "LX")]:
        d2 = dict(d_seg); d2["flags"] = d["flags"] & seg
        seg_rules[name] = replay_variant(d2, mode)
    assert len(base_seg_t) == 52

    # 报告用的逐笔表与摘要。
    entries = None
    from scripts.run_h37_bottom import build_entries
    entries = build_entries(h)
    trades = {name: decorate(tt, h, entries, name) for name, (tt, _) in rules.items()}
    seg_trades = {name: decorate(tt, h, entries, name) for name, (tt, _) in seg_rules.items()}
    summary_full = pd.DataFrame([
        {"rule": name, **summarize(tt, path, h)} for name, (tt, path) in rules.items()
    ])
    summary_seg = pd.DataFrame([
        {"rule": name, **summarize(tt, path, h, start=START_2022)} for name, (tt, path) in seg_rules.items()
    ])

    # 最新样本：D40 最后 open_time 之后的新信号和新交易；当前预期为 0。
    cutoff_idx = int((h.index == OLD_LAST_OPEN).nonzero()[0][0])
    new_signal_idx = np.flatnonzero(d["flags"] & (np.arange(len(h)) > cutoff_idx))
    latest_rows = []
    for name, (tt, _) in rules.items():
        nt = tt.loc[tt["p"].isin(new_signal_idx)]
        row = {
            "rule": name, "raw_signals_after_d40": len(new_signal_idx), "trades_after_d40": len(nt),
            "open_n": int((~nt["closed"]).sum()) if len(nt) else 0,
            "status": "无新信号/空仓" if len(new_signal_idx) == 0 else "见逐笔",
        }
        if len(nt):
            row.update(summarize(nt, rules[name][1], h))
        latest_rows.append(row)
    latest = pd.DataFrame(latest_rows)

    # HD：旧 D40 原103的亏损/赢家分组，另列扩展后的最新样本。
    hx_full = trades["HX"]
    hx_seg = seg_trades["HX"]
    diag_old = hd_diagnose(base_old_t, h_old, build_entries(h_old), hx_full, hx_seg, "D40_original_103")
    assert len(diag_old) == 103
    diag_rows = [{"scope": "D40_original_103", **row} for row in hd_summary(diag_old).to_dict("records")]
    if len(new_signal_idx):
        new_base_dec = trades["baseline"].loc[trades["baseline"]["p"].isin(new_signal_idx)]
        diag_new = hd_diagnose(new_base_dec, h, entries, hx_full, hx_seg, "latest_after_D40")
        diag_rows += [{"scope": "latest_after_D40", **row} for row in hd_summary(diag_new).to_dict("records")]
        diag_latest = diag_new
    else:
        diag_latest = pd.DataFrame()
        for label in ["losers", "winners", "all"]:
            diag_rows.append({"scope": "latest_after_D40", "group": label, "n": 0,
                              "hd_hit_n": 0, "hd_hit_rate": np.nan, "next_open_positive_n": 0,
                              "next_open_positive_rate": np.nan, "next_open_nonpositive_n": 0,
                              "hx_final_positive_n": 0, "hx_final_nonpositive_n": 0,
                              "mean_mark_net": np.nan, "mean_next_open_net": np.nan,
                              "mean_next_open_minus_mark": np.nan, "mean_hx_final_net": np.nan})
    hd_summary_df = pd.DataFrame(diag_rows)

    # 与基准信号 ID 对齐。
    align_summaries, align_details = [], []
    for name in ["HX", "LX"]:
        a, s = align(trades["baseline"], trades[name], h, "full")
        s = {"candidate": name, **s}
        align_summaries.append(s); align_details.append(a.assign(candidate=name))
        a2, s2 = align(seg_trades["baseline"], seg_trades[name], h, "2022_2026")
        s2 = {"candidate": name, **s2}
        align_summaries.append(s2); align_details.append(a2.assign(candidate=name))
    alignment_summary = pd.DataFrame(align_summaries)
    alignment_detail = pd.concat(align_details, ignore_index=True)

    big_full, detail_full = big_winner_rows(trades["baseline"], {"HX": trades["HX"], "LX": trades["LX"]}, "full")
    big_seg, detail_seg = big_winner_rows(seg_trades["baseline"],
                                          {"HX": seg_trades["HX"], "LX": seg_trades["LX"]}, "2022_2026")
    big_summary = pd.concat([big_full, big_seg], ignore_index=True)
    big_detail = pd.DataFrame(detail_full + detail_seg)

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    manifest_out = {**manifest, "original_sha256_verified_after": sha256(frozen_raw),
                    "original_hash_matches": sha256(frozen_raw) == EXPECTED_FROZEN_HASH,
                    "baseline_old_stats": old_stats, "latest_raw_signals": len(new_signal_idx)}
    (out / "data_manifest.json").write_text(json.dumps(manifest_out, ensure_ascii=False, indent=2, default=float), encoding="utf-8")
    summary_full.to_csv(out / "summary_full.csv", index=False)
    summary_seg.to_csv(out / "summary_2022_2026.csv", index=False)
    latest.to_csv(out / "summary_latest_after_d40.csv", index=False)
    hd_summary_df.to_csv(out / "hd_diagnostic.csv", index=False)
    diag_old.to_csv(out / "hd_trades_d40_original_103.csv", index=False)
    if len(diag_latest):
        diag_latest.to_csv(out / "hd_trades_latest_after_d40.csv", index=False)
    alignment_summary.to_csv(out / "alignment_summary.csv", index=False)
    alignment_detail.to_csv(out / "alignment_detail.csv", index=False)
    big_summary.to_csv(out / "big_winner_summary.csv", index=False)
    big_detail.to_csv(out / "big_winner_detail.csv", index=False)
    pd.concat(trades.values(), ignore_index=True).to_csv(out / "trades_full.csv", index=False)
    pd.concat(seg_trades.values(), ignore_index=True).to_csv(out / "trades_2022_2026.csv", index=False)

    summary = {
        "status": "审核版、历史事后探索、未验证、不改线上",
        "data_manifest": manifest_out,
        "summary_full": summary_full.to_dict("records"),
        "summary_2022_2026": summary_seg.to_dict("records"),
        "latest_after_d40": latest.to_dict("records"),
        "hd_diagnostic": hd_summary_df.to_dict("records"),
        "alignment_summary": alignment_summary.to_dict("records"),
        "big_winner_summary": big_summary.to_dict("records"),
    }
    (out / "summary.json").write_text(json.dumps(json_clean(summary), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    pd.set_option("display.width", 320); pd.set_option("display.max_columns", 40)
    print("MANIFEST", json.dumps(manifest_out, ensure_ascii=False, default=float))
    print("\nFULL\n", summary_full.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\n2022_2026\n", summary_seg.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nHD\n", hd_summary_df.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nALIGNMENT\n", alignment_summary.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nBIG WINNERS\n", big_summary.to_string(index=False, float_format=lambda x: f"{x:.4f}"))


if __name__ == "__main__":
    main()
