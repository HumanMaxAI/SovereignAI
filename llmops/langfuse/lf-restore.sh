#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
LOCK_FILE="$ROOT/deploy/compose/images.lock.env"
VOLUMES="lf-v4-pg19 lf-v4-redis lf-v4-clickhouse lf-v4-minio"
OLD_ENV_KEYS="DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET"

if [ "$#" -ne 4 ]; then
    echo "Usage: PROJECT=<original-project> $0 <new-project> <volume-backup-dir> <old-env-backup> <restore-dir>" >&2
    exit 2
fi
: "${PROJECT:?Set PROJECT to the original Compose project name}"
NEW_PROJECT=$1
BACKUP_DIR=$2
OLD_ENV_BACKUP=$3
RESTORE_DIR=$4
for name in "$PROJECT" "$NEW_PROJECT"; do
    case "$name" in
        ''|*[!a-z0-9_-]*|[-_]*) echo "Invalid Compose project name: $name" >&2; exit 2 ;;
    esac
done
if [ "$PROJECT" = "$NEW_PROJECT" ]; then
    echo "NEW_PROJECT must differ from the original PROJECT so original volumes are never overwritten." >&2
    exit 1
fi
[ -d "$BACKUP_DIR" ] || { echo "Backup directory not found: $BACKUP_DIR" >&2; exit 1; }
[ -f "$OLD_ENV_BACKUP" ] || { echo "Old environment backup not found: $OLD_ENV_BACKUP" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }

BACKUP_ABS=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$BACKUP_DIR")
RESTORE_ABS=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$RESTORE_DIR")
if [ -e "$RESTORE_ABS" ]; then
    echo "Restore directory already exists; refusing to overwrite: $RESTORE_ABS" >&2
    exit 1
fi
PARENT=$(dirname -- "$RESTORE_ABS")
EXISTING=$PARENT
while [ ! -e "$EXISTING" ]; do
    EXISTING=$(dirname -- "$EXISTING")
done
if TOP=$(git -C "$EXISTING" rev-parse --show-toplevel 2>/dev/null) && [ -n "$TOP" ]; then
    if python3 - "$RESTORE_ABS" "$TOP" <<'PY'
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
        echo "Refusing to write restored environment files inside a git repository: $TOP" >&2
        exit 1
    fi
fi

for v in $VOLUMES; do
    [ -f "$BACKUP_ABS/${PROJECT}_${v}.tgz" ] || {
        echo "Missing backup archive: ${PROJECT}_${v}.tgz" >&2
        exit 1
    }
done
[ -f "$BACKUP_ABS/SHA256SUMS" ] || { echo "Missing SHA256SUMS in backup directory" >&2; exit 1; }

python3 - "$BACKUP_ABS" "$PROJECT" <<'PY'
import hashlib
import pathlib
import sys

backup = pathlib.Path(sys.argv[1])
project = sys.argv[2]
volumes = ["lf-v4-pg19", "lf-v4-redis", "lf-v4-clickhouse", "lf-v4-minio"]
expected = {f"{project}_{v}.tgz" for v in volumes}
sums = {}
for line in (backup / "SHA256SUMS").read_text().splitlines():
    if not line.strip():
        continue
    parts = line.split("  ", 1)
    if len(parts) != 2 or len(parts[0]) != 64:
        raise SystemExit("Malformed SHA256SUMS line")
    sums[parts[1]] = parts[0]
if set(sums) != expected:
    raise SystemExit(f"SHA256SUMS entries do not match expected archives: {sorted(sums)}")
for name in sorted(expected):
    digest = hashlib.sha256()
    with (backup / name).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            digest.update(chunk)
    if digest.hexdigest() != sums[name]:
        raise SystemExit(f"SHA256 mismatch for {name}")
PY
for v in $VOLUMES; do
    if ! tar tzf "$BACKUP_ABS/${PROJECT}_${v}.tgz" >/dev/null; then
        echo "Backup archive failed tar tzf verification: ${PROJECT}_${v}.tgz" >&2
        exit 1
    fi
done
for name in $OLD_ENV_KEYS; do
    if ! grep -Eq "^LF_${name}=[^[:space:]#]+" "$OLD_ENV_BACKUP"; then
        echo "Old environment backup is missing LF_${name}; refusing to restore." >&2
        exit 1
    fi
