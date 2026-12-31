"""Migrate only synthetic H37 legacy state into a suspended P0 candidate."""
import argparse
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def read_object(raw):
    from worker.h37_p0_local import _unique_keys

    return json.loads(raw, object_pairs_hook=_unique_keys)


def require(valid, code):
    if not valid:
        raise ValueError(code)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def fixture(root, p0):
    cursor = 1798675200000
    opened = cursor - p0.BAR
    earlier = cursor - 3 * p0.BAR
    first = cursor - 6 * p0.BAR
    oldest = {"time": first, "price": 100.0, "kind": "均线买盘"}
    prior = {"time": earlier, "price": 100.0, "kind": "三重底"}
    position = {"time": opened, "price": 105.0, "kind": "均线买盘"}
    legacy = {
        "last": cursor,
        "position": position,
        "events": [
            {"event": "入场", **oldest, "net": None, "sent": True},
            {"event": "均线离场", **oldest, "time": first + p0.BAR, "net": -0.0026, "sent": False},
            {"event": "入场", **prior, "net": None, "sent": True},
            {"event": "止损", **prior, "time": earlier + p0.BAR - 1, "price": 92.0,
             "net": -0.0826, "sent": False},
            {"event": "入场", **position, "net": None, "sent": "unknown"},
        ],
    }
    raw = (json.dumps(legacy, ensure_ascii=False, indent=2) + "\n").encode()
    bars = []
    for start in range(cursor - (p0.CONTEXT - 1) * p0.BAR, cursor + 1, p0.BAR):
        price = 105 if start >= opened else 100
        low = 90 if start == earlier else price
        bars.append(asdict(p0.Candle(start, start + p0.BAR - 1, price, 110, low, price, 10, 5)))
    context = encode(bars).encode()
    evidence = {
        "legacy_sha256": digest(raw),
        "context_sha256": digest(context),
        "cursor": cursor,
        "observed_ms": cursor + p0.BAR,
        "receipts": [
            {
                "ordinal": ordinal,
                "event_sha256": digest(encode(legacy["events"][ordinal]).encode()),
                "reference": f"synthetic-receipt-{ordinal}",
            }
            for ordinal in (2, 3)
        ],
    }
    root.mkdir(mode=0o700)
    (root / "live.json").write_bytes(raw)
    (root / "context.json").write_bytes(context)
    (root / "evidence.json").write_text(encode(evidence), encoding="utf-8")
    for path in root.iterdir():
        path.chmod(0o400)


def validate_events(legacy, evidence, p0):
    from scripts.run_h37_bottom_yearly import COST, SL

    cursor = legacy["last"]
    position = None
    events = legacy["events"]
    require(type(events) is list, "invalid_events")
    require(type(evidence["receipts"]) is list, "invalid_receipts")
    receipts = {}
    references = set()
    for receipt in evidence["receipts"]:
        require(
            type(receipt) is dict and receipt.keys() == {"ordinal", "reference", "event_sha256"},
            "invalid_receipt",
        )
        ordinal, reference = receipt["ordinal"], receipt["reference"]
        require(
            type(ordinal) is int and 0 <= ordinal < len(events) and ordinal not in receipts
            and type(reference) is str and reference.startswith("synthetic-receipt-")
            and reference not in references
            and receipt["event_sha256"] == digest(encode(events[ordinal]).encode()),
            "receipt_conflict",
        )
        receipts[ordinal] = receipt
        references.add(reference)

    rows = []
    last_time = -1
    for ordinal, event in enumerate(events):
        require(
            type(event) is dict and event.keys() in (
                {"event", "time", "price", "kind", "net", "sent"},
                {"event", "time", "price", "kind", "net"},
            ),
            "invalid_event",
        )
        kind, when, price = event["kind"], event["time"], event["price"]
        require(
            type(when) is int and 0 <= when < cursor + p0.BAR and when >= last_time
            and number(price) and price > 0 and kind in ("三重底", "均线买盘"),
            "invalid_event_fields",
        )
        if event["event"] == "入场":
            require(position is None and when % p0.BAR == 0 and event["net"] is None, "entry_conflict")
            position = {"time": when, "price": price, "kind": kind}
        else:
            require(position is not None and kind == position["kind"], "exit_without_matching_position")
            at_stop = event["event"] == "止损" and math.isclose(
                price, position["price"] * (1 - SL), rel_tol=1e-12,
            )
            at_ma_open = event["event"] == "均线离场" and when % p0.BAR == 0 and when > position["time"]
            require(
                at_stop or at_ma_open,
                "invalid_exit",
            )
            require(
                number(event["net"])
                and math.isclose(event["net"], price / position["price"] - 1 - COST, abs_tol=1e-12),
                "invalid_exit_net",
            )
        receipt = receipts.get(ordinal)
        status = "synthetic_receipt_held" if receipt else (
            "legacy_sent_marker_held" if event.get("sent") is True else "manual_reconciliation_held"
        )
        rows.append((ordinal, position["time"], encode(event), status, encode(receipt)))
        if event["event"] != "入场":
            position = None
        last_time = when

    saved = legacy["position"]
    if saved is not None:
        require(
            type(saved) is dict and saved.keys() == {"time", "price", "kind"}
            and type(saved["time"]) is int and number(saved["price"]),
            "invalid_checkpoint_position",
        )
    require(saved == position, "checkpoint_position_conflict")
    return rows


