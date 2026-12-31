"""H37-LIVE-W：线上生效版胜率拆分和 28 条单条件入场过滤。

规格与结果见 docs/quant-research-h37-winrate.md。只读本地 D40，不改线上规则。

用法（在 stock_screener 下）：
    PYTHONPATH=. python3 scripts/run_h37_live_winrate.py \
        --archive-root /path/to/MoneyManager/stock_screener/data/research/archives/H37/reg
"""

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import sparse

from scripts import run_h37_regime as regime
from scripts.run_h37_bottom import build_entries
from scripts.run_h37_fakeout import load_h4, prepare, run_trades
from scripts.run_h37_oos import sharpe
from scripts.run_h37_regime import ema, macd


END = "2026-12-28 00:00"
WARMUP = 300
COST = 0.0026
HALF_COST = 0.0013
STOP_NET = -0.08 - COST
SEED = 37
RANDOM_DRAWS = 5000
TARGET_MEAN = 0.0165
OUT = Path(__file__).resolve().parents[2] / "docs/h37-winrate"


def basic_stats(t: pd.DataFrame) -> dict:
    r = t["net"].to_numpy()
    if len(r) == 0:
        return {"n": 0, "wins": 0, "losses": 0, "win_rate": np.nan, "avg_win": np.nan,
                "avg_loss": np.nan, "payoff": np.nan, "mean_net": np.nan, "compound": np.nan}
    wins, losses = r[r > 0], r[r <= 0]
    return {
        "n": len(r),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(r),
        "avg_win": wins.mean() if len(wins) else np.nan,
        "avg_loss": losses.mean() if len(losses) else np.nan,
        "payoff": wins.mean() / abs(losses.mean()) if len(wins) and len(losses) else np.nan,
        "mean_net": r.mean(),
        "compound": np.prod(1 + r) - 1,
    }


def curve_stats(path: np.ndarray, index: pd.DatetimeIndex, start=None) -> dict:
    curve = pd.Series(np.asarray(path), index=index).ffill().fillna(1.0)
    curve = curve.loc[start:] if start is not None else curve.iloc[WARMUP:]
    if len(curve) < 2:
        return {"sharpe": np.nan, "max_drawdown": np.nan}
    daily = curve.resample("D").last().dropna().pct_change().dropna()
    sh = float(daily.mean() / daily.std() * np.sqrt(365)) if daily.std() > 0 else np.nan
    return {"sharpe": sh, "max_drawdown": float((curve / curve.cummax() - 1).min())}


def group_row(dimension: str, group: str, t: pd.DataFrame) -> dict:
    return {"dimension": dimension, "group": group, **basic_stats(t)}


def make_trade_details(h: pd.DataFrame, d: dict, t: pd.DataFrame, feature_frame: pd.DataFrame,
                       entries: pd.DataFrame) -> pd.DataFrame:
    p = t["p"].to_numpy()
    q = p + t["bars"].to_numpy()
    net = t["net"].to_numpy()
    o, c = h["open"].to_numpy(), h["close"].to_numpy()
    out = pd.DataFrame({
        "signal_time": h.index[p],
        "entry_time": h.index[p + 1],
        "entry_price": o[p + 1],
        "exit_signal_time": h.index[q],
        "bars": t["bars"].to_numpy(),
        "kind": np.where(entries["A6"].to_numpy()[p], "A6", "A1"),
        "net": net,
        "win": net > 0,
    })
    is_stop = np.isclose(net, STOP_NET, atol=1e-12)
    out["exit_reason"] = np.where(is_stop, "8%止损", "收盘跌破SMA20")
    exit_time, exit_price = [], []
    for pi, qi, stop in zip(p, q, is_stop):
        if stop:
            exit_time.append(h.index[qi])
            exit_price.append(o[pi + 1] * (1 - 0.08))
        else:
            if qi + 1 >= len(h):
                raise ValueError("均线离场缺少下一根开盘价")
            exit_time.append(h.index[qi + 1])
            exit_price.append(o[qi + 1])
    out["exit_time"] = exit_time
    out["exit_price"] = exit_price
    out["fake_breakout"] = (out["bars"] <= 12) & (out["net"] <= 0)
    for col in feature_frame.columns:
        out[col] = feature_frame[col].to_numpy()[p]
    return out


