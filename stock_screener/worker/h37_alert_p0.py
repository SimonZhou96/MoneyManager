"""Offline H37 catch-up and independent heartbeat inspection.

The caller supplies a candle source and a clock. This module has no scheduler,
network client, or delivery adapter.
"""
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Callable, Sequence


from worker import h37_alert_delivery as delivery
from worker.h37_alert_recovery import writer


BAR = 4 * 60 * 60 * 1000
CONTEXT = 999


@dataclass(frozen=True)
class Candle:
    open_time: int
    close_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    taker_base: float


Page = Callable[[int, int, int], Sequence[Candle]]


@dataclass(frozen=True)
class CatchupPolicy:
    page_size: int
    pages_per_tick: int
    current_notice_max_age_ms: int | None

    def __post_init__(self):
        if self.page_size <= 0 or self.pages_per_tick <= 0:
            raise ValueError("Paging limits must be positive")
        if self.current_notice_max_age_ms is not None and self.current_notice_max_age_ms < 0:
            raise ValueError("Event age limit must be nonnegative")


class PageFault(ValueError):
    def __init__(self, code, at):
        super().__init__(code)
        self.code = code
        self.at = at


class SourceRateLimited(OSError):
    def __init__(self, retry_after_ms):
        if type(retry_after_ms) is not int or retry_after_ms <= 0:
            raise ValueError("Rate limit needs an explicit positive retry interval")
        super().__init__("Source rate limited")
        self.retry_after_ms = retry_after_ms


def _latest_closed(now_ms):
    return now_ms // BAR * BAR - BAR


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _payload(candle, now_ms):
    if not isinstance(candle, Candle):
        raise PageFault("invalid_closed_candle", None)
    prices = (candle.open, candle.high, candle.low, candle.close)
    volumes = (candle.volume, candle.taker_base)
    if (
        type(candle.open_time) is not int or type(candle.close_time) is not int
        or candle.open_time % BAR
        or not candle.open_time <= candle.close_time < candle.open_time + BAR
        or candle.open_time > _latest_closed(now_ms) or candle.close_time >= now_ms
        or not all(type(value) in (int, float) for value in (*prices, *volumes))
        or not all(math.isfinite(price) and price > 0 for price in prices)
        or not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high
        or not all(math.isfinite(volume) for volume in volumes)
        or not 0 <= candle.taker_base <= candle.volume
    ):
        raise PageFault("invalid_closed_candle", candle.open_time)
    return _encode(asdict(candle))