done
if grep -q '^LF_DB_APP=' "$OLD_ENV_BACKUP"; then
    echo "Note: old environment backup contains application credential keys; old version ignores them. Confirm LF_DB/LF_S3 match the volume backup." >&2
fi
BASE_ENV=${LLMOPS_ENV_FILE:-"$ROOT/deploy/compose/.env"}
[ -f "$BASE_ENV" ] || { echo "Base environment file not found: $BASE_ENV" >&2; exit 1; }
if ! docker info >/dev/null 2>&1; then
    echo "Docker engine is unavailable; no restore directory or volume was created." >&2
    exit 1
fi
if [ -n "$(docker ps -aq --filter "label=com.docker.compose.project=${NEW_PROJECT}")" ]; then
    echo "Containers already exist for NEW_PROJECT=${NEW_PROJECT}; choose a fresh project name." >&2
    exit 1
fi
for v in $VOLUMES; do
    if docker volume inspect "${NEW_PROJECT}_${v}" >/dev/null 2>&1; then
        echo "Target volume ${NEW_PROJECT}_${v} already exists; refusing to restore over it." >&2
        exit 1
    fi
done

. "$LOCK_FILE"
: "${POSTGRES_IMAGE:?POSTGRES_IMAGE is missing from deploy/compose/images.lock.env}"

umask 077
mkdir -p "$PARENT"
if ! mkdir -m 700 "$RESTORE_ABS" 2>/dev/null; then
    echo "Could not create new restore directory: $RESTORE_ABS" >&2
    exit 1
fi
chmod 700 "$RESTORE_ABS"
CREATED_VOLUMES=
CLEANUP=1
cleanup() {
    if [ "${CLEANUP:-0}" = 1 ]; then
        trap - EXIT INT TERM HUP
        CLEANUP=0
        for vol in $CREATED_VOLUMES; do
            docker volume rm "$vol" >/dev/null 2>&1 || true
        done
        rm -rf -- "$RESTORE_ABS"
    fi
}
trap 'cleanup' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
( set -C; cat "$OLD_ENV_BACKUP" > "$RESTORE_ABS/.env.langfuse" )
chmod 600 "$RESTORE_ABS/.env.langfuse"
( set -C; cat "$BASE_ENV" > "$RESTORE_ABS/.env" )
chmod 600 "$RESTORE_ABS/.env"

RUN_ID="$$-$(date -u +%Y%m%d%H%M%S)-$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
for v in $VOLUMES; do
    vol="${NEW_PROJECT}_${v}"
    if ! docker volume create \
        --label "com.docker.compose.project=${NEW_PROJECT}" \
        --label "com.docker.compose.volume=${v}" \
        --label "com.sovereignai.restore.run=${RUN_ID}" "$vol" >/dev/null; then
        echo "Could not create fresh volume ${vol}; refusing to reuse existing volumes." >&2
        exit 1
    fi
    actual=$(docker volume inspect --format '{{index .Labels "com.sovereignai.restore.run"}}' "$vol" 2>/dev/null || true)
    if [ "$actual" != "$RUN_ID" ]; then
        echo "Volume ${vol} is not owned by this restore run (concurrent restore conflict); refusing to use or delete it." >&2
        exit 1
    fi
    CREATED_VOLUMES="$CREATED_VOLUMES $vol"
done
for v in $VOLUMES; do
    vol="${NEW_PROJECT}_${v}"
    docker run --rm --network none --user 0:0 \
        -v "${vol}:/dst" \
        -v "${BACKUP_ABS}:/backup:ro" \
        --entrypoint tar "$POSTGRES_IMAGE" \
        -xzf "/backup/${PROJECT}_${v}.tgz" -C /dst
done
CLEANUP=0
echo "Restored four fresh volumes for ${NEW_PROJECT} from ${BACKUP_ABS}"
echo "Old environment file (600): $RESTORE_ABS/.env.langfuse"
echo "Base environment file copy (600): $RESTORE_ABS/.env"
echo "Original volumes for ${PROJECT} were not modified; keep them stopped and preserved."
echo "Start the old version with LLMOPS_PROJECT_NAME=${NEW_PROJECT} LLMOPS_ENV_FILE=${RESTORE_ABS}/.env"
