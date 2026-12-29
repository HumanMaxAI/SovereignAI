#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
LOCK_FILE="$ROOT/deploy/compose/images.lock.env"
VOLUMES="lf-v4-pg19 lf-v4-redis lf-v4-clickhouse lf-v4-minio"

if [ "$#" -ne 1 ]; then
    echo "Usage: PROJECT=<compose-project> $0 <new-backup-directory>" >&2
    exit 2
fi
: "${PROJECT:?Set PROJECT to the Compose project name}"
case "$PROJECT" in
    ''|*[!a-z0-9_-]*|[-_]*) echo "Invalid PROJECT name: $PROJECT" >&2; exit 2 ;;
esac
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }

TARGET_ABS=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1")
if [ -e "$TARGET_ABS" ]; then
    echo "Backup directory already exists; refusing to overwrite: $TARGET_ABS" >&2
    exit 1
fi
PARENT=$(dirname -- "$TARGET_ABS")
EXISTING=$PARENT
while [ ! -e "$EXISTING" ]; do
    EXISTING=$(dirname -- "$EXISTING")
done
if TOP=$(git -C "$EXISTING" rev-parse --show-toplevel 2>/dev/null) && [ -n "$TOP" ]; then
    if python3 - "$TARGET_ABS" "$TOP" <<'PY'
import os
import sys

cur = os.path.realpath(sys.argv[1])
top = os.path.realpath(sys.argv[2])
while not os.path.exists(cur):
    parent = os.path.dirname(cur)
    if parent == cur:
        break
    cur = parent
while True:
    try:
        if os.path.samefile(cur, top):
            sys.exit(0)
    except OSError:
        pass
    parent = os.path.dirname(cur)
    if parent == cur:
        break
    cur = parent
sys.exit(1)
PY
    then
        echo "Refusing to write Langfuse backups inside a git repository: $TOP" >&2
        exit 1
    fi
fi

if ! docker info >/dev/null 2>&1; then
    echo "Docker engine is unavailable; no backup directory was created." >&2
    exit 1
fi

for v in $VOLUMES; do
    if ! docker volume inspect "${PROJECT}_${v}" >/dev/null 2>&1; then
        echo "Missing Docker volume ${PROJECT}_${v}; check PROJECT before backing up." >&2
        exit 1
    fi
done
# Check by volume rather than Compose labels so unlabelled containers writing
# to the same volume are also detected.
for v in $VOLUMES; do
    vol="${PROJECT}_${v}"
    if ids=$(docker ps -q --filter "volume=${vol}"); then
        if [ -n "$ids" ]; then
            echo "Container(s) still running with volume ${vol}: ${ids}; stop all Langfuse services before backup." >&2
            exit 1
        fi
    else
        echo "Failed to list containers using volume ${vol}." >&2
        exit 1
    fi
done

. "$LOCK_FILE"
: "${POSTGRES_IMAGE:?POSTGRES_IMAGE is missing from deploy/compose/images.lock.env}"

umask 077
mkdir -p "$PARENT"
if ! mkdir -m 700 "$TARGET_ABS" 2>/dev/null; then
    echo "Could not create new backup directory: $TARGET_ABS" >&2
    exit 1
fi
chmod 700 "$TARGET_ABS"
CLEANUP=1
cleanup() {
    if [ "${CLEANUP:-0}" = 1 ]; then
        trap - EXIT INT TERM HUP
        CLEANUP=0
        rm -rf -- "$TARGET_ABS"
    fi
}
trap 'cleanup' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
( set -C; : > "$TARGET_ABS/SHA256SUMS" )

summaries=
for v in $VOLUMES; do
    archive="${PROJECT}_${v}.tgz"
    dest="$TARGET_ABS/$archive"
    (
        set -C
        docker run --rm --network none --user 0:0 \
            -v "${PROJECT}_${v}:/src:ro" \
            --entrypoint tar "$POSTGRES_IMAGE" -czf - -C /src . > "$dest"
    )
    if [ ! -s "$dest" ]; then
        echo "Backup archive is empty: $dest" >&2
        exit 1
    fi
    if ! tar tzf "$dest" >/dev/null; then
        echo "Backup archive failed tar tzf verification: $dest" >&2
        exit 1
    fi
    digest=$(python3 -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(1048576), b""):
        h.update(chunk)
print(h.hexdigest())' "$dest")
    printf '%s  %s\n' "$digest" "$archive" >> "$TARGET_ABS/SHA256SUMS"
    summaries="${summaries}${PROJECT}_${v}: ${dest} sha256=${digest}
"
done
CLEANUP=0
echo "Langfuse volumes backed up to $TARGET_ABS"
printf '%s' "$summaries"
echo "Checksums: $TARGET_ABS/SHA256SUMS"
echo "Backup directory is mode 700 and must be kept private with the environment file backup."