def initialize(path, history, position, *, now_ms):
    """Open a new offline ledger from an explicitly verified checkpoint."""
    history = tuple(history)
    if len(history) != CONTEXT or any(
        curr.open_time - prev.open_time != BAR for prev, curr in zip(history, history[1:])
    ):
        raise ValueError("Checkpoint must contain 999 consecutive candles")
    rows = [(bar.open_time, _payload(bar, now_ms)) for bar in history]
    cursor = history[-1].open_time
    snapshot = _encode(position)
    if position is not None and position["time"] > cursor:
        raise ValueError("Checkpoint position is newer than its cursor")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"):
        pass
    with closing(delivery.connect(path, "rw")) as db, db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE progress (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cursor INTEGER NOT NULL, position TEXT NOT NULL,
                heartbeat_ms INTEGER NOT NULL, source_ms INTEGER,
                status TEXT NOT NULL, fault TEXT, fault_open INTEGER, gap_end_open INTEGER,
                recovery_through INTEGER, approved_payload TEXT, retry_not_before_ms INTEGER
            );
            CREATE TABLE candles (open_time INTEGER PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE position_checkpoints (
                bar_open INTEGER PRIMARY KEY REFERENCES candles(open_time), position TEXT NOT NULL
            );
            CREATE TABLE events (
                bar_open INTEGER NOT NULL, ordinal INTEGER NOT NULL,
                observed_ms INTEGER NOT NULL, event TEXT NOT NULL,
                disposition TEXT NOT NULL,
                PRIMARY KEY (bar_open, ordinal)
            );
            CREATE TABLE recovery_approvals (
                incident_open INTEGER NOT NULL, approved_ms INTEGER NOT NULL,
                approval_ref TEXT NOT NULL, evidence_ref TEXT NOT NULL,
                verified_row_sha256 TEXT NOT NULL
            );
        """)
        delivery.install(db, delivery.key(delivery.RULE, delivery.MARKET, snapshot, rows))
        db.execute(
            "INSERT INTO progress (id, cursor, position, heartbeat_ms, status) VALUES (1, ?, ?, ?, 'ready')",
            (cursor, snapshot, now_ms),
        )
        db.executemany("INSERT INTO candles VALUES (?, ?)", rows)
        db.execute("INSERT INTO position_checkpoints VALUES (?,?)", (cursor, snapshot))


def _state(db):
    return db.execute("SELECT * FROM progress WHERE id = 1").fetchone()


def _status(db, status, fault=None, fault_open=None, *, gap_end_open=None):
    with db:
        db.execute(
            "UPDATE progress SET status=?, fault=?, fault_open=?, gap_end_open=? WHERE id=1",
            (status, fault, fault_open, gap_end_open),
        )


def _checked_page(db, rows, *, limit, cursor, now_ms):
    """Check metadata and verified overlap before considering new rows."""
    if len(rows) > limit:
        raise PageFault("page_limit_exceeded", cursor + BAR)
    new = {}
    previous_open = None
    for row in rows:
        payload = _payload(row, now_ms)
        start = row.open_time
        if previous_open is not None and start < previous_open:
            raise PageFault("page_out_of_order", start)
        previous_open = start
        if start <= cursor:
            stored = db.execute("SELECT payload FROM candles WHERE open_time=?", (start,)).fetchone()
            if stored is None or payload != stored["payload"]:
                raise PageFault("conflicting_overlap", start)
        elif start in new:
            if new[start][1] != payload:
                raise PageFault("conflicting_duplicate", start)
        else:
            new[start] = row, payload
    return new


def _read_source(db, source, cursor, latest, limit, now_ms):
    # Separately account for a successful validated fetch and for the cursor.
    rows = source(cursor + BAR, latest + BAR, limit)
    checked = _checked_page(db, rows, limit=limit, cursor=cursor, now_ms=now_ms)
    with db:
        db.execute("UPDATE progress SET source_ms=? WHERE id=1", (now_ms,))
    return checked


def _apply_closed(history, position, now_ms):
    import pandas as pd
    from worker.h37_alert import advance

    frame = pd.DataFrame([asdict(bar) for bar in history])
    state = {"position": position, "events": [], "last": history[-2].open_time}
    advance(state, frame, observed_at_ms=now_ms)
    assert state["last"] == history[-1].open_time
    return state["position"], state["events"]


def _disposition(event, *, catching_up, now_ms, max_age_ms):
    if catching_up:
        return "quarantine_replay"
    if max_age_ms is None:
        return "quarantine_policy_unset"
    age = now_ms - event["time"]
    if age < 0:
        return "quarantine_future_time"
    if age > max_age_ms:
        return "quarantine_expired"
    return "offline_current_candidate"


def tick(path, source: Page, *, now_ms, policy: CatchupPolicy, offline_current,
         offline_target=None, transition=_apply_closed):
    """Work for at most one page budget and return only new local candidates."""
    if offline_target is not None and not offline_target.strip():
        raise ValueError("An explicit local target must be nonempty")
    candidates = []
    with writer(path), closing(delivery.connect(path, "rw")) as db:
        progress = _state(db)
        if now_ms < progress["heartbeat_ms"]:
            raise ValueError("Clock moves backwards")
        with db:
            db.execute("UPDATE progress SET heartbeat_ms=? WHERE id=1", (now_ms,))
        if progress["status"] == "paused":
            return candidates
        retry_at = progress["retry_not_before_ms"]
        if retry_at is not None and now_ms < retry_at:
            return candidates
        if retry_at is not None:
            with db:
                db.execute("UPDATE progress SET retry_not_before_ms=NULL WHERE id=1")
        latest, cursor = _latest_closed(now_ms), progress["cursor"]
        if latest < cursor:
            _status(db, "paused", "cursor_ahead_of_closed_history", cursor)
            return candidates
        if latest == cursor:
            _status(db, "ready")
            return candidates

        history = deque((Candle(**json.loads(row[0])) for row in db.execute(
            "SELECT payload FROM candles WHERE open_time >= ? ORDER BY open_time", (cursor - (CONTEXT - 1) * BAR,),
        )), maxlen=CONTEXT + 1)
        if len(history) != CONTEXT or history[-1].open_time != cursor or any(
            curr.open_time - prev.open_time != BAR for prev, curr in zip(history, list(history)[1:])
        ):
            _status(db, "paused", "checkpoint_context_invalid", cursor)
            return candidates
        position = json.loads(progress["position"])
        approved_payload = progress["approved_payload"]
        replay_until = progress["recovery_through"]
        # Preserve the replay boundary across budgets, transient failures and restarts.
        replay_tick = not offline_current or latest - cursor > BAR
        if replay_tick:
            replay_until = latest if replay_until is None else max(latest, replay_until)
            with db:
                db.execute("UPDATE progress SET recovery_through=? WHERE id=1", (replay_until,))
        for _ in range(policy.pages_per_tick):
            try:
                page = _read_source(db, source, cursor, latest, policy.page_size, now_ms)
            except PageFault as exc:
                _status(db, "paused", exc.code, exc.at)
                return candidates
            except SourceRateLimited as exc:
                with db:
                    db.execute("""UPDATE progress SET status='waiting', fault='source_rate_limited',
                                  fault_open=?, retry_not_before_ms=? WHERE id=1""",
                               (cursor + BAR, now_ms + exc.retry_after_ms))
                return candidates
            except OSError as exc:
                _status(db, "waiting", f"source_{type(exc).__name__}", cursor + BAR)
                return candidates
            if not page:
                _status(db, "waiting", "no_new_closed_candle", cursor + BAR)
                return candidates
            for start, (candle, payload) in page.items():
                if start != cursor + BAR:
                    _status(db, "paused", "missing_closed_candle", cursor + BAR, gap_end_open=start)
                    return candidates
                if approved_payload is not None and payload != approved_payload:
                    _status(db, "paused", "approved_recovery_row_changed", start)
                    return candidates

                history.append(candle)
                try:
                    next_position, events = transition(tuple(history), position, now_ms)
                except Exception as exc:
                    _status(db, "waiting", f"transition_{type(exc).__name__}", start)
                    return candidates
                replay = replay_tick or start < latest or (replay_until is not None and start <= replay_until)
                recorded = [(event, _disposition(event, catching_up=replay, now_ms=now_ms,
                                                  max_age_ms=policy.current_notice_max_age_ms)) for event in events]
                try:
                    with db:
                        db.execute("INSERT INTO candles VALUES (?, ?)", (start, payload))
                        delivery.record_candle_events(
                            db, recorded=recorded, position=position, bar_open=start,
                            now_ms=now_ms, target=offline_target, max_age_ms=policy.current_notice_max_age_ms,
                        )
                        db.execute("INSERT INTO position_checkpoints VALUES (?,?)", (start, _encode(next_position)))
                        db.execute(
                            """UPDATE progress SET cursor=?, position=?, status=?, fault=NULL, fault_open=NULL,
                               gap_end_open=NULL, approved_payload=NULL WHERE id=1""",
                            (start, _encode(next_position), "ready" if start == latest else "catching_up"),
                        )
                except sqlite3.IntegrityError:
                    _status(db, "paused", "storage_constraint", start)
                    return candidates
                if offline_target is None:
                    candidates.extend(event for event, disposition in recorded
                                      if disposition == "offline_current_candidate")
                position, cursor, approved_payload = next_position, start, None
            if cursor == latest:
                return candidates
        _status(db, "catching_up", "page_budget_used", cursor + BAR)
    return candidates


def verified_candle_digest(candle, *, now_ms):
    """Hash the closed row checked in an independently prepared shadow run."""
    return hashlib.sha256(_payload(candle, now_ms).encode()).hexdigest()


def authorize_gap_recovery(path, source: Page, *, now_ms, approval_ref, evidence_ref, verified_row_sha256):
    """Accept an explicit approval bound to the currently missing closed row."""
    if not approval_ref.strip() or not evidence_ref.strip():
        raise ValueError("Recovery needs approval and verification references")
    with writer(path), closing(delivery.connect(path, "rw")) as db:
        progress = _state(db)
        if progress["status"] != "paused" or progress["fault"] not in {
            "missing_closed_candle", "approved_recovery_row_changed",
        } or progress["fault_open"] != progress["cursor"] + BAR:
            raise ValueError("No contiguous gap is awaiting this recovery")
        if now_ms < progress["heartbeat_ms"]:
            raise ValueError("Recovery clock moves backwards")
        missing = progress["fault_open"]
        rows = source(missing, missing + BAR, 1)
        if len(rows) != 1 or rows[0].open_time != missing:
            raise ValueError("Recovery missing the verified closed candle")
        payload = _payload(rows[0], now_ms)
        if verified_candle_digest(rows[0], now_ms=now_ms) != verified_row_sha256:
            raise ValueError("Recovery candle conflicts with the shadow evidence")
        with db:
            db.execute("INSERT INTO recovery_approvals VALUES (?, ?, ?, ?, ?)", (
                missing, now_ms, approval_ref, evidence_ref, hashlib.sha256(payload.encode()).hexdigest(),
            ))
            db.execute("""UPDATE progress SET status='catching_up', recovery_through=?, approved_payload=?,
                          fault=NULL, fault_open=NULL, gap_end_open=NULL WHERE id=1""", (_latest_closed(now_ms), payload))


def inspect_health(path, *, now_ms, heartbeat_max_age_ms, close_grace_ms):
    """Independent read-only heartbeat probe. All thresholds are caller supplied."""
    if heartbeat_max_age_ms < 0 or close_grace_ms < 0:
        raise ValueError("Heartbeat thresholds must be nonnegative")
    try:
        with closing(delivery.connect(path, "ro")) as db:
            progress = _state(db)
    except (sqlite3.Error, OSError):
        return {"issues": ["health_snapshot_unavailable"]}
    if progress is None:
        return {"issues": ["health_snapshot_unavailable"]}
    issues = []
    heartbeat_age = now_ms - progress["heartbeat_ms"]
    if heartbeat_age < 0:
        issues.append("clock_regressed")
    if heartbeat_age > heartbeat_max_age_ms:
        issues.append("heartbeat_stale")
    expected = _latest_closed(now_ms - close_grace_ms)
    if progress["cursor"] < expected:
        issues.append("closed_cursor_lagging")
    if progress["status"] in ("paused", "waiting"):
        issues.append(progress["status"])
    return {
        "issues": issues, "heartbeat_ms": progress["heartbeat_ms"], "heartbeat_age_ms": heartbeat_age,
        "source_ms": progress["source_ms"], "last_closed_open_ms": progress["cursor"],
        "expected_closed_open_ms": expected, "status": progress["status"],
        "fault": progress["fault"], "fault_open_ms": progress["fault_open"],
        "gap_end_open_exclusive_ms": progress["gap_end_open"],
        "retry_not_before_ms": progress["retry_not_before_ms"],
        "has_position": progress["position"] != "null",
    }
