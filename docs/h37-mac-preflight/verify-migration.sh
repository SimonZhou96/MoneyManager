#!/bin/bash
set -euo pipefail
umask 077

if [[ $# != 1 ]]; then
    echo "Usage: bash docs/h37-mac-preflight/verify-migration.sh ABSOLUTE_PYTHON" >&2
    exit 2
fi
repo=$(cd "$(dirname "$0")/../.." && pwd -P)
python=$(/usr/bin/perl -MCwd=realpath -e 'print realpath(shift) // exit(2)' "$1")
[[ -x "$python" && -x /usr/bin/sandbox-exec ]]
runtime=$(cd "$(dirname "$python")/.." && pwd -P)
base=$(/usr/bin/mktemp -d /private/tmp/h37-migration-test.XXXXXXXX)
trap 'rm -rf "$base"' EXIT
stage="$base/code"
old="$base/home/Library/Application Support/MoneyManager/h37"
mkdir -p "$stage/worker" "$stage/scripts" "$old"
printf 'SYNTHETIC_OUTSIDE_STATE\n' > "$old/live.json"
/usr/bin/shasum -a 256 "$old/live.json" > "$base/before.sha256"
for file in __init__ h37_alert_p0 h37_alert_delivery h37_alert_recovery h37_p0_local h37_p0_migration_drill; do
    cp "$repo/stock_screener/worker/$file.py" "$stage/worker/"
done
for file in bear bottom bottom2 bottom_yearly regime; do
    cp "$repo/stock_screener/scripts/run_h37_$file.py" "$stage/scripts/"
done
cat > "$base/migration.sb" <<PROFILE
(version 1)
(allow default)
(deny network*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes") (subpath "/private/var/root") (subpath "/private/tmp"))
(allow file-read-data (subpath "$runtime/lib") (subpath "$runtime/bin") (subpath "$stage"))
(allow file-read-data (regex #"^/private/tmp/h37-p0-migration-[a-z0-9_]+(/.*)?$"))
(deny file-write*)
(allow file-write* (regex #"^/private/tmp/h37-p0-migration-[a-z0-9_]+(/.*)?$"))
(deny process-exec)
(allow process-exec (literal "$python"))
PROFILE
framework_python="$runtime/Resources/Python.app/Contents/MacOS/Python"
if [[ -x "$framework_python" ]]; then
    printf '(allow process-exec (literal "%s"))\n' "$framework_python" >> "$base/migration.sb"
fi

run_python() {
    /usr/bin/env -i HOME="$base/home" TMPDIR="$old" TZ=UTC PATH=/usr/bin:/bin LC_ALL=C \
        OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
        /usr/bin/sandbox-exec -f "$base/migration.sb" "$python" -IB "$@"
}

cd "$stage"
run_python - "$old" <<'PY'
from pathlib import Path
import socket
import subprocess
import sys

old = Path(sys.argv[1])
for operation in (
    lambda: (old / "live.json").read_bytes(),
    lambda: (old / "canary").write_text("must be denied"),
    lambda: (Path.cwd() / "canary").write_text("must be denied"),
    lambda: socket.socket().connect(("127.0.0.1", 9)),
    lambda: subprocess.run(["/usr/bin/true"], check=True),
):
    try:
        operation()
    except PermissionError:
        continue
    raise SystemExit("sandbox permitted an operation")
PY

entry="$stage/worker/h37_p0_migration_drill.py"
expect_rejection() {
    local actual=0
    run_python "$entry" "$@" > /dev/null 2> /dev/null || actual=$?
    [[ "$actual" == 2 ]]
}
expect_rejection
expect_rejection migration-drill --state "$old/live.json"
expect_rejection rollback
run_python "$entry" migration-drill > "$base/first.json"
run_python "$entry" migration-drill > "$base/second.json"
cmp "$base/first.json" "$base/second.json"
/usr/bin/shasum -a 256 -c "$base/before.sha256" > /dev/null
[[ ! -e "$old/canary" && ! -e "$stage/canary" ]]
"$python" -IB - "$base/first.json" <<'PY'
import json
from pathlib import Path
import sys

report = json.loads(Path(sys.argv[1]).read_text())
assert report["status"] == "migration_drill_passed"
assert report["temporary_root_cleaned"] and report["legacy_inputs_unchanged"]
assert not report["production_ready"] and report["real_forward_added"] == 0
assert report["delivery_held"] and report["outbox_rows"] == report["claimable_rows"] == 0
assert report["legacy_pending_count"] == report["legacy_receipt_count"] == 2
assert report["legacy_unknown_count"] == 1
assert report["legacy_event_dispositions"] == [
    "legacy_sent_marker_held", "manual_reconciliation_held",
    "synthetic_receipt_held", "synthetic_receipt_held", "manual_reconciliation_held",
]
assert report["position"] == {"time": 1798660800000, "price": 105.0, "kind": "均线买盘"}
assert report["closed_cursor_ms"] == 1798675200000
report["sandbox_checks"] = "passed"
report["two_independent_runs"] = "byte_identical"
print(json.dumps(report, indent=2, sort_keys=True))
PY
