"""Offline H37 delivery ledger. No channel client or background sender."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3


RULE = "H37-LIVE@2026-12-28T00:00Z"
MARKET = "Binance:BTCUSDT:spot:4h"
ACTIVE = ("pending", "in_flight", "unknown")


def connect(path, mode="rw"):
    db = sqlite3.connect(Path(path).resolve().as_uri() + f"?mode={mode}", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def key(*parts):
    return hashlib.sha256(encode(parts).encode()).hexdigest()


def install(db, lineage):
    for statement in (
        """CREATE TABLE event_identity (
            event_key TEXT PRIMARY KEY, bar_open INTEGER NOT NULL, ordinal INTEGER NOT NULL,
            position_open INTEGER NOT NULL, kind TEXT NOT NULL, target_hint TEXT, UNIQUE(bar_open, ordinal),
            FOREIGN KEY(bar_open,ordinal) REFERENCES events(bar_open,ordinal)
        )""",
        """CREATE TABLE outbox (
            delivery_key TEXT PRIMARY KEY, event_key TEXT NOT NULL REFERENCES event_identity(event_key),
            target TEXT NOT NULL, created_ms INTEGER NOT NULL, expires_ms INTEGER NOT NULL,
            eligible_ms INTEGER NOT NULL, lease_until INTEGER, generation INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL, receipt TEXT, UNIQUE(event_key,target), UNIQUE(target,receipt)
        )""",
        """CREATE TABLE delivery_audit (
            sequence INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL, reference TEXT NOT NULL,
            action TEXT NOT NULL, evidence TEXT NOT NULL
        )""",
        """CREATE TABLE delayed_exit_reviews (
            exit_event_key TEXT NOT NULL REFERENCES event_identity(event_key),
            entry_delivery_key TEXT NOT NULL REFERENCES outbox(delivery_key),
            PRIMARY KEY(exit_event_key, entry_delivery_key)
        )""",
        """CREATE TABLE delivery_control (
            id INTEGER PRIMARY KEY CHECK(id=1), lineage TEXT NOT NULL, held INTEGER NOT NULL
        )""",
        """CREATE TABLE position_watch (id INTEGER PRIMARY KEY CHECK(id=1), observed_ms INTEGER NOT NULL)""",
    ):
        db.execute(statement)
    db.execute("INSERT INTO delivery_control VALUES (1, ?, 0)", (lineage,))


def _audit(db, now, reference, action, evidence):
    db.execute("INSERT INTO delivery_audit(at_ms,reference,action,evidence) VALUES (?,?,?,?)",
               (now, reference, action, encode(evidence)))


def _audit_state(db, now, reference, action, evidence):
    row = db.execute("SELECT * FROM outbox WHERE delivery_key=?", (reference,)).fetchone()
    _audit(db, now, reference, action, {**evidence, "outbox_state": dict(row)})


def event_key(kind, position_open, bar_open):
    # Stream and closed-candle sightings share the fixed execution-candle key.
    return key(RULE, MARKET, kind, position_open, bar_open)


def record_candle_events(db, *, recorded, position, bar_open, now_ms, target, max_age_ms):
    """Persist event, identity, and eligible queue row inside the candle transaction."""
    position_open = position["time"] if position is not None else None
    observed = {}
    for ordinal, (event, disposition) in enumerate(recorded):
        kind = event["event"]
        if kind == "入场":
            position_open = event["time"]
        associated = event.get("position_open", position_open)
        # A standalone exit without its position is retained for examination only.
        unresolved = associated is None
        associated = bar_open if unresolved else associated
        if unresolved and disposition == "offline_current_candidate" and target is not None:
            disposition = "quarantine_unlinked_position"
        identity = event_key(kind, associated, bar_open)
        economics = event.get("price"), event.get("net")
        if identity in observed:
            if observed[identity] != economics:
                raise sqlite3.IntegrityError("Conflicting sightings of a single model execution")
            continue
        observed[identity] = economics
        time_source = "closed_bar_end_proxy" if kind == "止损" else "execution_open"
        body = {**event, "model_time_source": event.get("model_time_source", time_source)}
        db.execute("INSERT INTO events VALUES (?,?,?,?,?)",
                   (bar_open, ordinal, now_ms, encode(body), disposition))
        db.execute("INSERT INTO event_identity VALUES (?,?,?,?,?,?)",
                   (identity, bar_open, ordinal, associated, kind, target))
        if target is not None and disposition == "offline_current_candidate":
            delivery_key = key(identity, target)
            db.execute("""INSERT INTO outbox(delivery_key,event_key,target,created_ms,expires_ms,eligible_ms,status)
                          VALUES (?,?,?,?,?,?,'pending')""",
                       (delivery_key, identity, target, now_ms, event["time"] + max_age_ms, now_ms))
            _audit_state(db, now_ms, delivery_key, "queued", {"event_key": identity})
        elif kind != "入场":
            _review_delayed_exit(db, now_ms, identity)
        if kind != "入场":
            position_open = None


def _review_delayed_exit(db, now_ms, exit_event_key):
    for entry in db.execute("""
        SELECT o.delivery_key
        FROM event_identity x JOIN event_identity i ON i.position_open=x.position_open
        JOIN outbox o ON o.event_key=i.event_key
        WHERE x.event_key=? AND x.kind!='入场' AND i.kind='入场' AND o.status='confirmed'
          AND (x.target_hint IS NULL OR x.target_hint=o.target)
        ORDER BY o.delivery_key
    """, (exit_event_key,)).fetchall():
        inserted = db.execute("INSERT OR IGNORE INTO delayed_exit_reviews VALUES (?,?)",
                              (exit_event_key, entry["delivery_key"]))
        if inserted.rowcount:
            _audit(db, now_ms, exit_event_key, "manual_delayed_exit",
                   {"confirmed_entry_keys": [entry["delivery_key"]]})


def _review_exits_after_entry_confirmation(db, now_ms, entry):
    for row in db.execute("""
        SELECT x.event_key FROM event_identity i
        JOIN event_identity x ON x.position_open=i.position_open
        JOIN events e ON (e.bar_open,e.ordinal)=(x.bar_open,x.ordinal)
        LEFT JOIN outbox o ON o.event_key=x.event_key AND o.target=?
        WHERE i.event_key=? AND i.kind='入场' AND x.kind!='入场'
          AND (x.target_hint IS NULL OR x.target_hint=?)
          AND (e.disposition LIKE 'quarantine_%' OR o.status IN ('quarantined','quarantined_unknown'))
        ORDER BY x.bar_open,x.ordinal
    """, (entry["target"], entry["event_key"], entry["target"])).fetchall():
        _review_delayed_exit(db, now_ms, row["event_key"])


@dataclass(frozen=True)
class Claim:
    delivery_key: str
    generation: int
    event: dict


@dataclass(frozen=True)
class LocalResult:
    outcome: str
    evidence_ref: str
    receipt: str | None = None
    retry_delay_ms: int | None = None


def _sender_path(path):
    path = Path(path).resolve()
    return path.with_name(path.name + ".sender")


def send_once(path, *, target, clock, lease_ms, local_transport):
    """Run one local attempt under the same-host lock for the entire send."""
    from worker.h37_alert_recovery import writer

    with writer(_sender_path(path)):
        token = _claim(path, target=target, now_ms=clock(), lease_ms=lease_ms)
        if token is None:
            return None
        try:
            result = local_transport(token)
        except Exception as exc:
            result = LocalResult("unknown", f"local transport {type(exc).__name__}")
        record_result(
            path, token, now_ms=clock(), outcome=result.outcome, evidence_ref=result.evidence_ref,
            receipt=result.receipt, retry_delay_ms=result.retry_delay_ms,
        )
        return token


def _move(db, row, now, status, evidence, *, eligible_ms=None, receipt=None):
    db.execute("""UPDATE outbox SET status=?, lease_until=NULL, eligible_ms=COALESCE(?, eligible_ms),
                  receipt=COALESCE(?,receipt) WHERE delivery_key=?""",
               (status, eligible_ms, receipt, row["delivery_key"]))
    _audit_state(db, now, row["delivery_key"], status, {"generation": row["generation"], **evidence})
    if status in ("quarantined", "quarantined_unknown"):
        _review_delayed_exit(db, now, row["event_key"])


def _sweep(db, now_ms):
    for row in db.execute("SELECT * FROM outbox WHERE status='in_flight' AND lease_until<=?", (now_ms,)).fetchall():
        _move(db, row, now_ms, "unknown", {"cause": "lease_expired"})
    for row in db.execute("""SELECT * FROM outbox WHERE status IN ('pending','unknown') AND expires_ms<?
                             ORDER BY delivery_key""", (now_ms,)).fetchall():
        status = "quarantined_unknown" if row["status"] == "unknown" else "quarantined"
        _move(db, row, now_ms, status, {"cause": "expired"})


def claim(path, *, target, now_ms, lease_ms):
    """Claim for bookkeeping; it cannot interrupt a managed local sender."""
    from worker.h37_alert_recovery import WriterBusy, writer

    try:
        with writer(_sender_path(path)):
            return _claim(path, target=target, now_ms=now_ms, lease_ms=lease_ms)
    except WriterBusy:
        return None


def _claim(path, *, target, now_ms, lease_ms):
    if lease_ms <= 0:
        raise ValueError("Explicit positive lease required")
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _sweep(db, now_ms)
        if db.execute("SELECT held FROM delivery_control WHERE id=1").fetchone()[0]:
            return None
        if db.execute("SELECT 1 FROM outbox WHERE status='in_flight' LIMIT 1").fetchone():
            return None
        row = db.execute("""
            SELECT o.*, e.event, i.kind, i.position_open, i.bar_open FROM outbox o
                JOIN event_identity i USING(event_key)
                JOIN events e USING(bar_open, ordinal)
            WHERE o.target=? AND o.status IN ('pending','unknown')
            ORDER BY i.bar_open, i.ordinal LIMIT 1
        """, (target,)).fetchone()
        if row is None or row["status"] != "pending" or row["eligible_ms"] > now_ms:
            return None
        if row["kind"] == "止损" and row["position_open"] == row["bar_open"] and not db.execute("""
            SELECT 1 FROM outbox o JOIN event_identity i USING(event_key)
            WHERE i.kind='入场' AND i.bar_open=? AND i.position_open=? AND o.target=? AND o.status='confirmed'
        """, (row["bar_open"], row["position_open"], target)).fetchone():
            return None
        generation = row["generation"] + 1
        db.execute("UPDATE outbox SET status='in_flight', lease_until=?, generation=? WHERE delivery_key=?",
                   (now_ms + lease_ms, generation, row["delivery_key"]))
        _audit_state(db, now_ms, row["delivery_key"], "claimed", {"generation": generation})
        return Claim(row["delivery_key"], generation, json.loads(row["event"]))


def _bind_receipt(db, row, now, receipt, evidence):
    owner = db.execute("SELECT delivery_key FROM outbox WHERE target=? AND receipt=?",
                       (row["target"], receipt)).fetchone()
    if owner is not None and owner["delivery_key"] != row["delivery_key"]:
        _audit(db, now, row["delivery_key"], "conflicting_receipt", evidence)
        return False
    _move(db, row, now, "confirmed", {"receipt": receipt, **evidence}, receipt=receipt)
    _review_exits_after_entry_confirmation(db, now, row)
    return True


def record_result(path, claim_token, *, now_ms, outcome, evidence_ref, receipt=None, retry_delay_ms=None):
    if outcome not in ("confirmed", "definite_failure", "unknown") or not evidence_ref.strip():
        raise ValueError("Outcome and evidence required")
    if outcome == "confirmed" and not (receipt and receipt.strip()):
        raise ValueError("Confirmation requires a receipt")
    if outcome == "definite_failure" and (retry_delay_ms is None or retry_delay_ms <= 0):
        raise ValueError("Definite failure needs an explicit positive retry delay")
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _sweep(db, now_ms)
        row = db.execute("SELECT * FROM outbox WHERE delivery_key=?", (claim_token.delivery_key,)).fetchone()
        if row is None:
            raise ValueError("Unknown delivery key")
        if row["status"] != "in_flight" or row["generation"] != claim_token.generation:
            _audit(db, now_ms, row["delivery_key"], "late_result_ignored",
                   {"generation": claim_token.generation, "reported": outcome, "ref": evidence_ref,
                    "reported_receipt": receipt})
            return False
        proof = {"ref": evidence_ref}
        if outcome == "confirmed" and _bind_receipt(db, row, now_ms, receipt, proof):
            return True
        if outcome == "definite_failure":
            eligible_ms = now_ms + retry_delay_ms
            if eligible_ms <= row["expires_ms"]:
                _move(db, row, now_ms, "pending", {"cause": "definite_failure", **proof},
                      eligible_ms=eligible_ms)
            else:
                _move(db, row, now_ms, "quarantined", {"cause": "retry_past_expiry", **proof})
        else:
            status = "quarantined_unknown" if now_ms > row["expires_ms"] else "unknown"
            _move(db, row, now_ms, status, proof)
        return outcome != "confirmed"


def reconcile(path, delivery_key, *, now_ms, approval_ref, evidence_ref, receipts, query_status,
              authorize_retry_after_ms=None):
    """Reconcile a local ambiguous attempt. Return True only when it is confirmed."""
    if not approval_ref.strip() or not evidence_ref.strip():
        raise ValueError("Reconciliation requires approval and evidence references")
    if query_status not in ("queried", "unavailable", "proved_not_delivered"):
        raise ValueError("Unknown evidence classification")
    if (query_status != "queried" and receipts) or any(not item.strip() for item in receipts):
        raise ValueError("Receipts contradict query classification")
    if authorize_retry_after_ms is not None and authorize_retry_after_ms <= 0:
        raise ValueError("Explicit retry delay must be positive")
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _sweep(db, now_ms)
        row = db.execute("SELECT * FROM outbox WHERE delivery_key=?", (delivery_key,)).fetchone()
        if row is None or row["status"] not in ("unknown", "quarantined_unknown"):
            raise ValueError("Only ambiguous deliveries can be reconciled")
        proof = {"approval": approval_ref, "ref": evidence_ref, "query": query_status, "receipts": list(receipts)}
        _audit(db, now_ms, delivery_key, "reconciliation", proof)
        if len(receipts) == 1:
            return _bind_receipt(db, row, now_ms, receipts[0], proof)
        if len(receipts) > 1:
            _audit(db, now_ms, delivery_key, "multiple_receipts", proof)
        if (query_status == "proved_not_delivered" and authorize_retry_after_ms is not None
                and now_ms + authorize_retry_after_ms <= row["expires_ms"]):
            _move(db, row, now_ms, "pending", proof, eligible_ms=now_ms + authorize_retry_after_ms)
        return False


def hold(db, now_ms, reason):
    """Fence sending without erasing pending, isolated or confirmed records."""
    db.execute("UPDATE delivery_control SET held=1 WHERE id=1")
    for row in db.execute("SELECT * FROM outbox WHERE status='in_flight' ORDER BY delivery_key").fetchall():
        _move(db, row, now_ms, "unknown", {"cause": reason})
    _audit(db, now_ms, "local_delivery_gate", "held", {"cause": reason})


def suspend_delivery(path, *, now_ms, reason):
    if not reason.strip():
        raise ValueError("Hold needs a reason")
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        hold(db, now_ms, reason)
