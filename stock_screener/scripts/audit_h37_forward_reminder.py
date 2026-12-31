"""H37 Phase 2 read-only forward-record and reminder-runtime audit.

This script never creates, modifies, starts, stops, installs or messages any
reminder. It never opens .env files. It writes only safe metadata and aggregate
state summaries under docs/h37-gap-forward/.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[2]
STOCK_ROOT = Path(__file__).resolve().parents[1]
if str(STOCK_ROOT) not in sys.path:
    sys.path.insert(0, str(STOCK_ROOT))

from scripts.run_h37_bottom import build_entries  # noqa: E402
from scripts.run_h37_live_healthcheck import load_h4, replay  # noqa: E402


ROOT = Path.home() / "Library/Application Support/MoneyManager/h37"
PLIST = Path.home() / "Library/LaunchAgents/com.moneymanager.h37.plist"
OUT = REPO_ROOT / "docs/h37-gap-forward"
EXT = STOCK_ROOT / "data/research/archives/H37/reg_ext_20261231/raw/4h.csv"
PHASE1_AUDIT = OUT / "data_audit.json"
EFFECTIVE_BAR = pd.Timestamp("2026-12-28T00:00:00Z")
FORWARD_START = pd.Timestamp("2026-12-28T04:00:00Z")


def iso(ts: pd.Timestamp | datetime | None) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.isoformat()


def cst(ts: pd.Timestamp | datetime | None) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    return pd.Timestamp(ts).tz_convert("Asia/Shanghai").isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def file_metadata(path: Path, *, hash_content: bool = False) -> dict[str, Any]:
    display_path = path
    if path.is_relative_to(REPO_ROOT):
        display_path = path.relative_to(REPO_ROOT)
    elif path.is_relative_to(Path.home()):
        display_path = Path("~") / path.relative_to(Path.home())
    if not path.exists():
        return {"path": str(display_path), "exists": False}
    st = path.stat()
    mt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    out = {
        "path": str(display_path),
        "exists": True,
        "is_file": path.is_file(),
        "is_dir": path.is_dir(),
        "size_bytes": int(st.st_size),
        "mode": oct(st.st_mode & 0o777),
        "mtime_utc": iso(mt),
        "mtime_cst": cst(mt),
    }
    if hash_content and path.is_file():
        out["sha256"] = sha256_file(path)
    return out


def safe_plist(path: Path) -> dict[str, Any]:
    out = file_metadata(path)
    if not out["exists"]:
        return out
    try:
        data = plistlib.loads(path.read_bytes())
    except Exception as exc:
        out["parse_error"] = type(exc).__name__
        return out
    out["label_matches"] = data.get("Label") == "com.moneymanager.h37"
    out["run_at_load"] = data.get("RunAtLoad") is True
    return out


def event_fields(record: dict[str, Any]) -> dict[str, Any]:
    fields = {
        key: record[key] for key in ("price", "net") if type(record.get(key)) in (int, float)
    }
    for key, allowed in (
        ("kind", ("均线买盘", "三重底")),
        ("event", ("入场", "止损", "均线离场")),
    ):
        if key in record:
            fields[key] = record[key] if record[key] in allowed else "unknown"
    when = record.get("time")
    if type(when) is int and 0 <= when < 9_000_000_000_000:
        stamp = pd.Timestamp(when, unit="ms", tz="UTC")
        fields.update(time_utc=iso(stamp), time_cst=cst(stamp))
    if type(record.get("sent")) is bool:
        fields["sent"] = record["sent"]
    return fields


def summarize_live_json(path: Path) -> dict[str, Any]:
    out = file_metadata(path, hash_content=True)
    if not out["exists"]:
        return out
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        out["parse_error"] = type(exc).__name__
        return out
    if not isinstance(state, dict):
        return out
    last = state.get("last")
    if type(last) is int and 0 <= last < 9_000_000_000_000:
        t = pd.Timestamp(int(last), unit="ms", tz="UTC")
        out["last_ms"] = int(last)
        out["last_utc"] = iso(t)
        out["last_cst"] = cst(t)
    pos = state.get("position")
    out["position"] = event_fields(pos) if isinstance(pos, dict) else None
    events = state.get("events", [])
    events = events if isinstance(events, list) else []
    safe_events = [event_fields(event) for event in events if isinstance(event, dict)]
    out.update({
        "event_count": len(safe_events),
        "sent_count": sum(bool(e.get("sent")) for e in safe_events),
        "unsent_count": sum(e.get("sent") is False for e in safe_events),
        "event_types": sorted({str(e.get("event")) for e in safe_events}),
        "events": safe_events[-200:],
    })
    return out


def summarize_log(path: Path) -> dict[str, Any]:
    out = file_metadata(path, hash_content=True)
    if not out["exists"]:
        return out
    counts = {"lines": 0, "success_checks": 0, "startup": 0, "send_success": 0,
              "send_pending": 0, "errors": 0}
    last_ts = None
    last_success_ts = None
    last_error_ts = None
    ts_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                counts["lines"] += 1
                m = ts_re.match(line)
                ts = pd.Timestamp(m.group(1)).tz_localize("Asia/Shanghai").tz_convert("UTC") if m else None
                if ts is not None:
                    last_ts = ts
                if "已检查至北京时间" in line:
                    counts["success_checks"] += 1
                    if ts is not None:
                        last_success_ts = ts
                if "H37 线上生效版启动" in line:
                    counts["startup"] += 1
                if "飞书已发" in line:
                    counts["send_success"] += 1
                if "飞书待发" in line:
                    counts["send_pending"] += 1
                if "检查异常" in line or "Traceback" in line or "ERROR" in line:
                    counts["errors"] += 1
                    if ts is not None:
                        last_error_ts = ts
    except Exception as exc:
        out["read_error"] = type(exc).__name__
    out.update({
        "counts": counts,
        "last_log_time_utc": iso(last_ts),
        "last_success_check_utc": iso(last_success_ts),
        "last_error_utc": iso(last_error_ts),
        "last_log_time_cst": cst(last_ts),
        "last_success_check_cst": cst(last_success_ts),
        "log_content_copied": False,
        "note": "Only aggregate timestamps/keyword counts are retained; raw log text is not copied.",
    })
    return out


def launchctl_state() -> dict[str, Any]:
    uid = os.getuid()
    target = f"gui/{uid}/com.moneymanager.h37"
    p = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
    safe = {}
    for line in p.stdout.splitlines():
        field, sep, value = line.strip().partition(" = ")
        if not sep:
            continue
        if field in {"pid", "last exit code"} and re.fullmatch(r"-?\d+", value):
            safe[field] = int(value)
        if field == "state" and value in {"running", "waiting", "not running", "spawn scheduled"}:
            safe[field] = value
    l = subprocess.run(["launchctl", "list"], capture_output=True, text=True)
    listed = None
    if l.returncode == 0:
        for line in l.stdout.splitlines():
            parts = line.split(None, 2)
            if len(parts) == 3 and parts[2] == "com.moneymanager.h37":
                listed = {"pid": parts[0], "status": parts[1], "label": parts[2]}
                break
    return {
        "target": target,
        "print_returncode": int(p.returncode),
        "loaded_by_print": bool(p.returncode == 0),
        "safe_print_fields": safe,
        "not_found": p.returncode == 113,
        "launchctl_list_returncode": int(l.returncode),
        "launchctl_list_match": listed,
    }


def processes() -> list[int]:
    p = subprocess.run(["pgrep", "-u", str(os.getuid()), "-f", r"worker\.h37_alert|h37_alert\.py"], capture_output=True, text=True)
    return [int(pid) for pid in p.stdout.splitlines() if pid.isdecimal()]


def walk_matching(root: Path, patterns: tuple[str, ...], *, max_depth: int = 5, skip: set[str] | None = None) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    skip = skip or set()
    found: list[dict[str, Any]] = []
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root)
        depth = len(rel.parts)
        dirnames[:] = [d for d in dirnames if d not in skip and depth < max_depth]
        for name in filenames:
            if any(name == pat or Path(name).match(pat) for pat in patterns):
                path = Path(dirpath) / name
                meta = file_metadata(path)
                meta["display_path"] = str(path.relative_to(root))
                found.append(meta)
    return sorted(found, key=lambda x: x["display_path"])


def current_forward_state(now: pd.Timestamp) -> dict[str, Any]:
    latest_open = now.floor("4h") - pd.Timedelta(hours=4)
    latest_close = latest_open + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1)
    phase1 = json.loads(PHASE1_AUDIT.read_text(encoding="utf-8"))
    d40_last_open = pd.Timestamp(phase1["original_last_open_utc"])
    ext_hash = sha256_file(EXT)
    if ext_hash != phase1["existing_extended_sha256_after"]:
        raise ValueError("D40-EXT SHA256 differs from Phase 1 evidence")
    original_hash = sha256_file(Path(phase1["original_path"]))
    if original_hash != phase1["original_sha256_after"]:
        raise ValueError("D40 SHA256 differs from Phase 1 evidence")
    ext = load_h4(EXT)
    ext = ext.loc[ext["close_ts"] < now]
    ext_last_open = ext.index[-1]
    ext_last_close = ext["close_ts"].iloc[-1]
    entries = build_entries(ext)
    flags = (entries["A1"].to_numpy(bool) | entries["A6"].to_numpy(bool))
    effective_mask = (ext.index >= EFFECTIVE_BAR) & flags
    forward_signals = [{
        "signal_bar_open_utc": iso(ext.index[i]),
        "signal_confirmed_at_utc": iso(ext["close_ts"].iloc[i]),
        "signal_confirmed_at_cst": cst(ext["close_ts"].iloc[i]),
        "rules": [rule for rule in ("A1", "A6") if bool(entries[rule].iloc[i])],
        "entry_time_if_taken_utc": iso(pd.Timestamp(ext.index[i + 1])) if i + 1 < len(ext) else None,
    } for i in [int(x) for x in effective_mask.nonzero()[0]]]
    eligible_entries = [x for x in forward_signals if x["entry_time_if_taken_utc"] and pd.Timestamp(x["entry_time_if_taken_utc"]) >= FORWARD_START]

    # Use the same full-account replay as the H37 health check. The existing
    # engine reserves the last bar for valuation, so surface any terminal signals.
    trades, _ = replay(ext, entries)
    if trades.empty:
        forward_trades = trades
        closed_count = open_count = 0
    else:
        entry_times = pd.to_datetime(trades["entry_time"], format="ISO8601", utc=True)
        forward_trades = trades[entry_times >= FORWARD_START]
        closed_count = int(forward_trades["closed"].sum())
        open_count = len(forward_trades) - closed_count
    span_end = min(ext_last_close, latest_close)
    elapsed = (span_end - FORWARD_START).total_seconds() if span_end > FORWARD_START else 0.0
    return {
        "checked_at_utc": iso(now), "checked_at_cst": cst(now),
        "current_latest_closed_open_utc": iso(latest_open),
        "current_latest_closed_open_cst": cst(latest_open),
        "current_latest_closed_close_utc": iso(latest_close),
        "current_latest_closed_close_cst": cst(latest_close),
        "phase1_verified_extended_path": str(EXT.relative_to(REPO_ROOT)),
        "extended_sha256": ext_hash,
        "original_d40_sha256": original_hash,
        "offline_baseline_trade_count": len(trades),
        "offline_terminal_signal_count": int(flags[-2:].sum()),
        "extended_last_open_utc": iso(ext_last_open), "extended_last_close_utc": iso(ext_last_close),
        "extended_covers_current_latest_closed": bool(ext_last_open >= latest_open),
        "effective_bar_open_utc": iso(EFFECTIVE_BAR),
        "forward_sample_start_utc": iso(FORWARD_START),
        "offline_snapshot_only": True,
        "offline_raw_signals_on_or_after_effective_bar": int(len(forward_signals)),
        "offline_signals_after_d40_last_open": int((flags & (ext.index > d40_last_open)).sum()),
        "offline_signals_eligible_for_entry_at_or_after_forward_start": int(len(eligible_entries)),
        "offline_forward_closed_trades": closed_count,
        "offline_forward_open_positions": open_count,
        "offline_forward_signal_count": int(len(eligible_entries)),
        "offline_forward_trade_count": int(len(forward_trades)),
        "offline_forward_time_span_seconds": float(elapsed),
        "offline_forward_time_span_days": float(elapsed / 86400.0),
        "offline_forward_elapsed_months_approx": float(elapsed / 86400.0 / 30.4375),
        "forward_signal_records_observed": forward_signals,
        "acceptance_standard": {
            "source": "docs/quant-research-h37-spec.md H37-LIVE section / 生效后的约定",
            "verbatim": "前向样本从 2026-12-28 04:00 UTC 之后买入的交易算起，逐笔记录信号时间、买卖价和净收益。满 30 笔或满 12 个月（先到者）时评估：前向每笔均值为正且夏普不低于同期持有，视为获得前向支持；否则停止使用。",
            "status": "unchanged",
            "verified_forward_trades": None, "target_trades": 30,
            "elapsed_months_approx": float(elapsed / 86400.0 / 30.4375), "target_months": 12,
            "evaluable": False,
            "note": "提高胜率及原45赢家最多丢4笔已取消为验收标准，仅作描述；不能替代上述原前向验收标准。",
        },
        "true_forward_records_observed": 0,
        "true_forward_note": "No live.json/log record exists in this environment; zero observed records is an evidence absence, not proof that no external reminder ran.",
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    now = pd.Timestamp.now(tz="UTC")
    target_files = {
        "live.json": ROOT / "live.json",
        "worker.log": ROOT / "worker.log",
        "worker.lock": ROOT / "worker.lock",
        "state.json": ROOT / "state.json",
        "code/.env": ROOT / "code/.env",
    }
    file_checks = {}
    for label, path in target_files.items():
        # Explicitly do not hash/read .env.
        file_checks[label] = file_metadata(path, hash_content=label != "code/.env")
        file_checks[label]["content_read"] = False if label == "code/.env" else None

    live = summarize_live_json(target_files["live.json"])
    log = summarize_log(target_files["worker.log"])
    plist = safe_plist(PLIST)
    launchctl = launchctl_state()
    proc = processes()

    # Bounded filename-only searches for H37-related state/log files.
    user_state_dir = ROOT.parent
    search = {
        "reminder_root_exists": ROOT.exists(),
        "reminder_root_metadata": file_metadata(ROOT),
        "money_manager_app_support_h37_named_files": walk_matching(user_state_dir, ("*h37*", "live.json", "worker.log", "worker.lock", "state.json"), max_depth=5, skip={"mysql"}),
        "library_logs_h37_named_files": walk_matching(Path.home() / "Library/Logs", ("*h37*",), max_depth=4),
        "launch_agents_h37_named_files": walk_matching(Path.home() / "Library/LaunchAgents", ("*h37*", "com.moneymanager.h37.plist"), max_depth=1),
        "repo_h37_state_log_files": walk_matching(REPO_ROOT, ("live.json", "worker.log", "worker.lock", "state.json", "*h37*.log"), max_depth=6, skip={".git", ".venv", "node_modules"}),
    }

    env_meta = file_checks["code/.env"]
    if env_meta.get("exists"):
        env_meta["note"] = "Existence/metadata only; contents not opened and never included."
    else:
        env_meta["note"] = "Absent; no environment file read."

    can_confirm_runtime = bool(live.get("event_count") or log.get("last_success_check_utc"))
    reminder = {
        "audited_at_utc": iso(now), "audited_at_cst": cst(now),
        "reminder_root": file_metadata(ROOT)["path"],
        "files": file_checks,
        "live_state": live,
        "worker_log": log,
        "launch_agent_plist": plist,
        "launchctl": launchctl,
        "matching_processes": proc,
        "filesystem_search": search,
        "privacy_and_safety": {
            "env_contents_opened": False,
            "secrets_or_webhook_printed": False,
            "reminder_started_stopped_installed_or_messaged": False,
            "live_json_modified": False,
        },
        "conclusion": {
            "live_json_found": bool(live.get("exists")),
            "worker_log_found": bool(log.get("exists")),
            "env_file_found": bool(env_meta.get("exists")),
            "launch_agent_plist_found": bool(plist.get("exists")),
            "launch_service_loaded": bool(launchctl.get("loaded_by_print") or launchctl.get("launchctl_list_match")),
            "process_running": bool(proc),
            "can_confirm_true_forward_runtime_evidence": can_confirm_runtime,
        },
    }
    write_path = OUT / "phase2_reminder_audit.json"
    write_path.write_text(json.dumps(reminder, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    forward = current_forward_state(now)
    # Actual live records, if a future run has them; remain explicitly separate from offline counts.
    if live.get("exists"):
        forward["true_forward_records_observed"] = int(live.get("event_count", 0))
        forward["true_forward_event_count"] = int(live.get("event_count", 0))
        forward["true_forward_sent_count"] = int(live.get("sent_count", 0))
        forward["true_forward_position"] = live.get("position")
        forward["true_forward_last_utc"] = live.get("last_utc")
        forward["true_forward_note"] = "live.json found; inspect live_state for sanitized position/events."
    else:
        forward["true_forward_event_count"] = 0
        forward["true_forward_sent_count"] = 0
        forward["true_forward_position"] = None
        forward["true_forward_last_utc"] = None
        if log.get("exists"):
            forward["true_forward_note"] = "worker.log exists but live.json is absent; runtime logs may exist, but structured position/events are unavailable."
        else:
            forward["true_forward_note"] = "No live.json or worker.log exists in this environment; zero observed records is an evidence absence, not proof that no external reminder ran."
    forward["true_forward_runtime_evidence_available"] = can_confirm_runtime
    forward["reminder_runtime_conclusion"] = reminder["conclusion"]
    (OUT / "phase2_forward_state.json").write_text(json.dumps(forward, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    rows = [
        ("reminder_root_exists", ROOT.exists()),
        ("live_json_exists", bool(live.get("exists"))),
        ("worker_log_exists", bool(log.get("exists"))),
        ("worker_lock_exists", bool(file_checks["worker.lock"].get("exists"))),
        ("env_file_exists", bool(env_meta.get("exists"))),
        ("launch_agent_plist_exists", bool(plist.get("exists"))),
        ("launch_service_loaded", bool(launchctl.get("loaded_by_print") or launchctl.get("launchctl_list_match"))),
        ("process_running", bool(proc)),
        ("true_forward_records_observed", int(forward.get("true_forward_records_observed", 0))),
        ("offline_forward_signals", int(forward.get("offline_forward_signal_count", 0))),
        ("offline_forward_trades", int(forward.get("offline_forward_trade_count", 0))),
        ("offline_forward_open_positions", int(forward.get("offline_forward_open_positions", 0))),
        ("verified_forward_trades_observed", 0 if not can_confirm_runtime else "requires reconciliation"),
        ("forward_trade_target", 30),
        ("forward_elapsed_months_12", f"{forward['acceptance_standard']['elapsed_months_approx']:.6f}/12"),
        ("extended_covers_current_latest_closed", bool(forward.get("extended_covers_current_latest_closed"))),
    ]
    pd.DataFrame(rows, columns=["check", "value"]).to_csv(OUT / "phase2_audit_summary.csv", index=False)
    print(json.dumps({"reminder_conclusion": reminder["conclusion"], "forward": {k: forward[k] for k in (
        "checked_at_utc", "current_latest_closed_open_utc", "extended_last_open_utc", "extended_covers_current_latest_closed",
        "offline_raw_signals_on_or_after_effective_bar", "offline_forward_signal_count", "offline_forward_trade_count",
        "offline_forward_open_positions", "acceptance_standard", "true_forward_records_observed", "true_forward_note")}},
        ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
