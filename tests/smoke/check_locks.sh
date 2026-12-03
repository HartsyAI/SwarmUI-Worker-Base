#!/usr/bin/env bash
# Compares the Python environments in a built image with the lock files they were built to.
# Usage: tests/smoke/check_locks.sh <image> <name>=<python in the image>:<lock file> ...
#   tests/smoke/check_locks.sh img worker=/opt/worker/venv/bin/python:docker/locks/worker.txt
#
# What each environment really holds is written to locks-out/<name>.txt, which CI uploads. When this
# fails because a lock file is out of date, that file is the lock file's new contents (below its
# comment lines).
set -euo pipefail

IMAGE="$1"
shift
mkdir -p locks-out
failed=0
for spec in "$@"; do
    name="${spec%%=*}"
    rest="${spec#*=}"
    python="${rest%%:*}"
    lock="${rest#*:}"
    docker run --rm --entrypoint "$python" "$IMAGE" -m pip freeze --all | LC_ALL=C sort -f > "locks-out/$name.txt"
    if [ ! -s "locks-out/$name.txt" ]; then
        echo "::error::Could not read the '$name' environment from $IMAGE"
        failed=1
        continue
    fi
    if grep -v '^#' "$lock" | grep -v '^[[:space:]]*$' | LC_ALL=C sort -f | diff -u - "locks-out/$name.txt" > "locks-out/$name.diff"; then
        echo "$name: matches $lock ($(wc -l < "locks-out/$name.txt") packages)"
    else
        echo "::error file=$lock::The '$name' environment in the image differs from $lock. Lines with '-' are in the lock file only, '+' in the image only."
        cat "locks-out/$name.diff"
        failed=1
    fi
done
exit "$failed"
