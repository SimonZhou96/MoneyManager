#!/bin/bash
set -euo pipefail
umask 077

if [[ $# != 4 ]]; then
    echo "Usage: bash run.sh REPOSITORY ABSOLUTE_PYTHON NEW_OUTPUT_FILE red|green" >&2
    exit 2
fi
repo=$(cd "$1" && pwd -P)
python=$(/usr/bin/perl -MCwd=realpath -e 'print realpath(shift) // exit(2)' "$2")
[[ -x "$python" ]]
runtime=$(cd "$(dirname "$python")/.." && pwd -P)
script_dir=$(cd "$(dirname "$0")" && pwd -P)
base=$(/usr/bin/mktemp -d /private/tmp/h37-p0.XXXXXXXX)
trap 'rm -rf "$base"' EXIT
stage="$base/isolated"
mkdir -p "$stage/home" "$stage/tmp" "$stage/code/worker" "$stage/code/scripts" "$stage/data"
printf 'synthetic outside read canary\n' > "$base/outside"
cp "$script_dir/run.py" "$stage/code/"
worker="$repo/stock_screener"
for file in feishu_app_client feishu_notifier network_preflight account_provider_config; do
    cp "$worker/$file.py" "$stage/code/"
done
for file in h37_alert h37_alert_p0 h37_alert_delivery h37_alert_monitor h37_alert_recovery; do
    cp "$worker/worker/$file.py" "$stage/code/worker/"
done
cp "$worker/tests/test_h37_alert_p0.py" "$worker/tests/test_h37_alert_reliability.py" \
    "$worker/tests/test_h37_reminder_review.py" "$stage/code/"
cp "$worker/tests/test_h37_r5_confirmation.py" "$stage/code/"
for file in bear bottom bottom2 bottom_yearly regime; do
    cp "$worker/scripts/run_h37_$file.py" "$stage/code/scripts/"
done
cp "$worker/data/research/archives/H37/reg_ext_20261231/raw/4h.csv" "$stage/data/btc.csv"
cat > "$base/policy" <<PROFILE
(version 1)
(allow default)
(deny network*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes") (subpath "/private/var/root") (subpath "$base"))
(allow file-read-data (subpath "$runtime/lib") (subpath "$runtime/bin") (subpath "$stage"))
(deny file-write*)
(allow file-write* (subpath "$stage"))
(deny process-exec)
(allow process-exec (literal "$python"))
PROFILE

(
    cd "$stage"
    /usr/bin/env -i HOME="$stage/home" TMPDIR="$stage/tmp" TZ=UTC PATH=/usr/bin:/bin LC_ALL=C \
        OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
        /usr/bin/sandbox-exec -f "$base/policy" "$python" -I -B "$stage/code/run.py" "$stage" "$base" "$4"
)
set -o noclobber
cat "$stage/result.json" > "$3"
