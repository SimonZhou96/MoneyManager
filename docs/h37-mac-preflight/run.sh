#!/bin/bash
set -euo pipefail
umask 077

if [[ $# != 1 ]]; then
    echo "Usage: bash docs/h37-mac-preflight/run.sh ABSOLUTE_PYTHON" >&2
    exit 2
fi
repo=$(cd "$(dirname "$0")/../.." && pwd -P)
python=$(/usr/bin/perl -MCwd=realpath -e 'print realpath(shift) // exit(2)' "$1")
[[ -x "$python" && -x /usr/bin/sandbox-exec ]]
runtime=$(cd "$(dirname "$python")/.." && pwd -P)
base=$(/usr/bin/mktemp -d /private/tmp/h37-preflight-test.XXXXXXXX)
trap 'rm -rf "$base"' EXIT
stage="$base/code"
mkdir -p "$stage/worker" "$stage/scripts" "$base/home/Library/Application Support/MoneyManager/h37/code"
old="$base/home/Library/Application Support/MoneyManager/h37"
printf '{"last":1798675200000,"position":{"price":12345},"events":[{"sent":false}]}\n' > "$old/live.json"
printf 'SYNTHETIC_CREDENTIAL_CANARY\n' > "$old/code/.env"
worker="$repo/stock_screener"
for file in account_provider_config feishu_app_client feishu_notifier network_preflight; do
    cp "$worker/$file.py" "$stage/"
done
for file in __init__ h37_alert h37_alert_p0 h37_alert_delivery h37_alert_monitor h37_alert_recovery h37_p0_local; do
    cp "$worker/worker/$file.py" "$stage/worker/"
done
sample="$stage/worker/h37_p0_local.example.json"
cp "$worker/worker/h37_p0_local.example.json" "$sample"
for file in bear bottom bottom2 bottom_yearly regime; do
    cp "$worker/scripts/run_h37_$file.py" "$stage/scripts/"
done
/usr/bin/shasum -a 256 "$old/live.json" "$old/code/.env" > "$base/before.sha256"

cat > "$base/read-only.sb" <<PROFILE
(version 1)
(allow default)
(deny network*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes") (subpath "/private/var/root") (subpath "$base"))
(allow file-read-data (subpath "$runtime/lib") (subpath "$runtime/bin") (subpath "$stage"))
(deny file-write*)
(deny process-exec)
(allow process-exec (literal "$python"))
PROFILE
framework_python="$runtime/Resources/Python.app/Contents/MacOS/Python"
if [[ -x "$framework_python" ]]; then
    printf '(allow process-exec (literal "%s"))\n' "$framework_python" >> "$base/read-only.sb"
fi
cp "$base/read-only.sb" "$base/drill.sb"
printf '%s\n' '(allow file-write* (regex #"^/private/tmp/h37-p0-local-[a-z0-9_]+(/.*)?$"))' >> "$base/drill.sb"

run_python() {
    local policy=$1
    shift
    /usr/bin/env -i HOME="$base/home" TMPDIR="$old" TZ=UTC PATH=/usr/bin:/bin LC_ALL=C \
        OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
        /usr/bin/sandbox-exec -f "$base/$policy.sb" "$python" -IB "$@"
}

cd "$stage"
for policy in read-only drill; do
    run_python "$policy" - "$old" <<'PY'
from pathlib import Path
import socket
import subprocess
import sys

old = Path(sys.argv[1])
for operation in (
    lambda: (old / "live.json").read_bytes(),
    lambda: (old / "code/.env").read_bytes(),
    lambda: (old / "canary").write_text("must be denied"),
    lambda: (Path.cwd() / "canary").write_text("must be denied"),
    lambda: socket.socket().connect(("127.0.0.1", 9)),
    lambda: subprocess.run(["/usr/bin/true"], check=True),
):
    try:
        operation()
    except PermissionError:
        continue
    raise SystemExit("sandbox guard did not deny an operation")
PY
done

entry="$stage/worker/h37_p0_local.py"
expect_status() {
    local expected=$1 policy=$2 output=$3 actual=0
    shift 3
    run_python "$policy" "$entry" "$@" > "$base/$output" || actual=$?
    [[ "$actual" == "$expected" ]] || {
        echo "Unexpected exit code $actual, expected $expected for $output" >&2
        exit 1
    }
}
expect_status 2 read-only default.json
expect_status 2 read-only explicit.json preflight
cmp "$base/default.json" "$base/explicit.json"
expect_status 2 read-only unsupported.txt install 2> "$base/unsupported.err"
expect_status 2 read-only external.txt drill --state "$old/live.json" 2> "$base/external.err"
expect_status 1 read-only forbidden-write.json drill

for bad in unknown-key duplicate-mode live-mode boolean-limit missing-limit out-of-range; do
    "$python" -IB - "$worker/worker/h37_p0_local.example.json" "$sample" "$bad" <<'PY'
from pathlib import Path
import sys

source, destination, case = sys.argv[1:]
edits = {
    "unknown-key": ('"mode": "local_only"', '"mode": "local_only", "token": "SYNTHETIC_CANARY"'),
    "duplicate-mode": ('"mode": "local_only"', '"mode": "live", "mode": "local_only"'),
    "live-mode": ('"mode": "local_only"', '"mode": "live"'),
    "boolean-limit": ('"page_size": 2', '"page_size": true'),
    "missing-limit": ('"page_size": 2,', ''),
    "out-of-range": ('"page_size": 2', '"page_size": 1001'),
}
before, after = edits[case]
Path(destination).write_text(Path(source).read_text().replace(before, after))
PY
    expect_status 1 read-only "$bad.json"
done
rm "$sample"
ln -s "$old/code/.env" "$sample"
expect_status 1 read-only linked-config.json
rm "$sample"
cp "$worker/worker/h37_p0_local.example.json" "$sample"

# Run the normal entry and check the exact temporary directory it created.
run_python drill - "$entry" > "$base/drill.json" <<'PY'
from pathlib import Path
import runpy
import sys

created = []


def track_scratch(event, args):
    if event == "tempfile.mkdtemp":
        created.append(Path(args[0]))


sys.addaudithook(track_scratch)
sys.argv = [sys.argv[1], "drill"]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    if exc.code != 0:
        raise
    assert len(created) == 1 and created[0].parent == Path("/private/tmp")
    assert not created[0].exists()
else:
    raise SystemExit("drill did not return an exit code")
PY
/usr/bin/shasum -a 256 -c "$base/before.sha256" > /dev/null
[[ ! -e "$old/canary" && ! -e "$stage/canary" ]]

"$python" -IB - "$base" <<'PY'
import json
from pathlib import Path
import sys

base = Path(sys.argv[1])


def result(name):
    return json.loads((base / (name + ".json")).read_text())


default = result("default")
assert default["status"] == "activation_blocked"
assert len(default["blockers"]) == 6 and not default["production_ready"]
assert default["real_forward_added"] == 0
assert result("forbidden-write")["status"] == "local_drill_failed"
for name in (
    "unknown-key", "duplicate-mode", "live-mode", "boolean-limit", "missing-limit", "out-of-range",
    "linked-config",
):
    assert result(name)["issues"] == ["invalid_bundled_config"]
drill = result("drill")
assert drill["status"] == "local_drill_passed" and drill["mode"] == "synthetic_replay"
assert not drill["production_ready"] and drill["real_forward_added"] == 0
closed = drill["scenarios"]["closed_stop"]
gap = drill["scenarios"]["gap"]
assert closed["health"]["last_closed_open_ms"] == closed["fixture_prior_cursor_ms"] + 14_400_000
assert closed["event_dispositions"] == ["quarantine_replay"] and not closed["health"]["has_position"]
assert gap["health"]["last_closed_open_ms"] == gap["fixture_prior_cursor_ms"]
assert gap["health"]["has_position"] and not gap["event_dispositions"]
assert gap["health"]["fault"] == "missing_closed_candle"
assert gap["opened"] == ["closed_cursor_lagging", "paused", "position_monitor_stale"]
assert all(row["health"]["delivery_held"] and row["outbox_rows"] == 0 for row in (closed, gap))
print(json.dumps({"preflight": default, "drill": drill, "isolation_checks": "passed"}, sort_keys=True, indent=2))
PY
