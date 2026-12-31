"""Offline H37-P1-WR. See docs/quant-research-h37-spec.md."""
import argparse
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

from scripts.run_h37_bottom import build_entries
from scripts.run_h37_fakeout import COST, SL, prepare
from scripts.run_h37_live_winrate import build_rules, make_features

TRAIN_START = pd.Timestamp("2018-01-01", tz="UTC")
TEST_YEARS = tuple(range(2022, 2027))
BASELINE = "H37-LIVE"
D40_BARS = 20_504
D40_SHA256 = "0cc55522eb9bae4a8b15de7f1a76aaaee40851c16b6c606e8509305ac4768569"
EXT_BARS = 20_522
EXT_SHA256 = "4553ea1c91c7d5c8517eee352a3311258bb8382f7ba33e8289f818eb0db8d983"
UPDATED_SHA256 = "0c0e4e812307ac3bdbaccd41da7895d7741b3fc11dde1674d196517bde144f0f"
RULES_SHA256 = "169482239df212c605c7d77e77889f3735a2305cce919e02d0f752c6fcb61904"
RULES_PATH = Path(__file__).resolve().parents[2] / "docs/h37-winrate/rules.csv"


@dataclass(frozen=True)
class EntryOrder:
    signal_bar: int
    signal_time: pd.Timestamp
    rule: str


@dataclass(frozen=True)
class Position:
    order: EntryOrder
    entry_time: pd.Timestamp
    entry_price: float
    exit_trigger: pd.Timestamp | None = None


@dataclass(frozen=True)
class Trade:
    position: Position
    exit_trigger: pd.Timestamp
    exit_time: pd.Timestamp
    exit_price: float
    exit_reason: str
    net: float


@dataclass(frozen=True)
class Replay:
    nav: pd.Series
    trades: list[Trade]
    pending_entry: EntryOrder | None
    position: Position | None


@dataclass(frozen=True)
class Score:
    rule_no: int
    rule: str
    kept: int
    removed: int
    mean_net: float | None
    eligible: bool
    rank: int | None = None


@dataclass(frozen=True)
class Selection:
    cutoff: pd.Timestamp
    last_training_close: pd.Timestamp | None
    settled_labels: int
    last_label_time: pd.Timestamp | None
    rule: str
    pool: str
    scores: list[Score]


def read_snapshot(path: Path, snapshot: str) -> pd.DataFrame:
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    d40 = b"".join(lines[:D40_BARS + 1])
    if sha256(d40).hexdigest() != D40_SHA256:
        raise ValueError("D40 prefix differs from the frozen 20,504 bars")
    if snapshot == "d40":
        raw = d40
    elif snapshot == "updated":
        ext = b"".join(lines[:EXT_BARS + 1])
        if sha256(ext).hexdigest() != EXT_SHA256 or sha256(raw).hexdigest() != UPDATED_SHA256:
            raise ValueError("Updated snapshot does not match the frozen extension and appended bar")
    else:
        raise ValueError(f"Unknown snapshot: {snapshot}")

    bars = pd.read_csv(BytesIO(raw))
    bars.index = pd.DatetimeIndex(pd.to_datetime(bars["open_time"], unit="ms", utc=True), name="open_ts")
    bars["close_ts"] = pd.to_datetime(bars["close_time"], unit="ms", utc=True)
    close = pd.DatetimeIndex(bars["close_ts"])
    if (not bars.index.is_monotonic_increasing or not bars.index.is_unique
            or not close.is_monotonic_increasing or (close < bars.index).any()
            or (close[:-1] >= bars.index[1:]).any()):
        raise ValueError("Expected ordered, non-overlapping closed bars")
    return bars


def prepare_market(bars: pd.DataFrame) -> tuple[dict, list[dict]]:
    prepared = prepare(bars)
    rules = build_rules(bars, prepared, build_entries(bars), make_features(bars))
    archived = RULES_PATH.read_bytes()
    if sha256(archived).hexdigest() != RULES_SHA256:
        raise ValueError("Frozen W rules table hash mismatch")
    names = pd.read_csv(BytesIO(archived))["name"].tolist()
    if [rule["name"] for rule in rules] != names:
        raise ValueError("Candidate names or order differ from the frozen W rules table")
    return prepared, rules


def replay(bars: pd.DataFrame, prepared: dict, keep_by_rule: dict,
           rule_by_year: dict[int, str]) -> Replay:
    """Process open fills before the bar's close decisions."""
    close_times = pd.DatetimeIndex(bars["close_ts"])
    nav = np.ones(len(bars), dtype=float)
    cash = 1.0
    trades = []
    pending_entry = None
    position = None

    for i, (opened, closed) in enumerate(zip(bars.index, close_times)):
        if opened < TRAIN_START:
            continue

        if position is not None and position.exit_trigger is not None:
            trade = settle(position, position.exit_trigger, opened, float(prepared["o"][i]), "SMA20_next_open")
            trades.append(trade)
            cash *= 1 + trade.net
            position = None

        if pending_entry is not None:
            position = Position(pending_entry, opened, float(prepared["o"][i]))
            pending_entry = None

        if position is not None:
            stop = position.entry_price * (1 - SL)
            if prepared["l"][i] <= stop:
                trade = settle(position, closed, closed, stop, "stop")
                trades.append(trade)
                cash *= 1 + trade.net
                position = None
            elif prepared["ma"][i]:
                position = replace(position, exit_trigger=closed)

        nav[i] = cash
        if position is not None:
            nav[i] *= prepared["c"][i] / position.entry_price - COST / 2
        can_submit = position is None or position.exit_trigger is not None
        if can_submit and prepared["flags"][i]:
            rule = rule_by_year.get(closed.year, BASELINE)
            if rule == BASELINE or keep_by_rule[rule][i]:
                pending_entry = EntryOrder(i, closed, rule)

    started = bars.index >= TRAIN_START
    return Replay(pd.Series(nav[started], index=close_times[started], name="nav"), trades, pending_entry, position)


