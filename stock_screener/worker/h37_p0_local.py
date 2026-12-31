"""Read-only H37 P0 preflight and explicitly selected synthetic local drill."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory


WORKER = Path(__file__).resolve().parent
CONFIG = WORKER / "h37_p0_local.example.json"
FIXTURE_LIMITS = {
    "page_size": (1, 1000),
    "pages_per_tick": (1, 10),
    "heartbeat_max_age_ms": (0, 86_400_000),
    "close_grace_ms": (0, 14_400_000),
    "position_max_age_ms": (0, 86_400_000),
    "delivery_max_age_ms": (0, 86_400_000),
}
ACTIVATION_BLOCKERS = (
    "target_mac_and_single_instance_unverified",
    "production_thresholds_and_source_approval_unverified",
    "legacy_checkpoint_and_delivery_evidence_unverified",
    "real_channel_idempotency_and_receipts_unverified",
    "migration_media_recovery_and_rollback_unverified",
    "forward_acceptance_and_activation_unapproved",
)
DRILL_SOURCES = (
    "worker/h37_alert_p0.py",
    "worker/h37_alert_delivery.py",
    "worker/h37_alert_monitor.py",
    "worker/h37_alert_recovery.py",
    "worker/h37_alert.py",
    "worker/__init__.py",
    "scripts/run_h37_bear.py",
    "scripts/run_h37_bottom.py",
    "scripts/run_h37_bottom2.py",
    "scripts/run_h37_bottom_yearly.py",
    "scripts/run_h37_regime.py",
    "account_provider_config.py",
    "feishu_app_client.py",
    "feishu_notifier.py",
    "network_preflight.py",
)


def _unique_keys(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("duplicate configuration key")
        values[key] = value
    return values


def load_sample():
    if CONFIG.is_symlink() or not CONFIG.is_file():
        raise ValueError("bundled configuration must be a regular file")
    with CONFIG.open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("bundled configuration is too large")
    values = json.loads(raw, object_pairs_hook=_unique_keys)
    if not isinstance(values, dict) or values.keys() != {"schema_version", "mode", *FIXTURE_LIMITS}:
        raise ValueError("unexpected configuration schema")
    if type(values["schema_version"]) is not int or values["schema_version"] != 1 or values["mode"] != "local_only":
        raise ValueError("unsupported configuration version or mode")
    for name, (minimum, maximum) in FIXTURE_LIMITS.items():
        value = values[name]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError("invalid fixture limit")
    return values


def preflight():
    issues = []
    for source in DRILL_SOURCES:
        path = WORKER.parent / source
        if not path.is_file() or path.is_symlink():
            issues.append(f"missing_or_linked_source:{source}")
    for package in ("numpy", "pandas", "requests", "websockets"):
        try:
            version(package)
        except PackageNotFoundError:
            issues.append(f"missing_python_distribution:{package}")
    return issues


def _block_external_io(event, _args):
    if event.startswith("socket.") or event in {
        "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork", "os.forkpty",
    }:
        raise PermissionError("H37 local entry forbids network and process execution")


def _require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def _exercise(root, config, *, gap):
    from worker import h37_alert_delivery as delivery
    from worker import h37_alert_p0 as p0
    from worker.h37_alert_monitor import observe

    cursor = int(datetime(2026, 12, 31, tzinfo=timezone.utc).timestamp() * 1000)
    now = cursor + p0.BAR * (3 if gap else 2)
    price = 100.0

    def candle(start, low=price):
        return p0.Candle(start, start + p0.BAR - 1, price, price, low, price, 10.0, 5.0)

    history = [candle(cursor - offset * p0.BAR) for offset in reversed(range(p0.CONTEXT))]
    position = {"time": cursor, "price": price, "kind": "均线买盘"}
    path = root / ("gap.sqlite" if gap else "closed.sqlite")
    incident_path = path.with_suffix(".incidents.sqlite")
    p0.initialize(path, history, position, now_ms=cursor + p0.BAR)
    delivery.suspend_delivery(path, now_ms=cursor + p0.BAR, reason="synthetic_local_drill")
    bar = candle(now - p0.BAR, low=90.0)

    def source(first, end, limit):
        return [bar] if limit > 0 and first <= bar.open_time < end else []

    candidates = p0.tick(
        path, source, now_ms=now, offline_current=False,
        policy=p0.CatchupPolicy(config["page_size"], config["pages_per_tick"], None),
    )
    report = observe(
        path, incident_path, now_ms=now,
        **{name: config[name] for name in (
            "heartbeat_max_age_ms", "close_grace_ms", "position_max_age_ms", "delivery_max_age_ms",
        )},
    )
    with closing(delivery.connect(path, "ro")) as db:
        state = db.execute("SELECT cursor, position, fault, fault_open FROM progress").fetchone()
        events = db.execute("SELECT event, disposition FROM events ORDER BY bar_open, ordinal").fetchall()
        queued = db.execute("SELECT count(*) FROM outbox").fetchone()[0]
    _require(report["health"]["delivery_held"] and not candidates and queued == 0, "delivery_not_fenced")
    if gap:
        _require(
            state["cursor"] == cursor and json.loads(state["position"]) == position and not events
            and state["fault"] == "missing_closed_candle" and state["fault_open"] == cursor + p0.BAR
            and {"paused", "position_monitor_stale"} <= set(report["opened"]),
            "gap_did_not_preserve_checkpoint",
        )
    else:
        _require(
            state["cursor"] == bar.open_time and state["position"] == "null" and not report["health"]["issues"]
            and len(events) == 1 and events[0]["disposition"] == "quarantine_replay",
            "closed_candle_not_quarantined",
        )
        event = json.loads(events[0]["event"])
        _require(
            event["event"] == "止损" and event["price"] == 92.0 and event["time"] == bar.close_time
            and event["model_time_source"] == "closed_bar_end_proxy",
            "unexpected_synthetic_stop",
        )
    return {
        **report,
        "fixture_prior_cursor_ms": cursor,
        "fixture_observed_at_ms": now,
        "event_dispositions": [event["disposition"] for event in events],
        "outbox_rows": queued,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("preflight", "drill"), nargs="?", default="preflight")
    args = parser.parse_args()
    result = {
        "action": args.action,
        "production_ready": False,
        "blockers": ACTIVATION_BLOCKERS,
        "real_forward_added": 0,
    }
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        result.update(status="local_check_failed", issues=["invoke_python_with_-IB"])
        print(json.dumps(result, sort_keys=True))
        return 1

    sys.addaudithook(_block_external_io)
    code = 1
    try:
        config = load_sample()
    except (OSError, ValueError):
        result.update(status="local_check_failed", issues=["invalid_bundled_config"])
    else:
        issues = preflight()
        if issues:
            result.update(status="local_check_failed", issues=issues)
        elif args.action == "preflight":
            result.update(status="activation_blocked", config="local_only")
            code = 2
        else:
            sys.path.insert(0, str(WORKER.parent))
            try:
                # Fixed system temporary root. Ignore caller HOME, TMPDIR and state paths.
                with TemporaryDirectory(prefix="h37-p0-local-", dir=Path("/tmp").resolve()) as scratch:
                    root = Path(scratch)
                    scenarios = {
                        "closed_stop": _exercise(root, config, gap=False),
                        "gap": _exercise(root, config, gap=True),
                    }
            except (ImportError, OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
                result.update(status="local_drill_failed", issues=[type(exc).__name__])
            else:
                result.update(status="local_drill_passed", mode="synthetic_replay", scenarios=scenarios)
                code = 0
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
