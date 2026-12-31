"""Single-host writer exclusion and checksum-verified offline SQLite recovery."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from worker.h37_alert_delivery import connect, hold


class WriterBusy(RuntimeError):
    pass


@contextmanager
def writer(path):
    """The lock is separate from the database so a replacement cannot evade it."""
    path = Path(path).resolve()
    lock = path.with_name(path.name + ".writer")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WriterBusy("Another H37 state writer holds the lock") from exc
        yield


@dataclass(frozen=True)
class Snapshot:
    path: Path
    sha256: str
    cursor: int
    lineage: str


def _digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _validate(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone() is not None:
        raise ValueError("Snapshot failed SQLite integrity checks")
    row = db.execute("""SELECT p.cursor,c.lineage FROM progress p JOIN delivery_control c ON p.id=c.id
                        WHERE p.id=1""").fetchone()
    if row is None or db.execute("SELECT max(open_time) FROM candles").fetchone()[0] != row["cursor"]:
        raise ValueError("Snapshot checkpoint is incomplete")
    return row["cursor"], row["lineage"]


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _publish_copy(source, target, *, transform=None, expected_sha256=None):
    target = Path(target)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp_dir:
        temp = Path(temp_dir) / "checkpoint.sqlite"
        temp.touch(mode=0o600)
        with closing(connect(source, "ro")) as original, closing(connect(temp)) as copy:
            original.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            cursor, lineage = _validate(copy)
            if expected_sha256 is not None and _digest(source) != expected_sha256:
                raise ValueError("Verified snapshot changed during recovery")
            if transform is not None:
                with copy:
                    transform(copy)
                _validate(copy)
                _verify_deliveries(copy)
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        checksum = _digest(temp)
        # Publish atomically and refuse to overwrite any existing state.
        os.link(temp, target)
        _fsync_directory(target.parent)
    return Snapshot(target, checksum, cursor, lineage)


def backup(path, destination):
    """Return the digest of a consistent, immutable checkpoint file."""
    with writer(path):
        return _publish_copy(path, destination)


def _verify(reference):
    if any(Path(str(reference.path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Verified snapshot must be standalone")
    if _digest(reference.path) != reference.sha256:
        raise ValueError("Snapshot checksum mismatch")
    with closing(connect(reference.path, "ro")) as db:
        if _validate(db) != (reference.cursor, reference.lineage):
            raise ValueError("Snapshot identity mismatch")
        _verify_positions(db)
        _verify_deliveries(db)


def _verify_positions(db):
    checkpoints = db.execute("SELECT bar_open,position FROM position_checkpoints ORDER BY bar_open").fetchall()
    cursor, saved = db.execute("SELECT cursor,position FROM progress WHERE id=1").fetchone()
    if not checkpoints or tuple(checkpoints[-1]) != (cursor, saved):
        raise ValueError("Position checkpoint disagrees with the current cursor or position")
    candle_times = [row[0] for row in db.execute(
        "SELECT open_time FROM candles WHERE open_time>=? ORDER BY open_time", (checkpoints[0]["bar_open"],)
    )]
    if [row["bar_open"] for row in checkpoints] != candle_times:
        raise ValueError("Position checkpoint history is incomplete")
    events = {}
    for row in db.execute("SELECT bar_open,event FROM events ORDER BY bar_open,ordinal"):
        events.setdefault(row["bar_open"], []).append(json.loads(row["event"]))
    previous = json.loads(checkpoints[0]["position"])
    for checkpoint in checkpoints[1:]:
        position = json.loads(checkpoint["position"])
        changes = events.get(checkpoint["bar_open"], [])
        expected_time = previous["time"] if previous is not None else None
        for event in changes:
            expected_time = event["time"] if event["event"] == "入场" else None
        actual_time = position["time"] if position is not None else None
        if expected_time != actual_time or (not changes and position != previous):
            raise ValueError("Position checkpoint has no matching event history")
        previous = position


def _verify_confirmation(audit, evidence, current, prior, previous_audit):
    receipt = current["receipt"]
    ref = evidence.get("ref")
    if not isinstance(receipt, str) or not receipt.strip() or evidence.get("receipt") != receipt:
        raise ValueError("Confirmation receipt disagrees with outbox evidence")
    if "generation" in evidence and evidence["generation"] != current["generation"]:
        raise ValueError("Confirmation evidence refers to a different delivery generation")
    if prior["status"] == "in_flight":
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError("Direct confirmation lacks a delivery evidence reference")
        return

    approval = evidence.get("approval")
    if (
        not isinstance(ref, str) or not ref.strip()
        or not isinstance(approval, str) or not approval.strip()
        or evidence.get("query") != "queried" or evidence.get("receipts") != [receipt]
        or previous_audit is None
    ):
        raise ValueError("Confirmation lacks authorized reconciliation evidence")
    query, proof = previous_audit
    # Reconcile appends its observation and confirmation in the same transaction.
    if (
        query["action"] != "reconciliation"
        or query["reference"] != audit["reference"]
        or query["at_ms"] != audit["at_ms"]
        or any(proof.get(field) != evidence[field] for field in ("approval", "ref", "query", "receipts"))
    ):
        raise ValueError("Confirmation disagrees with its reconciliation audit")


def _verify_deliveries(db):
    # Status alone is not monotonic: only a proved retry can return to pending.
    transitions = {
        "pending": {"in_flight", "quarantined"},
        "in_flight": {"pending", "confirmed", "unknown", "quarantined", "quarantined_unknown"},
        "unknown": {"confirmed", "pending", "quarantined_unknown"},
        "quarantined_unknown": {"confirmed"},
        "confirmed": set(), "quarantined": set(),
    }
    fixed = ("delivery_key", "event_key", "target", "created_ms", "expires_ms")
    latest = {}
    preceding = None
    for audit in db.execute("SELECT * FROM delivery_audit ORDER BY sequence"):
        evidence = json.loads(audit["evidence"])
        previous_audit, preceding = preceding, (audit, evidence)
        current = evidence.get("outbox_state")
        if current is None:
            continue
        ref = audit["reference"]
        prior = latest.get(ref)
        status = current["status"]
        expected_action = "queued" if prior is None else "claimed" if status == "in_flight" else status
        if current["delivery_key"] != ref or audit["action"] != expected_action:
            raise ValueError("Outbox evidence does not describe its transition")
        if prior is None:
            if status != "pending" or current["generation"] != 0:
                raise ValueError("Outbox evidence lacks its original queue state")
        else:
            if any(prior[field] != current[field] for field in fixed) or status not in transitions[prior["status"]]:
                raise ValueError("Outbox evidence regresses or changes its identity")
            if current["generation"] != prior["generation"] + (status == "in_flight"):
                raise ValueError("Outbox evidence regresses a delivery generation")
            if status == "confirmed":
                _verify_confirmation(audit, evidence, current, prior, previous_audit)
            if status == "pending" and not (
                (prior["status"] == "in_flight" and evidence.get("cause") == "definite_failure"
                 and evidence.get("ref"))
                or (prior["status"] == "unknown" and evidence.get("query") == "proved_not_delivered"
                    and evidence.get("approval") and evidence.get("ref"))
            ):
                raise ValueError("Outbox retry lacks causal evidence")
        if bool(current["receipt"]) != (status == "confirmed") or (
            (current["lease_until"] is not None) != (status == "in_flight")
        ):
            raise ValueError("Outbox evidence has an inconsistent receipt or lease")
        latest[ref] = current
    stored = {row["delivery_key"]: dict(row) for row in db.execute("SELECT * FROM outbox")}
    if stored != latest:
        raise ValueError("Outbox state disagrees with its final transition evidence")


def _verify_successor(base, successor):
    _verify(successor)
    if successor.lineage != base.lineage or successor.cursor < base.cursor:
        raise ValueError("Successor changes lineage or regresses the cursor")
    immutable = ("candles", "events", "event_identity", "position_checkpoints",
                 "delayed_exit_reviews", "recovery_approvals")
    with closing(connect(base.path, "ro")) as predecessor, closing(connect(successor.path, "ro")) as newer:
        for table in immutable:
            earlier_rows = {tuple(row) for row in predecessor.execute(f"SELECT * FROM {table}")}
            later_rows = {tuple(row) for row in newer.execute(f"SELECT * FROM {table}")}
            if not earlier_rows.issubset(later_rows):
                raise ValueError(f"Successor rewrites existing {table} evidence")
        audit_prefix = [tuple(row) for row in predecessor.execute("SELECT * FROM delivery_audit ORDER BY sequence")]
        successor_prefix = [tuple(row) for row in newer.execute(
            "SELECT * FROM delivery_audit ORDER BY sequence LIMIT ?", (len(audit_prefix),)
        )]
        if audit_prefix != successor_prefix:
            raise ValueError("Successor rewrites or interleaves delivery audit evidence")
        if (predecessor.execute("SELECT held FROM delivery_control").fetchone()[0]
                > newer.execute("SELECT held FROM delivery_control").fetchone()[0]):
            raise ValueError("Successor regresses the dispatch hold")
        for row in predecessor.execute("SELECT delivery_key, status, receipt FROM outbox"):
            later = newer.execute("SELECT status, receipt FROM outbox WHERE delivery_key=?",
                                  (row["delivery_key"],)).fetchone()
            if later is None or (row["status"] == "confirmed" and tuple(later) != ("confirmed", row["receipt"])):
                raise ValueError("Successor lost an existing delivery or confirmed receipt")


def restore(base, destination, *, now_ms, approval_ref, evidence_ref, successor=None):
    """Recover to a new shadow DB, using a verified later checkpoint if supplied.

    Raw WAL extraction and unsupported rows are outside this interface.
    Every recovered store starts held; a copied lease is recorded as unknown.
    """
    if not approval_ref.strip() or not evidence_ref.strip():
        raise ValueError("Restore needs approval and verification references")
    _verify(base)
    chosen = base
    if successor is not None:
        _verify_successor(base, successor)
        chosen = successor
    return _publish_copy(
        chosen.path, destination, expected_sha256=chosen.sha256,
        transform=lambda db: hold(db, now_ms, f"shadow_restore:{approval_ref}:{evidence_ref}"),
    )