def settle(position: Position, trigger: pd.Timestamp, filled: pd.Timestamp,
           price: float, reason: str) -> Trade:
    net = price / position.entry_price - 1 - COST
    return Trade(position, trigger, filled, price, reason, net)


def rank_rules(trades: list[Trade], rules: list[dict]) -> tuple[str, str, list[Score]]:
    signals = np.array([trade.position.order.signal_bar for trade in trades], dtype=int)
    outcomes = np.array([trade.net for trade in trades], dtype=float)
    total = len(trades)
    scores = []
    for rule_no, rule in enumerate(rules, start=1):
        kept = outcomes[rule["keep"][signals]]
        removed = total - len(kept)
        mean = float(kept.mean()) if len(kept) else None
        if mean is not None and not np.isfinite(mean):
            mean = None
        eligible = mean is not None and len(kept) >= 20 and 5 * total <= 100 * removed <= 20 * total
        scores.append(Score(rule_no, rule["name"], len(kept), removed, mean, eligible))

    # Eligibility determines the pool. Inside each pool use full precision.
    ranked = sorted(
        (score for score in scores if score.kept >= 20 and score.mean_net is not None),
        key=lambda score: (not score.eligible, -score.mean_net, score.removed, score.rule_no),
    )
    if not ranked:
        return BASELINE, "baseline", scores
    ranks = {score.rule_no: rank for rank, score in enumerate(ranked, start=1)}
    selected = ranked[0]
    pool = "eligible" if selected.eligible else "at_least_20"
    return selected.rule, pool, [replace(score, rank=ranks.get(score.rule_no)) for score in scores]


def select_fold(bars: pd.DataFrame, cutoff: pd.Timestamp) -> Selection:
    # Slice the raw history before invoking indicators, candidate masks, or execution.
    training = bars.loc[(bars.index < cutoff) & (bars["close_ts"] < cutoff)]
    if training.empty:
        return Selection(cutoff, None, 0, None, BASELINE, "baseline", [])
    prepared, rules = prepare_market(training)
    base = replay(training, prepared, {}, {})
    labels = [trade for trade in base.trades if TRAIN_START <= trade.position.entry_time < cutoff
              and trade.exit_time < cutoff]
    chosen, pool, scores = rank_rules(labels, rules)
    last_label = max((trade.exit_time for trade in labels), default=None)
    return Selection(cutoff, training["close_ts"].iat[-1], len(labels), last_label, chosen, pool, scores)


def replay_walkforward(bars: pd.DataFrame, through_year: int) -> tuple[Replay, Replay, list[Selection]]:
    """Return continuous baseline, continuous adaptive account and training-only selections."""
    if through_year not in TEST_YEARS:
        raise ValueError(f"Expected a test year in {TEST_YEARS}")
    end = pd.Timestamp(year=through_year + 1, month=1, day=1, tz="UTC")
    bars = bars.loc[(bars.index < end) & (bars["close_ts"] < end)]
    selections = [
        select_fold(bars, pd.Timestamp(year=year, month=1, day=1, tz="UTC"))
        for year in TEST_YEARS if year <= through_year
    ]
    by_year = {selection.cutoff.year: selection.rule for selection in selections}
    prepared, rules = prepare_market(bars)
    keep_by_rule = {rule["name"]: rule["keep"] for rule in rules}
    return replay(bars, prepared, {}, {}), replay(bars, prepared, keep_by_rule, by_year), selections


def daily_equity(result: Replay) -> pd.DataFrame:
    # Preserve the actual observation time even when a UTC day has no new bar.
    closes = result.nav.index.rename("last_close_utc")
    data = result.nav.to_frame().assign(last_close_utc=closes)
    daily = data.resample("D").last()
    daily["observed_bars"] = data["nav"].resample("D").size()
    daily["incomplete_day"] = daily["observed_bars"] < 6
    daily["nav"] = daily["nav"].ffill()
    daily["day_return"] = daily["nav"].pct_change(fill_method=None)
    return daily


def main() -> None:
    parser = argparse.ArgumentParser(description="Report one fold's training-only H37-P1-WR selection")
    parser.add_argument("--bars", required=True, type=Path)
    parser.add_argument("--snapshot", choices=("d40", "updated"), required=True)
    parser.add_argument("--test-year", choices=TEST_YEARS, required=True, type=int)
    args = parser.parse_args()
    bars = read_snapshot(args.bars, args.snapshot)
    cutoff = pd.Timestamp(year=args.test_year, month=1, day=1, tz="UTC")
    result = select_fold(bars, cutoff)
    output = {
        "snapshot": args.snapshot,
        "input_sha256": sha256(args.bars.read_bytes()).hexdigest(),
        "effective_snapshot_sha256": D40_SHA256 if args.snapshot == "d40" else UPDATED_SHA256,
        "frozen_rules_sha256": RULES_SHA256,
        "python": sys.version.split()[0],
        "numpy": np.__version__,
        "pandas": pd.__version__,
        **asdict(result),
    }
    print(json.dumps(output, default=str, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