def make_entry_conditions(trades: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for col in ["up_streak", "ret20_pct", "ret50_pct", "dist_ema50_pct", "ema50_slope20_pct"]:
        if col == "up_streak":
            labels = pd.cut(trades[col], [-np.inf, 0, 1, 2, np.inf], labels=["0", "1", "2", ">=3"])
        else:
            ranks = trades[col].rank(method="first")
            labels = pd.qcut(ranks, 4, labels=["Q1", "Q2", "Q3", "Q4"])
        for label, group in trades.groupby(labels, observed=True):
            rows.append({"feature": col, "bin": str(label), **basic_stats(group)})
    return pd.DataFrame(rows)


def mask(values: pd.Series, op) -> np.ndarray:
    return op(values).fillna(False).to_numpy(dtype=bool)


def build_rules(h: pd.DataFrame, d: dict, entries: pd.DataFrame, feats: dict) -> list[dict]:
    flags = d["flags"]
    a1 = entries["A1"].to_numpy(dtype=bool) & flags
    a6 = entries["A6"].to_numpy(dtype=bool) & flags
    rules = []

    def add(name: str, family: str, condition: str, keep: np.ndarray, threshold=None):
        rules.append({"name": name, "family": family, "condition": condition,
                      "threshold": threshold, "keep": np.asarray(keep, dtype=bool)})

    add("only_A6", "branch", "去掉 A1，仅留 A6", a6)
    add("only_A1", "branch", "去掉 A6，仅留 A1", a1)
    add("keep_taker_gt50", "existing_threshold", "保留买盘占比 >50%", mask(feats["taker"], lambda x: x > 0.5))
    add("keep_taker_le50", "existing_threshold", "保留买盘占比 <=50%", mask(feats["taker"], lambda x: x <= 0.5))
    add("keep_macd_ge0", "existing_indicator", "保留 MACD 柱 >=0", mask(feats["macd_hist"], lambda x: x >= 0))
    add("keep_macd_lt0", "existing_indicator", "保留 MACD 柱 <0", mask(feats["macd_hist"], lambda x: x < 0))
    add("keep_close_ge_ema50", "existing_indicator", "保留收盘 >= EMA50",
        mask(feats["close_vs_ema50"], lambda x: x >= 0))
    add("keep_close_lt_ema50", "existing_indicator", "保留收盘 < EMA50", mask(feats["close_vs_ema50"], lambda x: x < 0))
    add("keep_sma20_ge_ema50", "existing_indicator", "保留 SMA20 >= EMA50", mask(feats["sma20_vs_ema50"], lambda x: x >= 0))
    add("keep_sma20_lt_ema50", "existing_indicator", "保留 SMA20 < EMA50", mask(feats["sma20_vs_ema50"], lambda x: x < 0))
    add("keep_ema50_up20", "existing_indicator", "保留 EMA50 较 20 根前不下降", mask(feats["ema50_slope20_pct"], lambda x: x >= 0))
    add("keep_ema50_down20", "existing_indicator", "保留 EMA50 较 20 根前下降", mask(feats["ema50_slope20_pct"], lambda x: x < 0))
    add("keep_ret20_ge0", "price_change", "保留近 20 根涨跌幅 >=0", mask(feats["ret20_pct"], lambda x: x >= 0))
    add("keep_ret20_lt0", "price_change", "保留近 20 根涨跌幅 <0", mask(feats["ret20_pct"], lambda x: x < 0))
    add("keep_ret50_ge0", "price_change", "保留近 50 根涨跌幅 >=0", mask(feats["ret50_pct"], lambda x: x >= 0))
    add("keep_ret50_lt0", "price_change", "保留近 50 根涨跌幅 <0", mask(feats["ret50_pct"], lambda x: x < 0))
    add("skip_streak_ge3", "price_pattern", "连续 3 根上涨收盘时跳过", mask(feats["up_streak"], lambda x: x < 3), 3)
    add("skip_streak_ge4", "price_pattern", "连续 4 根上涨收盘时跳过", mask(feats["up_streak"], lambda x: x < 4), 4)
    add("skip_ret20_ge10", "threshold", "近 20 根涨幅达到 10% 时跳过", mask(feats["ret20_pct"], lambda x: x < 10), 10.0)
    add("skip_ret20_ge15", "threshold", "近 20 根涨幅达到 15% 时跳过", mask(feats["ret20_pct"], lambda x: x < 15), 15.0)
    add("skip_ret50_ge10", "threshold", "近 50 根涨幅达到 10% 时跳过", mask(feats["ret50_pct"], lambda x: x < 10), 10.0)
    add("skip_ret50_ge15", "threshold", "近 50 根涨幅达到 15% 时跳过", mask(feats["ret50_pct"], lambda x: x < 15), 15.0)
    add("skip_dist_ema50_ge5", "threshold", "收盘高于 EMA50 达到 5% 时跳过", mask(feats["dist_ema50_pct"], lambda x: x < 5), 5.0)
    add("skip_dist_ema50_ge10", "threshold", "收盘高于 EMA50 达到 10% 时跳过", mask(feats["dist_ema50_pct"], lambda x: x < 10), 10.0)
    add("skip_range_pos20_ge90", "threshold", "收盘位于近 20 根区间位置达到 90% 时跳过",
        mask(feats["range_pos20"], lambda x: x < 0.90), 0.90)
    add("skip_range_pos20_ge95", "threshold", "收盘位于近 20 根区间位置达到 95% 时跳过",
        mask(feats["range_pos20"], lambda x: x < 0.95), 0.95)
    add("skip_ema50_slope_ge1", "threshold", "EMA50 近 20 根涨幅达到 1% 时跳过",
        mask(feats["ema50_slope20_pct"], lambda x: x < 1), 1.0)
    add("skip_ema50_slope_ge2", "threshold", "EMA50 近 20 根涨幅达到 2% 时跳过",
        mask(feats["ema50_slope20_pct"], lambda x: x < 2), 2.0)
    assert len(rules) == 28
    return rules


def replay_rule(d: dict, keep: np.ndarray, base: pd.DataFrame, base_stats: dict, h: pd.DataFrame) -> tuple[dict, pd.DataFrame, np.ndarray]:
    d2 = dict(d)
    d2["flags"] = d["flags"] & keep
    t, path = run_trades(d2, "E0")
    removed = base.loc[~base["p"].isin(t["p"])]
    new_trades = t.loc[~t["p"].isin(base["p"])]
    stats = basic_stats(t)
    cstats = curve_stats(path, h.index)
    row = {
        **stats,
        "removed": len(removed),
        "removed_wins": int((removed["net"] > 0).sum()),
        "removed_losses": int((removed["net"] <= 0).sum()),
        "new_trades": len(new_trades),
        **cstats,
        "delta_mean": stats["mean_net"] - base_stats["mean_net"],
        "delta_sharpe": cstats["sharpe"] - base_stats["sharpe"],
        "delta_max_drawdown": cstats["max_drawdown"] - base_stats["max_drawdown"],
    }
    row["qualifies"] = bool(row["mean_net"] >= TARGET_MEAN and row["sharpe"] > 1.0)
    row["target_skip"] = bool(8 <= row["removed"] <= 10)
    return row, t, path


def trade_contributions(h: pd.DataFrame, t: pd.DataFrame) -> sparse.csr_matrix:
    """每笔交易对预热后逐根对数净值的贡献；列是交易，行是从 WARMUP 起的 K 线。"""
    c, o = h["close"].to_numpy(), h["open"].to_numpy()
    rows, cols, vals = [], [], []
    n_rows = len(h) - WARMUP
    for j, row in enumerate(t.itertuples(index=False)):
        p, bars, net = int(row.p), int(row.bars), float(row.net)
        b, q = p + 1, p + bars
        assert b >= WARMUP
        entry = o[b]
        prev = 1.0
        for i in range(b, q + 1):
            rel = 1.0 + net if i == q else c[i] / entry - HALF_COST
            step = rel / prev
            assert step > 0
            rows.append(i - WARMUP)
            cols.append(j)
            vals.append(np.log(step))
            prev = rel
    return sparse.csr_matrix((vals, (rows, cols)), shape=(n_rows, len(t)))


def metrics_from_log_steps(log_steps: np.ndarray, day_ends: np.ndarray, net: np.ndarray) -> dict:
    cum = np.cumsum(log_steps)
    eq = np.exp(cum)
    maxdd = float((eq / np.maximum.accumulate(eq) - 1).min())
    ends = cum[day_ends]
    daily = np.expm1(np.diff(ends))
    sh = float(daily.mean() / daily.std() * np.sqrt(365)) if daily.std() > 0 else np.nan
    return {"sharpe": sh, "max_drawdown": maxdd, "compound": float(np.prod(1 + net) - 1)}


def random_comparison(contrib: sparse.csr_matrix, base: pd.DataFrame, day_ends: np.ndarray,
                      candidate: dict, n_draws: int = RANDOM_DRAWS) -> dict:
    rng = np.random.default_rng(SEED)
    n_trades = len(base)
    keep_n = int(candidate["n"])
    rand = {key: np.empty(n_draws) for key in ["mean_net", "win_rate", "compound", "sharpe", "max_drawdown"]}
    chunk = 100
    net = base["net"].to_numpy()
    win = base["win"].to_numpy()
    dense_t = contrib.T.tocsr()
    pos = 0
    while pos < n_draws:
        m = min(chunk, n_draws - pos)
        chosen = np.empty((m, keep_n), dtype=np.int32)
        for i in range(m):
            chosen[i] = rng.choice(n_trades, keep_n, replace=False)
        weights = np.zeros((m, n_trades), dtype=float)
        np.put_along_axis(weights, chosen, 1.0, axis=1)
        log_steps = weights @ dense_t
        cum = np.cumsum(log_steps, axis=1)
        eq = np.exp(cum)
        rand["max_drawdown"][pos:pos + m] = (eq / np.maximum.accumulate(eq, axis=1) - 1).min(axis=1)
        ends = cum[:, day_ends]
        daily = np.expm1(np.diff(ends, axis=1))
        rand["sharpe"][pos:pos + m] = daily.mean(axis=1) / daily.std(axis=1) * np.sqrt(365)
        rand["mean_net"][pos:pos + m] = net[chosen].mean(axis=1)
        rand["win_rate"][pos:pos + m] = win[chosen].mean(axis=1)
        rand["compound"][pos:pos + m] = np.prod(1 + net[chosen], axis=1) - 1
        pos += m
    return {
        "random_n": n_draws,
        "seed": SEED,
        "keep_n": keep_n,
        "mean_q05": float(np.quantile(rand["mean_net"], 0.05)),
        "mean_q50": float(np.quantile(rand["mean_net"], 0.50)),
        "mean_q95": float(np.quantile(rand["mean_net"], 0.95)),
        "mean_p_random_ge": float((rand["mean_net"] >= candidate["mean_net"]).mean()),
        "win_q50": float(np.quantile(rand["win_rate"], 0.50)),
        "win_p_random_ge": float((rand["win_rate"] >= candidate["win_rate"]).mean()),
        "compound_q50": float(np.quantile(rand["compound"], 0.50)),
        "compound_p_random_ge": float((rand["compound"] >= candidate["compound"]).mean()),
        "sharpe_q05": float(np.quantile(rand["sharpe"], 0.05)),
        "sharpe_q50": float(np.quantile(rand["sharpe"], 0.50)),
        "sharpe_q95": float(np.quantile(rand["sharpe"], 0.95)),
        "sharpe_p_random_ge": float((rand["sharpe"] >= candidate["sharpe"]).mean()),
        "maxdd_q50": float(np.quantile(rand["max_drawdown"], 0.50)),
        "maxdd_p_random_le": float((rand["max_drawdown"] <= candidate["max_drawdown"]).mean()),
    }


def yearly_table(trades: pd.DataFrame, label: str) -> pd.DataFrame:
    rows = []
    for year, group in trades.groupby(trades["entry_time"].dt.year):
        rows.append({"candidate": label, "year": int(year), **basic_stats(group)})
    return pd.DataFrame(rows)


def expanding_walkforward(trades: pd.DataFrame, rules: list[dict]) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    years = [2022, 2023, 2024, 2025, 2026]
    p = trades["p"].to_numpy()
    entry_year = trades["entry_time"].dt.year.to_numpy()
    rows, kept_parts = [], []
    for test_year in years:
        train_mask = entry_year < test_year
        test_mask = entry_year == test_year
        choices = []
        for idx, rule in enumerate(rules):
            keep = rule["keep"][p]
            kept_train = trades.loc[train_mask & keep]
            removed_frac = 1 - len(kept_train) / max(1, int(train_mask.sum()))
            eligible = len(kept_train) >= 20 and 0.05 <= removed_frac <= 0.20
            choices.append({
                "idx": idx, "name": rule["name"], "train_n": len(kept_train), "train_removed_frac": removed_frac,
                "train_mean": kept_train["net"].mean() if len(kept_train) else np.nan, "eligible": eligible,
            })
        pool = [c for c in choices if c["eligible"]]
        if not pool:
            pool = [c for c in choices if c["train_n"] >= 20]
        chosen = sorted(pool, key=lambda c: (c["train_mean"], -c["train_removed_frac"], -c["idx"]), reverse=True)[0]
        rule = rules[chosen["idx"]]
        keep_test = rule["keep"][p] & test_mask
        kept_test = trades.loc[keep_test]
        base_test = trades.loc[test_mask]
        removed_test = trades.loc[test_mask & ~rule["keep"][p]]
        rows.append({
            "test_year": test_year,
            "train_end_year": test_year - 1,
            "eligible_rules": len([c for c in choices if c["eligible"]]),
            "selected_rule": chosen["name"],
            "selected_condition": rule["condition"],
            "train_n": chosen["train_n"],
            "train_removed_frac": chosen["train_removed_frac"],
            "train_mean": chosen["train_mean"],
            "baseline_n": len(base_test),
            "baseline_mean": base_test["net"].mean(),
            "kept_n": len(kept_test),
            "removed_n": len(removed_test),
            "removed_wins": int((removed_test["net"] > 0).sum()),
            "removed_losses": int((removed_test["net"] <= 0).sum()),
            "kept_wins": int((kept_test["net"] > 0).sum()),
            "kept_win_rate": (kept_test["net"] > 0).mean() if len(kept_test) else np.nan,
            "kept_mean": kept_test["net"].mean() if len(kept_test) else np.nan,
            "kept_compound": np.prod(1 + kept_test["net"]) - 1 if len(kept_test) else np.nan,
        })
        kept_parts.append(kept_test.assign(selected_rule=chosen["name"]))
    wf = pd.DataFrame(rows)
    oos = pd.concat(kept_parts, ignore_index=True)
    return wf, oos, {"start_year": years[0], "end_year": years[-1]}


def make_features(h: pd.DataFrame) -> dict[str, pd.Series]:
    c = h["close"]
    sma20 = c.rolling(20).mean()
    ema50 = ema(c, 50)
    _, hist = macd(c)
    up = (c > c.shift()).astype(int)
    streak = up.groupby((up == 0).cumsum()).cumsum()
    hi20 = h["high"].rolling(20).max()
    lo20 = h["low"].rolling(20).min()
    return {
        "close": c,
        "sma20": sma20,
        "ema50": ema50,
        "macd_hist": hist,
        "taker": h["taker_base"] / h["volume"],
        "up_streak": streak.astype(float),
        "ret20_pct": (c / c.shift(20) - 1) * 100,
        "ret50_pct": (c / c.shift(50) - 1) * 100,
        "dist_ema50_pct": (c / ema50 - 1) * 100,
        "ema50_slope20_pct": (ema50 / ema50.shift(20) - 1) * 100,
        "range_pos20": (c - lo20) / (hi20 - lo20),
        "close_vs_ema50": (c / ema50 - 1) * 100,
        "sma20_vs_ema50": (sma20 / ema50 - 1) * 100,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive-root", default="data/research/archives/H37/reg",
                    help="含 raw/4h.csv 的本地 H37/reg 归档目录")
    args = ap.parse_args()
    regime.OUT = Path(args.archive_root)
    h = load_h4("BTCUSDT").loc[:END].copy()
    if len(h) != 20504 or h.index.min() != pd.Timestamp("2017-08-17 04:00:00") or h.index.max() != pd.Timestamp(END):
        raise ValueError(f"D40 与已登记规格不一致：{len(h)} 行，{h.index.min()} 至 {h.index.max()}")

    d = prepare(h)
    entries = build_entries(h)
    base, base_path = run_trades(d, "E0")
    base_trades = basic_stats(base)
    base_curve = curve_stats(base_path, h.index)
    baseline_stats = {**base_trades, **base_curve}
    assert len(base) == 103 and base_trades["wins"] == 45 and base_trades["losses"] == 58
    assert np.isclose(base_trades["win_rate"], 45 / 103)
    assert np.isclose(base_trades["payoff"], 3.3263871061606314, atol=1e-9)
    assert np.isclose(base_trades["mean_net"], 0.015843727064750946, atol=1e-9)
    assert np.isclose(base_trades["compound"], 3.3237049053513807, atol=1e-8)
    assert np.isclose(base_curve["sharpe"], 0.9583289813396353, atol=1e-8)
    assert np.isclose(base_curve["max_drawdown"], -0.1802250328832936, atol=1e-8)
    assert d["flags"].sum() == len(base), "所有原始信号都应在 H37-LIVE 基准中成交"

    feats = make_features(h)
    trades = make_trade_details(h, d, base, pd.DataFrame(feats), entries)
    trades["p"] = base["p"].to_numpy()
    assert trades["fake_breakout"].sum() == 40
    assert (trades["bars"] <= 12).sum() == 49
    assert (trades["exit_reason"] == "8%止损").sum() == 2

    breakdown = [group_row("overall", "all", trades)]
    for col in ["kind", "exit_reason", "fake_breakout"]:
        for value, group in trades.groupby(col, sort=True):
            breakdown.append(group_row(col, str(value), group))
    for value, group in trades.groupby(trades["bars"] <= 12, sort=True):
        breakdown.append(group_row("fast_exit_12", "<=12" if value else ">12", group))
    breakdown = pd.DataFrame(breakdown)

    entry_conditions = make_entry_conditions(trades)
    rules = build_rules(h, d, entries, feats)
    rule_rows, rule_outputs = [], []
    for idx, rule in enumerate(rules, 1):
        row, rt, path = replay_rule(d, rule["keep"], base, baseline_stats, h)
        rule_rows.append({"rule_no": idx, "name": rule["name"], "family": rule["family"],
                          "condition": rule["condition"], "threshold": rule["threshold"], **row})
        rule_outputs.append((rule, rt, path))
    rules_df = pd.DataFrame(rule_rows)
    assert len(rules_df) == 28
    assert rules_df["new_trades"].sum() == 0

    mean_ok = rules_df.loc[rules_df["mean_net"] >= TARGET_MEAN].sort_values(
        ["sharpe", "mean_net"], ascending=[False, False]).head(5)
    candidates = mean_ok.copy()
    cand_names = candidates["name"].tolist()
    outputs_by_name = {rule["name"]: (rule, rt, path) for rule, rt, path in rule_outputs}
    removed_rows = []
    for name in cand_names:
        rule, rt, path = outputs_by_name[name]
        removed = base.loc[~base["p"].isin(rt["p"])]
        rd = trades.loc[trades["p"].isin(removed["p"])].copy()
        rd.insert(0, "candidate", name)
        removed_rows.extend(rd.to_dict("records"))
    removed_df = pd.DataFrame(removed_rows)
    target_skip_rows = []
    for row in rules_df.loc[rules_df["target_skip"]].itertuples(index=False):
        rule, rt, _ = outputs_by_name[row.name]
        removed = base.loc[~base["p"].isin(rt["p"])]
        rd = trades.loc[trades["p"].isin(removed["p"])].copy()
        rd.insert(0, "rule", rule["name"])
        target_skip_rows.extend(rd.to_dict("records"))
    target_skip_df = pd.DataFrame(target_skip_rows)

    contrib = trade_contributions(h, base)
    idx_slice = h.index[WARMUP:]
    day_ends = pd.Series(np.arange(len(idx_slice)), index=idx_slice.normalize()).groupby(level=0).last().to_numpy()
    all_net = base["net"].to_numpy()
    recon = metrics_from_log_steps(contrib.sum(axis=1).A1, day_ends, all_net)
    assert np.isclose(recon["compound"], base_trades["compound"], atol=1e-8)
    assert np.isclose(recon["sharpe"], base_curve["sharpe"], atol=2e-4)
    assert np.isclose(recon["max_drawdown"], base_curve["max_drawdown"], atol=1e-8)

    random_rows = []
    random_cache = {}
    for row in candidates.itertuples(index=False):
        drow = row._asdict()
        if drow["n"] not in random_cache:
            random_cache[drow["n"]] = random_comparison(contrib, trades, day_ends, drow)
        random_rows.append({"candidate": drow["name"], **random_cache[drow["n"]]})
    random_df = pd.DataFrame(random_rows)

    wf, oos_trades, _ = expanding_walkforward(trades, rules)
    oos_base_mask = trades["entry_time"].dt.year >= 2022
    d_oos_base = dict(d)
    d_oos_base["flags"] = np.isin(np.arange(len(h)), trades.loc[oos_base_mask, "p"].to_numpy())
    t_oos_base, path_oos_base = run_trades(d_oos_base, "E0")
    oos_base = {**basic_stats(t_oos_base), **curve_stats(path_oos_base, h.index, pd.Timestamp("2022-01-01"))}

    d_oos_wf = dict(d)
    d_oos_wf["flags"] = np.isin(np.arange(len(h)), oos_trades["p"].to_numpy())
    t_oos_wf, path_oos_wf = run_trades(d_oos_wf, "E0")
    oos_wf = {**basic_stats(t_oos_wf), **curve_stats(path_oos_wf, h.index, pd.Timestamp("2022-01-01"))}

    yearly_base = yearly_table(trades, "baseline")
    fixed_yearly_rows, fixed_curve_yearly = [], []
    for name in cand_names:
        rule, rt, path = outputs_by_name[name]
        fixed_yearly_rows.append(yearly_table(rt.assign(entry_time=h.index[rt["p"].to_numpy() + 1]), name))
        curve = pd.Series(np.asarray(path), index=h.index).ffill().fillna(1.0).iloc[WARMUP:]
        for year in range(2018, 2027):
            yc = curve.loc[str(year)]
            daily = yc.resample("D").last().dropna().pct_change().dropna()
            fixed_curve_yearly.append({
                "candidate": name, "year": year, "return": yc.iloc[-1] / yc.iloc[0] - 1 if len(yc) else np.nan,
                "sharpe": daily.mean() / daily.std() * np.sqrt(365) if daily.std() > 0 else np.nan,
                "max_drawdown": (yc / yc.cummax() - 1).min() if len(yc) else np.nan,
            })
    fixed_yearly = pd.concat(fixed_yearly_rows, ignore_index=True)
    fixed_curve_yearly = pd.DataFrame(fixed_curve_yearly)

    OUT.mkdir(parents=True, exist_ok=True)
    trades.to_csv(OUT / "trades.csv", index=False)
    breakdown.to_csv(OUT / "breakdown.csv", index=False)
    entry_conditions.to_csv(OUT / "entry_conditions.csv", index=False)
    rules_df.to_csv(OUT / "rules.csv", index=False)
    candidates.to_csv(OUT / "candidates.csv", index=False)
    removed_df.to_csv(OUT / "removed_trades.csv", index=False)
    target_skip_df.to_csv(OUT / "target_skip_removed.csv", index=False)
    random_df.to_csv(OUT / "random_comparison.csv", index=False)
    yearly_base.to_csv(OUT / "yearly_baseline.csv", index=False)
    wf.to_csv(OUT / "walkforward.csv", index=False)
    oos_trades.to_csv(OUT / "walkforward_oos_trades.csv", index=False)
    fixed_yearly.to_csv(OUT / "fixed_candidate_yearly.csv", index=False)
    fixed_curve_yearly.to_csv(OUT / "fixed_candidate_yearly_curve.csv", index=False)
    summary = {
        "status": "审核版、样本内事后探索、未验证、不改线上",
        "data_rows": len(h),
        "data_start": str(h.index.min()),
        "data_end": str(h.index.max()),
        "baseline": {**base_trades, **base_curve},
        "rules_evaluated": len(rules_df),
        "qualifying_rules": int(rules_df["qualifies"].sum()),
        "target_skip_rules": int(rules_df["target_skip"].sum()),
        "walkforward": {"baseline": oos_base, "filtered": oos_wf},
    }
    (OUT / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    pd.set_option("display.width", 260)
    pd.set_option("display.max_columns", 30)
    print("BASELINE", json.dumps(summary["baseline"], ensure_ascii=False, default=float))
    print("\nBREAKDOWN")
    print(breakdown.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nTOP CANDIDATES")
    cols = ["name", "removed", "removed_wins", "removed_losses", "n", "wins", "win_rate",
            "avg_win", "avg_loss", "payoff", "mean_net", "compound", "sharpe", "max_drawdown", "qualifies"]
    print(candidates[cols].to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nWALKFORWARD")
    print(wf.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("OOS baseline", {k: round(float(v), 4) for k, v in oos_base.items()})
    print("OOS filtered", {k: round(float(v), 4) for k, v in oos_wf.items()})


if __name__ == "__main__":
    main()