def read_checkpoint(source, p0):
    names = ("live.json", "context.json", "evidence.json")
    inputs = {}
    for name in names:
        path = source / name
        require(path.is_file() and not path.is_symlink(), "missing_or_linked_input")
        inputs[name] = path.read_bytes()
    legacy, evidence = map(read_object, (inputs["live.json"], inputs["evidence.json"]))
    require(type(legacy) is dict and legacy.keys() == {"last", "position", "events"}, "invalid_legacy_schema")
    require(
        type(evidence) is dict
        and evidence.keys() == {"legacy_sha256", "context_sha256", "cursor", "observed_ms", "receipts"},
        "invalid_evidence_schema",
    )
    cursor = legacy["last"]
    observed = evidence["observed_ms"]
    require(
        type(cursor) is int and cursor >= 0 and cursor % p0.BAR == 0
        and type(evidence["cursor"]) is int and evidence["cursor"] == cursor
        and type(observed) is int and observed >= cursor + p0.BAR,
        "unverified_closed_cursor",
    )
    require(
        evidence["legacy_sha256"] == digest(inputs["live.json"])
        and evidence["context_sha256"] == digest(inputs["context.json"]),
        "input_digest_mismatch",
    )
    bars = [p0.Candle(**bar) for bar in read_object(inputs["context.json"])]
    require(
        len(bars) == p0.CONTEXT and bars[-1].open_time == cursor
        and all(bar.close_time == bar.open_time + p0.BAR - 1 for bar in bars),
        "unverified_closed_context",
    )
    return inputs, legacy, evidence, bars, validate_events(legacy, evidence, p0)


def verify_candidate(path, inputs, legacy, rows, delivery):
    with closing(delivery.connect(path, "ro")) as db:
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "sqlite_integrity")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "sqlite_foreign_keys")
        state = db.execute("SELECT cursor, position FROM progress WHERE id=1").fetchone()
        checkpoint = db.execute("SELECT bar_open, position FROM position_checkpoints").fetchall()
        require(
            state["cursor"] == legacy["last"] and json.loads(state["position"]) == legacy["position"]
            and [tuple(row) for row in checkpoint] == [(legacy["last"], state["position"])],
            "candidate_checkpoint_mismatch",
        )
        require(
            [json.loads(row[0]) for row in db.execute("SELECT payload FROM candles ORDER BY open_time")]
            == read_object(inputs["context.json"]),
            "candidate_context_mismatch",
        )
        require(
            dict(db.execute("SELECT name, original FROM migration_inputs").fetchall()) == inputs,
            "candidate_inputs_mismatch",
        )
        require(
            [tuple(row) for row in db.execute("SELECT * FROM migration_events ORDER BY ordinal")] == rows,
            "candidate_events_mismatch",
        )
        require(db.execute("SELECT held FROM delivery_control WHERE id=1").fetchone()[0] == 1, "delivery_not_held")
        for table in ("events", "event_identity", "outbox", "position_watch"):
            require(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, f"unexpected_{table}")


