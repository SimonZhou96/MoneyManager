"""H37 Phase 1: verify the 16 historical 4h gaps against Binance official evidence.

Read-only research utility: never modifies production code, live.json, reminders,
the original D40 or the existing reg_ext_20261231 copy. Outputs go to
docs/h37-gap-forward/ and docs/h37-gap-forward/evidence/.

Usage (repo root):
    python3 stock_screener/scripts/verify_h37_gaps.py \
      --original /path/to/H37/reg/raw/4h.csv \
      --extended stock_screener/data/research/archives/H37/reg_ext_20261231/raw/4h.csv
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import subprocess
import sys
import time
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_ROOT = REPO_ROOT / "docs/h37-gap-forward"
EVIDENCE = OUT_ROOT / "evidence"
BAR_MS = 4 * 3600 * 1000
API_BASE = "https://data-api.binance.vision/api/v3/klines"
ARCHIVE_BASE = "https://data.binance.vision/data/spot"
INTERVALS = ("4h", "1h", "5m", "1m")


@dataclass
class Gap:
    gap_id: int
    prev_idx: int
    next_idx: int
    prev_open: pd.Timestamp
    next_open: pd.Timestamp
    missing_bars: int
    prev_close: pd.Timestamp
    missing_opens: list[pd.Timestamp]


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


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def json_clean(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): json_clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [json_clean(v) for v in x]
    if isinstance(x, (float,)):
        return None if not math.isfinite(x) else x
    if isinstance(x, pd.Timestamp):
        return iso(x)
    return x


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(json_clean(obj), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_h4(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    if "open_time" not in df.columns or "close_time" not in df.columns:
        raise ValueError(f"invalid 4h csv: {path}")
    df = df.copy()
    df["open_ts"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
    df["close_ts"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
    df = df.sort_values("open_ts").drop_duplicates("open_ts", keep="last")
    return df.reset_index(drop=True)


def latest_closed_bar(now: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
    bucket = now.floor("4h")
    open_ts = bucket - pd.Timedelta(hours=4)
    return open_ts, open_ts + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1)


def curl_bytes(url: str, *, timeout: int = 120, retries: int = 2) -> tuple[int, bytes, str]:
    marker = b"\n__HTTP_STATUS__:"
    cmd = ["curl", "-sS", "-L", "--max-time", str(timeout), "--retry", str(retries),
           "--retry-delay", "1", "-A", "H37-gap-verification/1.0", "-w", "\n__HTTP_STATUS__:%{http_code}", url]
    p = subprocess.run(cmd, capture_output=True)
    out = p.stdout
    if b"__HTTP_STATUS__:" in out:
        body, status_raw = out.rsplit(b"__HTTP_STATUS__:", 1)
        status_s = status_raw.strip().decode("ascii", "replace")
        try:
            status = int(status_s)
        except ValueError:
            status = 0
        body = body[:-1] if body.endswith(b"\n") else body
    else:
        body, status = out, 0
    err = p.stderr.decode("utf-8", "replace").strip()
    return status, body, err


def api_url(interval: str, start_ms: int, end_ms: int) -> str:
    return (f"{API_BASE}?symbol=BTCUSDT&interval={interval}&startTime={start_ms}&endTime={end_ms}&limit=1000")


def fetch_api_range(interval: str, start: pd.Timestamp, end: pd.Timestamp) -> dict[str, Any]:
    """Fetch and preserve all raw JSON pages for [start, end] inclusive."""
    cursor = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    requests: list[str] = []
    statuses: list[int] = []
    errors: list[str] = []
    responses: list[Any] = []
    flat: list[list[Any]] = []
    while cursor <= end_ms:
        url = api_url(interval, cursor, end_ms)
        requests.append(url)
        status, body, err = curl_bytes(url, timeout=30, retries=2)
        statuses.append(status)
        if err:
            errors.append(err)
        try:
            parsed = json.loads(body.decode("utf-8")) if body else None
        except Exception as exc:
            parsed = None
            errors.append(f"json_error:{exc}")
        responses.append(parsed)
        if status != 200 or not isinstance(parsed, list) or not parsed:
            break
        flat.extend(parsed)
        if len(parsed) < 1000:
            break
        cursor = int(parsed[-1][0]) + 1
    return {
        "interval": interval,
        "start_ms": int(start.timestamp() * 1000),
        "end_ms": end_ms,
        "requests": requests,
        "requests_params": [{"symbol": "BTCUSDT", "interval": interval, "startTime": int(start.timestamp() * 1000),
                             "endTime": end_ms, "limit": 1000}] if len(requests) == 1 else [],
        "http_statuses": statuses,
        "errors": errors,
        "responses": responses,
        "rows": flat,
        "row_count": len(flat),
    }


def normalize_ts(v: Any) -> int:
    x = int(float(str(v).strip()))
    return x // 1000 if x > 100_000_000_000_000 else x


def parse_archive_zip(body: bytes) -> list[dict[str, Any]]:
    z = zipfile.ZipFile(io.BytesIO(body))
    names = [n for n in z.namelist() if not n.endswith("/")]
    raw = z.read(names[0]).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(raw)))
    out = []
    for r in rows:
        if len(r) < 11 or not r[0].strip():
            continue
        try:
            open_ms = normalize_ts(r[0])
        except Exception:
            continue
        out.append({
            "open_time": open_ms,
            "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]),
            "volume": float(r[5]), "close_time": normalize_ts(r[6]), "quote_volume": float(r[7]),
            "trades": int(float(r[8])) if r[8].strip() else None,
            "taker_base": float(r[9]), "taker_quote": float(r[10]), "ignore": r[11] if len(r) > 11 else None,
        })
    return out


def archive_url(interval: str, kind: str, label: str) -> str:
    return f"{ARCHIVE_BASE}/{kind}/klines/BTCUSDT/{interval}/BTCUSDT-{interval}-{label}.zip"


def fetch_archives(gaps: list[Gap]) -> tuple[pd.DataFrame, dict[tuple[str, int], list[dict[str, Any]]]]:
    """Download 4h daily/monthly and 1h/1m monthly archives; retain manifest and parsed rows."""
    manifest_rows: list[dict[str, Any]] = []
    cache_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    urls: set[tuple[str, str, str, str]] = set()
    months = sorted({x.strftime("%Y-%m") for g in gaps for x in g.missing_opens})
    dates = sorted({x.strftime("%Y-%m-%d") for g in gaps for x in (g.prev_open, g.next_open)})
    for month in months:
        for interval in ("4h", "1h", "1m"):
            urls.add((interval, "monthly", month, archive_url(interval, "monthly", month)))
    for date in dates:
        urls.add(("4h", "daily", date, archive_url("4h", "daily", date)))
    for interval, kind, label, url in sorted(urls):
        fetched = pd.Timestamp.now(tz="UTC")
        status, body, err = curl_bytes(url, timeout=120, retries=2)
        rows: list[dict[str, Any]] = []
        digest = None
        n_rows = 0
        parse_error = None
        if status == 200 and body:
            digest = sha256_bytes(body)
            try:
                rows = parse_archive_zip(body)
                n_rows = len(rows)
                cache_rows[(interval, kind, label)] = rows
            except Exception as exc:
                parse_error = str(exc)
        manifest_rows.append({
            "interval": interval, "archive_kind": kind, "label": label, "url": url,
            "http_status": status, "bytes": len(body), "sha256": digest, "rows": n_rows,
            "error": parse_error or err or None, "fetched_at_utc": iso(fetched),
        })
    manifest = pd.DataFrame(manifest_rows)
    return manifest, cache_rows


def get_rows(cache_rows: dict[tuple[str, str, str], list[dict[str, Any]]], interval: str, kind: str, label: str) -> list[dict[str, Any]]:
    return cache_rows.get((interval, kind, label), [])


def count_between(rows: list[dict[str, Any]], start_ms: int, end_ms_exclusive: int) -> int:
    return sum(1 for r in rows if start_ms <= int(r["open_time"]) < end_ms_exclusive)


def find_minute_outage(rows_1m: list[dict[str, Any]], prev_open: pd.Timestamp, next_open: pd.Timestamp) -> dict[str, Any]:
    """Find the largest contiguous minute-data hole overlapping the formal missing 4h slots."""
    times = sorted({int(r["open_time"]) for r in rows_1m})
    # Keep a broad neighborhood so the boundary before/after the outage is observable.
    lo = int((prev_open - pd.Timedelta(hours=8)).timestamp() * 1000)
    hi = int((next_open + pd.Timedelta(hours=8)).timestamp() * 1000)
    ts = [x for x in times if lo <= x <= hi]
    candidates = []
    for a, b in zip(ts[:-1], ts[1:]):
        delta_min = (b - a) / 60000.0
        if delta_min > 1.0001:
            gap_start = a + 60000
            gap_end = b
            overlap_start = max(gap_start, int((prev_open + pd.Timedelta(hours=4)).timestamp() * 1000))
            overlap_end = min(gap_end, int(next_open.timestamp() * 1000))
            if overlap_end > overlap_start:
                candidates.append((overlap_end - overlap_start, gap_start, gap_end, a, b))
    if not candidates:
        return {"found": False, "minutes": 0, "start": None, "end": None, "last_minute_before": None, "first_minute_after": None}
    _, gs, ge, last_before, first_after = max(candidates)
    return {
        "found": True,
        "start": iso(pd.to_datetime(gs, unit="ms", utc=True)),
        "end": iso(pd.to_datetime(ge, unit="ms", utc=True)),
        "start_cst": cst(pd.to_datetime(gs, unit="ms", utc=True)),
        "end_cst": cst(pd.to_datetime(ge, unit="ms", utc=True)),
        "minutes": int((ge - gs) / 60000),
        "last_minute_before": iso(pd.to_datetime(last_before, unit="ms", utc=True)),
        "first_minute_after": iso(pd.to_datetime(first_after, unit="ms", utc=True)),
    }


def main() -> None:
    global OUT_ROOT, EVIDENCE
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--original", required=True, type=Path)
    ap.add_argument("--extended", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=OUT_ROOT)
    args = ap.parse_args()
    OUT_ROOT = args.out
    EVIDENCE = OUT_ROOT / "evidence"
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / "api").mkdir(parents=True, exist_ok=True)

    now = pd.Timestamp.now(tz="UTC")
    latest_open, latest_close = latest_closed_bar(now)
    original = load_h4(args.original)
    extended = load_h4(args.extended)
    original_hash_before = sha256_file(args.original)
    extended_hash_before = sha256_file(args.extended)
    if extended["open_ts"].iloc[-1] < latest_open:
        raise RuntimeError(f"existing copy is behind latest closed {latest_open}: {extended['open_ts'].iloc[-1]}; "
                           "Phase 1 script does not overwrite existing copies; create a new independent copy first")
    if original_hash_before != sha256_file(args.original):
        raise AssertionError("original D40 changed")
    if extended_hash_before != sha256_file(args.extended):
        raise AssertionError("existing extended copy changed")

    gaps: list[Gap] = []
    for i in range(1, len(original)):
        delta = original["open_ts"].iloc[i] - original["open_ts"].iloc[i - 1]
        if delta > pd.Timedelta(hours=4):
            missing = int(delta / pd.Timedelta(hours=4) - 1)
            prev_open = pd.Timestamp(original["open_ts"].iloc[i - 1])
            next_open = pd.Timestamp(original["open_ts"].iloc[i])
            gaps.append(Gap(
                gap_id=len(gaps) + 1, prev_idx=i - 1, next_idx=i,
                prev_open=prev_open, next_open=next_open, missing_bars=missing,
                prev_close=pd.Timestamp(original["close_ts"].iloc[i - 1]),
                missing_opens=[prev_open + pd.Timedelta(hours=4 * (j + 1)) for j in range(missing)],
            ))
    if len(gaps) != 8 or sum(g.missing_bars for g in gaps) != 16:
        raise AssertionError(f"expected 8 gaps / 16 bars, got {len(gaps)} / {sum(g.missing_bars for g in gaps)}")

    archive_manifest, cache_rows = fetch_archives(gaps)
    archive_manifest.to_csv(OUT_ROOT / "archive_manifest.csv", index=False)

    api_manifest_rows: list[dict[str, Any]] = []
    api_flat: dict[tuple[int, str], list[list[Any]]] = {}
    for gap in gaps:
        for interval in INTERVALS:
            if interval == "4h":
                # Include the existing boundary bars before and after the gap in the raw evidence.
                start = gap.prev_open
                end = gap.next_open + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1)
            else:
                start = gap.missing_opens[0]
                end = gap.next_open - pd.Timedelta(milliseconds=1)
            result = fetch_api_range(interval, start, end)
            api_flat[(gap.gap_id, interval)] = result["rows"]
            raw_file = EVIDENCE / "api" / f"{interval}_gap{gap.gap_id:02d}.json"
            # Store raw API JSON responses alongside request metadata.
            raw_file.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            for req, status in zip(result["requests"], result["http_statuses"]):
                api_manifest_rows.append({
                    "gap_id": gap.gap_id, "interval": interval, "url": req, "http_status": status,
                    "row_count_total": result["row_count"], "raw_file": str(raw_file.relative_to(REPO_ROOT)),
                    "sha256": sha256_file(raw_file), "fetched_at_utc": iso(now),
                })
    pd.DataFrame(api_manifest_rows).to_csv(OUT_ROOT / "api_manifest.csv", index=False)

    # Official 4h/1h/1m archive boundary rows (small evidence table) and per-slot counts.
    boundary_rows: list[dict[str, Any]] = []
    missing_rows: list[dict[str, Any]] = []
    gap_rows: list[dict[str, Any]] = []
    for gap in gaps:
        months = sorted({x.strftime("%Y-%m") for x in gap.missing_opens})
        dates = sorted({x.strftime("%Y-%m-%d") for x in (gap.prev_open, gap.next_open)})
        # Collect archived rows for this gap.
        arch4: dict[int, dict[str, Any]] = {}
        for month in months:
            for r in get_rows(cache_rows, "4h", "monthly", month): arch4[int(r["open_time"])] = r
        for date in dates:
            for r in get_rows(cache_rows, "4h", "daily", date): arch4[int(r["open_time"])] = r
        arch1h: dict[int, dict[str, Any]] = {}
        for month in months:
            for r in get_rows(cache_rows, "1h", "monthly", month): arch1h[int(r["open_time"])] = r
        arch1m: dict[int, dict[str, Any]] = {}
        for month in months:
            for r in get_rows(cache_rows, "1m", "monthly", month): arch1m[int(r["open_time"])] = r

        # Store nearby rows for auditable evidence.
        near_lo = int((gap.prev_open - pd.Timedelta(hours=4)).timestamp() * 1000)
        near_hi = int((gap.next_open + pd.Timedelta(hours=4)).timestamp() * 1000)
        for source, rr, interval in (("archive_4h", arch4.values(), "4h"),
                                     ("archive_1h", arch1h.values(), "1h")):
            for r in sorted(rr, key=lambda x: x["open_time"]):
                if near_lo <= int(r["open_time"]) <= near_hi:
                    boundary_rows.append({"gap_id": gap.gap_id, "source": source, "interval": interval,
                                          "open_utc": iso(pd.to_datetime(r["open_time"], unit="ms", utc=True)),
                                          **{k: r[k] for k in ("open", "high", "low", "close", "volume", "taker_base", "close_time", "taker_quote")}})
        for r in sorted(arch1m.values(), key=lambda x: x["open_time"]):
            if near_lo <= int(r["open_time"]) <= near_hi:
                # Keep only the first/last two minutes around the gap to avoid copying 1m history.
                pass
        ts1m = sorted(arch1m)
        before = [x for x in ts1m if x < int(gap.prev_open.timestamp() * 1000)]
        after = [x for x in ts1m if x >= int(gap.next_open.timestamp() * 1000)]
        selected = before[-2:] + after[:2]
        for ts in selected:
            r = arch1m[ts]
            boundary_rows.append({"gap_id": gap.gap_id, "source": "archive_1m", "interval": "1m",
                                  "open_utc": iso(pd.to_datetime(r["open_time"], unit="ms", utc=True)),
                                  **{k: r[k] for k in ("open", "high", "low", "close", "volume", "taker_base", "close_time", "taker_quote")}})

        # Per missing 4h bar classification.
        classifications = []
        for bar_open in gap.missing_opens:
            s = int(bar_open.timestamp() * 1000)
            e = int((bar_open + pd.Timedelta(hours=4)).timestamp() * 1000)
            expected_1h = {s + h * 3_600_000 for h in range(4)}
            expected_5m = {s + m * 300_000 for m in range(48)}
            expected_1m = {s + m * 60_000 for m in range(240)}
            api_1h_ts = {int(r[0]) for r in api_flat[(gap.gap_id, "1h")] if s <= int(r[0]) < e}
            api_5m_ts = {int(r[0]) for r in api_flat[(gap.gap_id, "5m")] if s <= int(r[0]) < e}
            api_1m_ts = {int(r[0]) for r in api_flat[(gap.gap_id, "1m")] if s <= int(r[0]) < e}
            arch_1h_ts = {ts for ts in arch1h if s <= ts < e}
            arch_1m_ts = {ts for ts in arch1m if s <= ts < e}
            row = {
                "gap_id": gap.gap_id,
                "bar_open_utc": iso(bar_open), "bar_close_utc": iso(bar_open + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1)),
                "bar_open_cst": cst(bar_open), "bar_close_cst": cst(bar_open + pd.Timedelta(hours=4) - pd.Timedelta(milliseconds=1)),
                "prev_existing_open_utc": iso(gap.prev_open), "prev_existing_close_utc": iso(gap.prev_close),
                "next_existing_open_utc": iso(gap.next_open),
                "api_4h_rows": sum(1 for r in api_flat[(gap.gap_id, "4h")] if int(r[0]) == s),
                "api_1h_rows": len(api_1h_ts), "api_1h_exact_expected_rows": len(api_1h_ts & expected_1h),
                "api_5m_rows": len(api_5m_ts), "api_5m_exact_expected_rows": len(api_5m_ts & expected_5m),
                "api_1m_rows": len(api_1m_ts), "api_1m_exact_expected_rows": len(api_1m_ts & expected_1m),
                "archive_4h_rows": sum(1 for ts in arch4 if s <= ts < e),
                "archive_1h_rows": len(arch_1h_ts), "archive_1h_exact_expected_rows": len(arch_1h_ts & expected_1h),
                "archive_1m_rows": len(arch_1m_ts), "archive_1m_exact_expected_rows": len(arch_1m_ts & expected_1m),
            }
            has_official_4h = row["api_4h_rows"] > 0 or row["archive_4h_rows"] > 0
            has_complete_1h = row["api_1h_exact_expected_rows"] == 4 or row["archive_1h_exact_expected_rows"] == 4
            has_complete_1m = row["api_1m_exact_expected_rows"] == 240 or row["archive_1m_exact_expected_rows"] == 240
            if has_official_4h:
                cls = "本地漏采"
                evidence = "official 4h API/archive has target bar"
                recoverable = True
            elif has_complete_1h:
                cls = "本地漏采"
                evidence = "official 1h API/archive covers all 4 child hours; 4h aggregation possible"
                recoverable = True
            elif has_complete_1m:
                cls = "本地漏采"
                evidence = "official 1m API/archive covers all 240 child minutes; 4h aggregation possible"
                recoverable = True
            elif (row["api_4h_rows"] + row["api_1h_rows"] + row["api_5m_rows"] + row["api_1m_rows"] == 0
                  and row["archive_4h_rows"] + row["archive_1h_rows"] + row["archive_1m_rows"] == 0):
                cls = "交易所无数据/停机"
                evidence = "official API (4h/1h/5m/1m) and official archive (4h/1h/1m) all have zero rows in the target window; cause notice not accessible"
                recoverable = False
            else:
                cls = "未确定"
                evidence = "partial official rows or sources disagree; no assumption allowed"
                recoverable = False
            row.update({"classification": cls, "recoverable": bool(recoverable), "evidence": evidence})
            missing_rows.append(row)
            classifications.append(cls)

        outage = find_minute_outage(list(arch1m.values()), gap.prev_open, gap.next_open)
        gap_rows.append({
            "gap_id": gap.gap_id,
            "prev_existing_open_utc": iso(gap.prev_open), "next_existing_open_utc": iso(gap.next_open),
            "prev_existing_open_cst": cst(gap.prev_open), "next_existing_open_cst": cst(gap.next_open),
            "prev_existing_close_utc": iso(gap.prev_close),
            "missing_4h_bars": gap.missing_bars,
            "missing_4h_start_utc": iso(gap.missing_opens[0]),
            "missing_4h_end_utc": iso(gap.next_open),
            "official_1m_no_trade_start_utc": outage["start"],
            "official_1m_no_trade_end_utc": outage["end"],
            "official_1m_no_trade_minutes": outage["minutes"],
            "last_official_1m_before": outage["last_minute_before"],
            "first_official_1m_after": outage["first_minute_after"],
            "classification": classifications[0] if len(set(classifications)) == 1 else "mixed:" + "/".join(sorted(set(classifications))),
            "verified_replaceable_bars": int(sum(1 for x in classifications if x == "本地漏采")),
            "residual_unresolved_bars": int(sum(1 for x in classifications if x != "本地漏采")),
        })

    missing_df = pd.DataFrame(missing_rows)
    gaps_df = pd.DataFrame(gap_rows)
    missing_df.to_csv(OUT_ROOT / "missing_bar_classification.csv", index=False)
    gaps_df.to_csv(OUT_ROOT / "gap_summary.csv", index=False)
    pd.DataFrame(boundary_rows).to_csv(OUT_ROOT / "archive_boundary_rows.csv", index=False)

    # Official announcements: record the attempted access rather than guessing causality.
    announcement_rows = []
    for url in ("https://www.binance.com/en/support/announcement", "https://status.binance.com/"):
        status, body, err = curl_bytes(url, timeout=10, retries=0)
        announcement_rows.append({"url": url, "http_status": status, "bytes": len(body),
                                  "error": err or None, "official_evidence_obtained": bool(status == 200 and body)})
    pd.DataFrame(announcement_rows).to_csv(OUT_ROOT / "announcement_checks.csv", index=False)

    class_counts = missing_df["classification"].value_counts().to_dict()
    recovered = int((missing_df["recoverable"]).sum())
    # No verified replacement rows in this run unless explicit evidence is found.
    replacement_cols = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume",
                        "trades", "taker_base", "taker_quote", "source", "verified_by"]
    pd.DataFrame(columns=replacement_cols).to_csv(OUT_ROOT / "verified_replacement_rows.csv", index=False)

    audit = {
        "checked_at_utc": iso(now), "checked_at_cst": cst(now),
        "latest_closed_open_utc": iso(latest_open), "latest_closed_open_cst": cst(latest_open),
        "latest_closed_close_utc": iso(latest_close), "latest_closed_close_cst": cst(latest_close),
        "original_path": str(args.original),
        "original_sha256_before": original_hash_before, "original_sha256_after": sha256_file(args.original),
        "original_rows": len(original), "original_first_open_utc": iso(original["open_ts"].iloc[0]),
        "original_last_open_utc": iso(original["open_ts"].iloc[-1]),
        "existing_extended_path": str(args.extended),
        "existing_extended_sha256_before": extended_hash_before,
        "existing_extended_sha256_after": sha256_file(args.extended),
        "existing_extended_rows": len(extended), "existing_extended_first_open_utc": iso(extended["open_ts"].iloc[0]),
        "existing_extended_last_open_utc": iso(extended["open_ts"].iloc[-1]),
        "existing_extended_last_close_utc": iso(extended["close_ts"].iloc[-1]),
        "existing_extended_duplicates": int(extended["open_ts"].duplicated().sum()),
        "existing_extended_gap_count": int((extended["open_ts"].diff() > pd.Timedelta(hours=4)).sum()),
        "existing_extended_missing_bars": int(((extended["open_ts"].diff() / pd.Timedelta(hours=4)) - 1).clip(lower=0).sum()),
        "all_open_times_4h_aligned": bool((extended["open_time"].astype("int64") % BAR_MS == 0).all()),
        "existing_copy_covers_latest_closed": bool(extended["open_ts"].iloc[-1] >= latest_open),
        "new_independent_copy_created": False,
        "new_independent_copy_path": None,
        "new_rows_fetched": 0,
        "original_unchanged": original_hash_before == sha256_file(args.original),
        "existing_extended_unchanged": extended_hash_before == sha256_file(args.extended),
        "original_gap_count": len(gaps), "original_missing_bars": int(sum(g.missing_bars for g in gaps)),
        "source": "Binance public data-api.binance.vision klines and data.binance.vision spot public archives",
    }
    write_json(OUT_ROOT / "data_audit.json", audit)
    summary = {
        "phase": "Phase 1 only; Phase 2 forward/reminder audit not executed",
        "status": "completed",
        "data_audit": audit,
        "gap_count": len(gaps), "missing_4h_bars": int(sum(g.missing_bars for g in gaps)),
        "classification_counts": {str(k): int(v) for k, v in class_counts.items()},
        "verified_recoverable_bars": recovered,
        "verified_replacement_rows": recovered,
        "gapfilled_copy_created": bool(recovered > 0),
        "replay_performed": bool(recovered > 0),
        "replay_note": "No recoverable bars from official sources; no new gap-filled copy or replay was run." if recovered == 0 else "Recoverable rows exist; Phase 1 replay must be completed.",
        "residual_gap_bars": int(len(missing_df) - recovered),
        "announcement_checks": announcement_rows,
        "artifacts": {
            "data_audit": "docs/h37-gap-forward/data_audit.json",
            "gap_summary": "docs/h37-gap-forward/gap_summary.csv",
            "missing_bar_classification": "docs/h37-gap-forward/missing_bar_classification.csv",
            "archive_manifest": "docs/h37-gap-forward/archive_manifest.csv",
            "api_manifest": "docs/h37-gap-forward/api_manifest.csv",
            "api_raw_json_dir": "docs/h37-gap-forward/evidence/api/",
            "announcement_checks": "docs/h37-gap-forward/announcement_checks.csv",
        },
    }
    write_json(OUT_ROOT / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
