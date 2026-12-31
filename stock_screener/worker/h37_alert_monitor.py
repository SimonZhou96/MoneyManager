"""One-shot local observation and incident transitions, independent of the worker."""
from contextlib import closing
from pathlib import Path
import sqlite3

from worker import h37_alert_delivery as delivery
from worker.h37_alert_p0 import inspect_health


def record_position_observation(path, *, now_ms):
    """Record a confirmed observation from an explicitly supplied test adapter."""
    with closing(delivery.connect(path)) as db, db:
        db.execute("""INSERT INTO position_watch VALUES (1,?)
                      ON CONFLICT(id) DO UPDATE SET observed_ms=MAX(observed_ms,excluded.observed_ms)""",
                   (now_ms,))


def _add_position_and_delivery_health(path, health, now, position_limit, delivery_limit):
    try:
        with closing(delivery.connect(path, "ro")) as db:
            seen = db.execute("SELECT observed_ms FROM position_watch WHERE id=1").fetchone()
            oldest = db.execute(
                "SELECT min(created_ms) FROM outbox WHERE status IN ('pending','in_flight','unknown')"
            ).fetchone()[0]
            held = bool(db.execute("SELECT held FROM delivery_control WHERE id=1").fetchone()[0])
    except (sqlite3.Error, OSError):
        health["issues"].append("health_snapshot_unavailable")
        return
    observed_ms = seen["observed_ms"] if seen is not None else None
    health.update(position_observed_ms=observed_ms, oldest_active_delivery_ms=oldest, delivery_held=held)
    if health["has_position"] and (observed_ms is None or not 0 <= now - observed_ms <= position_limit):
        health["issues"].append("position_monitor_stale")
    if oldest is not None and now - oldest > delivery_limit:
        health["issues"].append("delivery_stalled")


def observe(path, incident_path, *, now_ms, heartbeat_max_age_ms, close_grace_ms,
            position_max_age_ms, delivery_max_age_ms):
    """Read state and record opened/recovered issues in a separate local ledger."""
    if position_max_age_ms < 0 or delivery_max_age_ms < 0:
        raise ValueError("Explicit nonnegative observation limits are required")
    if Path(path).resolve() == Path(incident_path).resolve():
        raise ValueError("Incident ledger must be separate from trading state")
    health = inspect_health(path, now_ms=now_ms, heartbeat_max_age_ms=heartbeat_max_age_ms,
                            close_grace_ms=close_grace_ms)
    if "health_snapshot_unavailable" not in health["issues"]:
        _add_position_and_delivery_health(path, health, now_ms, position_max_age_ms, delivery_max_age_ms)

    # A loss of visibility cannot be interpreted as recovery of older issues.
    missing = "health_snapshot_unavailable" in health["issues"]
    with closing(delivery.connect(incident_path, "rwc")) as ledger, ledger:
        ledger.execute("BEGIN IMMEDIATE")
        ledger.execute("""CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY, code TEXT NOT NULL, opened_ms INTEGER NOT NULL, recovered_ms INTEGER
        )""")
        active = {row["code"]: row["id"] for row in ledger.execute(
            "SELECT id,code FROM incidents WHERE recovered_ms IS NULL"
        )}
        issues = set(health["issues"])
        opened = sorted(issues - active.keys())
        recovered = [] if missing else sorted(active.keys() - issues)
        ledger.executemany("INSERT INTO incidents(code,opened_ms) VALUES (?,?)",
                           [(code, now_ms) for code in opened])
        ledger.executemany("UPDATE incidents SET recovered_ms=? WHERE id=?",
                           [(now_ms, active[code]) for code in recovered])
    return {"health": health, "opened": opened, "recovered": recovered}