def publish(source, destination, p0, delivery, *, fail_before_publish=False):
    active = destination / "candidate.sqlite"
    retired = destination / "retired.sqlite"
    require(not retired.exists(), "candidate_retired")
    inputs, legacy, evidence, bars, rows = read_checkpoint(source, p0)
    with TemporaryDirectory(prefix="stage-", dir=destination) as work:
        staged = Path(work) / active.name
        p0.initialize(staged, bars, legacy["position"], now_ms=evidence["observed_ms"])
        with closing(delivery.connect(staged)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            delivery.hold(db, evidence["observed_ms"], "synthetic_migration")
            db.execute("CREATE TABLE migration_inputs (name TEXT PRIMARY KEY, original BLOB NOT NULL)")
            db.execute("""CREATE TABLE migration_events (
                       ordinal INTEGER PRIMARY KEY, position_open INTEGER NOT NULL, original TEXT NOT NULL,
                       disposition TEXT NOT NULL, receipt TEXT NOT NULL)""")
            db.executemany("INSERT INTO migration_inputs VALUES (?,?)", inputs.items())
            db.executemany("INSERT INTO migration_events VALUES (?,?,?,?,?)", rows)
        verify_candidate(staged, inputs, legacy, rows, delivery)
        require(
            all((source / name).read_bytes() == raw for name, raw in inputs.items()),
            "input_changed_during_migration",
        )
        if fail_before_publish:
            raise ValueError("injected_pre_publish_failure")
        try:
            os.link(staged, active)
        except FileExistsError:
            require(not active.is_symlink() and active.read_bytes() == staged.read_bytes(), "existing_candidate_conflict")
            return "already_published"
        return "published"


def rollback(destination):
    active = destination / "candidate.sqlite"
    retired = destination / "retired.sqlite"
    if not active.exists():
        return "already_retired" if retired.exists() else "no_active_candidate"
    # The synthetic root has a single writer. Preserve the checked candidate for audit.
    os.rename(active, retired)
    return "retired"


def snapshot(root):
    return {path.name: digest(path.read_bytes()) for path in sorted(root.iterdir())}


def alter(path, change):
    data = read_object(path.read_bytes())
    change(data)
    path.chmod(0o600)
    path.write_text(encode(data), encoding="utf-8")
    path.chmod(0o400)


def exercise(root):
    from worker import h37_alert_delivery as delivery
    from worker import h37_alert_p0 as p0

    source = root / "legacy"
    destination = root / "destination"
    fixture(source, p0)
    destination.mkdir(mode=0o700)
    original = snapshot(source)

    failures = {}

    def rejected(case, expected, input_dir, *, injection=False):
        before = snapshot(input_dir)
        try:
            publish(input_dir, destination, p0, delivery, fail_before_publish=injection)
        except ValueError as exc:
            require(str(exc) == expected, f"wrong_failure:{case}:{exc}")
            failures[case] = expected
        else:
            raise RuntimeError(f"unexpected_publication:{case}")
        require(snapshot(input_dir) == before, f"source_changed:{case}")
        require(list(destination.iterdir()) == [], f"partial_publication:{case}")

    rejected("interrupted_before_publish", "injected_pre_publish_failure", source, injection=True)
    require(rollback(destination) == "no_active_candidate", "rollback_after_failure")
    case_changes = (
        ("missing_evidence", "missing_or_linked_input", None),
        ("changed_source", "input_digest_mismatch", lambda d: d.update(position=None)),
        ("position_conflict", "checkpoint_position_conflict", lambda d: d.update(position=None)),
        ("event_order", "invalid_event_fields", lambda d: d["events"].reverse()),
        ("missing_cursor", "invalid_evidence_schema", lambda d: d.pop("cursor")),
        ("unclosed_cursor", "unverified_closed_cursor", lambda d: d.update(observed_ms=d["cursor"])),
        ("misbound_receipt", "receipt_conflict", lambda d: d["receipts"][0].update(event_sha256="0" * 64)),
        ("duplicate_receipt", "receipt_conflict", lambda d: d["receipts"].append(d["receipts"][0])),
        ("missing_context_bar", "unverified_closed_context", lambda d: d.pop(0)),
    )
    for case, reason, change in case_changes:
        old = root / case
        fixture(old, p0)
        if change is None:
            (old / "evidence.json").unlink()
        elif case in ("changed_source", "position_conflict", "event_order"):
            alter(old / "live.json", change)
            if case != "changed_source":
                def bind_legacy(data):
                    data["legacy_sha256"] = digest((old / "live.json").read_bytes())
                    if case == "event_order":
                        data["receipts"] = []
                alter(old / "evidence.json", bind_legacy)
        elif case == "missing_context_bar":
            alter(old / "context.json", change)
            alter(old / "evidence.json", lambda d: d.update(context_sha256=digest((old / "context.json").read_bytes())))
        else:
            alter(old / "evidence.json", change)
        rejected(case, reason, old)

    require(publish(source, destination, p0, delivery) == "published", "first_publish")
    active = destination / "candidate.sqlite"
    inputs, legacy, evidence, _, rows = read_checkpoint(source, p0)
    candidate_hash = digest(active.read_bytes())
    require(publish(source, destination, p0, delivery) == "already_published", "idempotent_publish")
    require(candidate_hash == digest(active.read_bytes()), "rerun_changed_candidate")
    conflicting = root / "conflicting_rerun"
    fixture(conflicting, p0)
    alter(conflicting / "evidence.json", lambda d: d["receipts"].pop())
    conflicting_before = snapshot(conflicting)
    try:
        publish(conflicting, destination, p0, delivery)
    except ValueError as exc:
        require(str(exc) == "existing_candidate_conflict", "wrong_rerun_conflict")
        failures["conflicting_rerun"] = str(exc)
    else:
        raise RuntimeError("accepted_conflicting_rerun")
    require(snapshot(conflicting) == conflicting_before, "conflicting_source_changed")
    require(candidate_hash == digest(active.read_bytes()), "conflict_changed_candidate")
    require(delivery.claim(active, target="synthetic", now_ms=evidence["observed_ms"], lease_ms=1000) is None,
            "candidate_claimable")
    verify_candidate(active, inputs, legacy, rows, delivery)
    require(rollback(destination) == "retired" and not active.exists(), "rollback_failed")
    retired = destination / "retired.sqlite"
    verify_candidate(retired, inputs, legacy, rows, delivery)
    require(candidate_hash == digest(retired.read_bytes()), "rollback_changed_candidate")
    require(rollback(destination) == "already_retired", "rollback_not_idempotent")
    try:
        publish(source, destination, p0, delivery)
    except ValueError as exc:
        require(str(exc) == "candidate_retired", "wrong_retired_candidate_failure")
    else:
        raise RuntimeError("republished_retired_candidate")
    require(snapshot(source) == original, "original_changed")
    return {
        "candidate_sha256": candidate_hash,
        "closed_cursor_ms": legacy["last"],
        "position": legacy["position"],
        "legacy_inputs_sha256": original,
        "legacy_event_dispositions": [row[3] for row in rows],
        "legacy_receipt_count": sum(row[4] != "null" for row in rows),
        "legacy_pending_count": sum(json.loads(row[2]).get("sent") is False for row in rows),
        "legacy_unknown_count": sum(json.loads(row[2]).get("sent") == "unknown" for row in rows),
        "delivery_held": True,
        "outbox_rows": 0,
        "claimable_rows": 0,
        "rerun": "byte_identical",
        "rollback": "retired_candidate_preserved_and_republication_blocked",
        "failure_cases": failures,
        "legacy_inputs_unchanged": True,
    }


def main():
    from worker.h37_p0_local import ACTIVATION_BLOCKERS, _block_external_io


    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("migration-drill",))
    parser.parse_args()
    result = {"production_ready": False, "blockers": ACTIVATION_BLOCKERS, "real_forward_added": 0}
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        result.update(status="migration_drill_failed", issue="invoke_python_with_-IB")
        print(encode(result))
        return 1
    sys.addaudithook(_block_external_io)
    try:
        with TemporaryDirectory(prefix="h37-p0-migration-", dir=Path("/tmp").resolve()) as scratch:
            report = exercise(Path(scratch))
        require(not Path(scratch).exists(), "temporary_root_not_cleaned")
    except (ImportError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError) as exc:
        result.update(status="migration_drill_failed", issue=str(exc))
        print(encode(result))
        return 1
    result.update(status="migration_drill_passed", temporary_root_cleaned=True, **report)
    print(encode(result))
    return 0


if __name__ == "__main__":
    # -I omits the script directory from sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
