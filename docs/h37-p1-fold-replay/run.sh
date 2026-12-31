#!/bin/bash
set -euo pipefail
umask 077

if [[ $# != 3 ]]; then
    echo "Usage: bash run.sh REPOSITORY ABSOLUTE_PYTHON NEW_OUTPUT_DIRECTORY" >&2
    exit 2
fi
repo=$(cd "$1" && pwd -P)
python=$(/usr/bin/perl -MCwd=realpath -e 'print realpath(shift) // exit(2)' "$2")
[[ -x "$python" ]]
runtime=$(cd "$(dirname "$python")/.." && pwd -P)
script_dir=$(cd "$(dirname "$0")" && pwd -P)
base=$(/usr/bin/mktemp -d /private/tmp/h37-p1-run.XXXXXXXX)
trap 'rm -rf "$base"' EXIT
stage="$base/isolated"
mkdir -p "$stage/home" "$stage/tmp"
printf 'synthetic outside read canary\n' > "$base/outside"
cp "$script_dir/replay.py" "$stage/"
/usr/bin/env -i PATH=/usr/bin:/bin "$python" -I -B "$stage/replay.py" stage "$repo" "$stage"
cat > "$base/policy" <<PROFILE
(version 1)
(allow default)
(deny network*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes") (subpath "/private/var/root") (subpath "$base"))
(allow file-read-data (subpath "$runtime/lib") (subpath "$runtime/bin") (subpath "$stage"))
(deny file-write*)
(allow file-write* (subpath "$stage"))
(deny process-exec)
(allow process-exec (literal "$python") (literal "$runtime/Resources/Python.app/Contents/MacOS/Python"))
PROFILE
(
    cd "$stage"
    /usr/bin/env -i HOME="$stage/home" TMPDIR="$stage/tmp" TZ=UTC PATH=/usr/bin:/bin LC_ALL=C \
        OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
        /usr/bin/sandbox-exec -f "$base/policy" "$python" -I -B "$stage/replay.py" replay "$stage" "$stage/out"
)
mkdir "$3"
cp "$stage/out/"* "$3/"
