#!/bin/sh
# Week 1 isolated L3 helper: preflight, up, flow, status, down.
#
# Starts, checks and stops one isolated instance through `stack.sh l3-serve`,
# `l3-status` and `l3-stop`, as Compose project WEEK1_PROJECT. Those commands
# refuse a project whose containers or networks are not all labeled as L3 on
# this volume. This script never calls docker login/logout, never prunes, and
# never removes the data volume. The admin credential is read from L3_ADMIN and
# is never written to logs or printed.
set -eu
umask 077

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
. "$ROOT/llmops/scripts/images.sh"

usage() {
    cat >&2 <<'USAGE'
Usage: week1-isolated.sh {preflight|up|flow|status|down} [flow options]

Required environment:
  WEEK1_PROJECT  isolated name prefixed with sovereignai-week1-
  WEEK1_PORT     free host loopback port for the L3 API/MCP
  L3_ADMIN       admin secret (>= 32 visible ASCII chars, 0x21-0x7E) for up and flow
Optional environment:
  WEEK1_CONTROL_PORT  revoke/disable entry, defaults to WEEK1_PORT + 1
  WEEK1_VOLUME    defaults to ${WEEK1_PROJECT}-l3
  WEEK1_STATE_DIR defaults to /tmp/sovereignai-week1-${WEEK1_PROJECT}
  WEEK1_EVIDENCE  defaults to ${WEEK1_STATE_DIR}/flow-evidence.json
USAGE
    exit 2
}

MODE=${1:-}
[ -n "$MODE" ] || usage
shift

: "${WEEK1_PROJECT:?Set WEEK1_PROJECT to an isolated name starting with sovereignai-week1-}"
case "$WEEK1_PROJECT" in
    sovereignai-week1-[a-z0-9]*) ;;
    *) echo "WEEK1_PROJECT must match sovereignai-week1-<suffix>." >&2; exit 2 ;;
esac
case "$WEEK1_PROJECT" in
    *[!a-z0-9_-]*) echo "WEEK1_PROJECT contains invalid characters." >&2; exit 2 ;;
esac
: "${WEEK1_PORT:?Set WEEK1_PORT to a free loopback port}"
ports=$(python3 "$ROOT/control-plane/tasks/launch.py" ports "$WEEK1_PORT" "${WEEK1_CONTROL_PORT:-}") || exit 2
WEEK1_CONTROL_PORT=${ports#* }
if [ "$WEEK1_PORT" -lt 1024 ] || [ "$WEEK1_CONTROL_PORT" -lt 1024 ]; then
    echo "WEEK1_PORT must be a number between 1024 and 65535." >&2
    exit 2
fi
for name in L3_NAME L3_NETWORK WEEK1_NETWORK WEEK1_READY_TIMEOUT; do
    if eval "[ -n \"\${$name+x}\" ]"; then
        echo "$name is not supported any more; unset it. Container names come from WEEK1_PROJECT." >&2
        exit 2
    fi
done

WEEK1_VOLUME=${WEEK1_VOLUME:-"$WEEK1_PROJECT-l3"}
WEEK1_STATE_DIR=${WEEK1_STATE_DIR:-"/tmp/sovereignai-week1-${WEEK1_PROJECT}"}
WEEK1_EVIDENCE=${WEEK1_EVIDENCE:-"$WEEK1_STATE_DIR/flow-evidence.json"}
WEEK1_LOG="$WEEK1_STATE_DIR/l3-serve.log"
WEEK1_AUDIT="$WEEK1_STATE_DIR/audit.json"

case "$WEEK1_VOLUME" in
    "$WEEK1_PROJECT"-*) ;;
    *) echo "WEEK1_VOLUME must start with ${WEEK1_PROJECT}-." >&2; exit 2 ;;
esac
FAILED=0
pass() { printf 'PASS %s\n' "$*"; }
note() { printf 'INFO %s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*"; FAILED=1; }

admin_is_valid() {
    L3_ADMIN="${L3_ADMIN:-}" python3 "$ROOT/control-plane/tasks/launch.py" admin >/dev/null 2>&1
}

require_admin() {
    if ! L3_ADMIN="${L3_ADMIN:-}" python3 "$ROOT/control-plane/tasks/launch.py" admin; then
        exit 2
    fi
}

secure_state_dir() {
    action=$1
    python3 - "$WEEK1_STATE_DIR" "$action" <<'PY'
import os
import stat
import sys

path, action = sys.argv[1], sys.argv[2]
uid = os.geteuid()
managed_files = ("l3-serve.log", "audit.json", "flow-evidence.json")


def reject(message):
    sys.stderr.write("WEEK1_STATE_DIR rejected: " + message + "\n")
    raise SystemExit(1)


if os.path.lexists(path):
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        reject(path + " is a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        reject(path + " exists and is not a directory")
    if st.st_uid != uid:
        reject(path + " is not owned by the current user")
    if st.st_mode & 0o022:
        reject(path + " is writable by group or others")
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)
    for name in managed_files:
        p = os.path.join(path, name)
        if os.path.lexists(p):
            est = os.lstat(p)
            if stat.S_ISLNK(est.st_mode):
                reject("state file " + name + " is a symbolic link")
            if not stat.S_ISREG(est.st_mode):
                reject("state entry " + name + " is not a regular file")
            if est.st_uid != uid:
                reject("state file " + name + " is not owned by the current user")
else:
    if action != "create":
        raise SystemExit(0)
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError as error:
        reject("cannot create state directory: " + str(error))
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        reject("state directory is not a real directory")
    if st.st_uid != uid:
        reject("state directory is not owned by the current user")
    os.chmod(path, 0o700)
PY
}

# Validate any existing state directory before reading/writing anything (all
# commands); up/flow create a missing directory later with mode 700.
secure_state_dir readonly

process_is_week1() {
    pid=$1
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    args=$(ps -ww -p "$pid" -o args= 2>/dev/null || true)
    case "$args" in
        *"week1-isolated.sh"*) return 0 ;;
        *) return 1 ;;
    esac
}

LOCK_HELD=0
release_lock() {
    if [ "$LOCK_HELD" = 1 ]; then
        lock_dir=${WEEK1_STATE_DIR}/.lock
        if [ ! -L "$lock_dir" ]; then
            rm -rf -- "$lock_dir" 2>/dev/null || true
        fi
        LOCK_HELD=0
    fi
}

acquire_lock() {
    lock_dir=${WEEK1_STATE_DIR}/.lock
    max_ticks=${WEEK1_LOCK_WAIT_TICKS:-400}
    case "$max_ticks" in ''|*[!0-9]*|0) max_ticks=400 ;; esac
    tries=0
    while ! mkdir "$lock_dir" 2>/dev/null; do
        if [ -L "$lock_dir" ]; then
            echo "Refusing symlinked lock path $lock_dir" >&2
            return 1
        fi
        holder=
        if [ -f "$lock_dir/pid" ] && [ ! -L "$lock_dir/pid" ]; then
            holder=$(sed -n '1p' "$lock_dir/pid" 2>/dev/null || true)
        fi
        case "$holder" in ''|*[!0-9]*) holder= ;; esac
        if [ -z "$holder" ] || ! kill -0 "$holder" 2>/dev/null || ! process_is_week1 "$holder"; then
            rm -rf -- "$lock_dir" 2>/dev/null || true
            continue
        fi
        tries=$((tries + 1))
        if [ "$tries" -ge "$max_ticks" ]; then
            echo "Timed out waiting for another week1-isolated.sh operation (pid $holder) on project $WEEK1_PROJECT" >&2
            return 1
        fi
        sleep 0.1
    done
    printf '%s\n' "$$" > "$lock_dir/pid"
    LOCK_HELD=1
    trap 'release_lock' EXIT
    trap 'release_lock; exit 130' INT
    trap 'release_lock; exit 143' TERM
    trap 'release_lock; exit 129' HUP
}

# Runs one L3 command on this project and volume only. Settings of a linked
# instance in the caller's shell must not leak in: week 1 is standalone.
l3() {
    (
        unset L3_REGISTRY_DSN L3_REGISTRY_PROJECT L3_MCP_KEY L3_LF_PUBLIC_KEY L3_LF_SECRET_KEY
        export L3_PROJECT="$WEEK1_PROJECT" L3_VOLUME="$WEEK1_VOLUME" \
            L3_PORT="$WEEK1_PORT" L3_CONTROL_PORT="$WEEK1_CONTROL_PORT"
        exec sh "$ROOT/llmops/stack.sh" "$1"
    )
}

validate_volume_owner() {
    vol_label=$(docker volume inspect -f '{{index .Labels "sovereignai.week1.project"}}' "$WEEK1_VOLUME" 2>/dev/null || true)
    if [ -n "$vol_label" ] && [ "$vol_label" != "$WEEK1_PROJECT" ]; then
        echo "ERROR: WEEK1_VOLUME $WEEK1_VOLUME belongs to project $vol_label, not $WEEK1_PROJECT; refusing to touch it." >&2
        return 1
    fi
}

# Host ports published by this project's running entry container; empty when none.
own_ports() {
    entry=$(docker ps -q --filter "label=com.docker.compose.project=$WEEK1_PROJECT" \
        --filter "label=sovereignai.l3.managed=true" --filter "label=sovereignai.l3.service=edge" \
        --filter "label=sovereignai.l3.volume=$WEEK1_VOLUME") || return 1
    [ -n "$entry" ] || return 0
    docker inspect -f '{{range $p, $b := .NetworkSettings.Ports}}{{range $b}}{{.HostPort}} {{end}}{{end}}' "$entry"
}

preflight() {
    FAILED=0
    # Resolve the same image set that stack.sh l3-serve will run.
    sai_load_images "${LLMOPS_ENV_FILE:-"$ROOT/deploy/compose/.env"}"
    note "host=$(uname -srm)"
    note "python=$(python3 --version 2>&1)"
    command -v docker >/dev/null 2>&1 || { fail "docker CLI not found"; return 1; }
    note "docker=$(docker --version 2>&1)"
    note "compose=$(docker compose version 2>&1)"
    if docker info >/dev/null 2>&1; then
        pass "Docker engine reachable"
    else
        fail "Docker engine unavailable; start the local container engine and retry"
        return 1
    fi
    for image in "$LITELLM_IMAGE" "$HAPROXY_IMAGE"; do
        if docker image inspect "$image" >/dev/null 2>&1; then
            pass "pinned image present locally: ${image%%@*}@sha256:... (digest matched)"
        else
            fail "pinned image missing: $image"
        fi
    done
    validate_volume_owner || { fail "volume label validation failed"; return 1; }
    if ! used=$(own_ports); then
        fail "docker query failed while looking for this project's containers"
        return 1
    fi
    if python3 "$ROOT/control-plane/tasks/launch.py" free "$used" "$WEEK1_PORT" "$WEEK1_CONTROL_PORT"; then
        pass "host ports $WEEK1_PORT and $WEEK1_CONTROL_PORT are free or used by this project"
    else
        fail "host port $WEEK1_PORT or $WEEK1_CONTROL_PORT is in use by something else"
    fi
    if docker volume inspect "$WEEK1_VOLUME" >/dev/null 2>&1; then
        note "volume $WEEK1_VOLUME already exists (isolated, will be reused)"
    else
        note "volume $WEEK1_VOLUME does not exist yet (created on first run)"
    fi
    if [ -n "$used" ]; then
        note "isolated instance $WEEK1_PROJECT is already running on ports $used"
    else
        note "isolated instance $WEEK1_PROJECT is not running"
    fi
    if [ -n "${L3_ADMIN:-}" ]; then
        if admin_is_valid; then pass "L3_ADMIN is set (${#L3_ADMIN} chars, value not displayed)"; else fail "L3_ADMIN must have at least 32 visible ASCII characters (0x21 to 0x7E); nothing was changed"; fi
    else
        note "L3_ADMIN not set (required for up/flow)"
    fi
    [ "$FAILED" -eq 0 ]
}

up() {
    require_admin
    secure_state_dir create
    acquire_lock
    if ! preflight; then
        echo "Preflight failed; not starting the isolated stack." >&2
        exit 1
    fi
    if ! docker volume inspect "$WEEK1_VOLUME" >/dev/null 2>&1; then
        docker volume create --label "sovereignai.week1.project=$WEEK1_PROJECT" "$WEEK1_VOLUME" >/dev/null
        note "created isolated volume $WEEK1_VOLUME"
    fi
    start=$(python3 -c 'import time; print(time.time())')
    if ! l3 l3-serve >"$WEEK1_LOG" 2>&1 </dev/null; then
        echo "l3-serve failed; log tail of $WEEK1_LOG:" >&2
        tail -n 20 "$WEEK1_LOG" >&2 || true
        exit 1
    fi
    elapsed=$(python3 -c "import time; print(round(time.time() - $start, 2))")
    echo "READY project=$WEEK1_PROJECT port=$WEEK1_PORT control_port=$WEEK1_CONTROL_PORT volume=$WEEK1_VOLUME ready_seconds=$elapsed"
    echo "log: $WEEK1_LOG"
}

flow() {
    require_admin
    secure_state_dir create
    L3_ADMIN="$L3_ADMIN" python3 "$ROOT/scripts/week1/l3_flow_check.py" \
        --base-url "http://127.0.0.1:$WEEK1_PORT" \
        --evidence "$WEEK1_EVIDENCE" \
        --audit-output "$WEEK1_AUDIT" \
        --project "$WEEK1_PROJECT" "$@"
}

status() {
    echo "project=$WEEK1_PROJECT port=$WEEK1_PORT control_port=$WEEK1_CONTROL_PORT volume=$WEEK1_VOLUME"
    validate_volume_owner || exit 1
    if docker volume inspect "$WEEK1_VOLUME" >/dev/null 2>&1; then
        echo "volume=present (retained for retest)"
    else
        echo "volume=absent"
    fi
    l3 l3-status
}

down() {
    if [ -d "$WEEK1_STATE_DIR" ]; then
        acquire_lock
    fi
    validate_volume_owner || exit 1
    if ! l3 l3-stop; then
        echo "Cannot down project $WEEK1_PROJECT; see the message above." >&2
        exit 1
    fi
    note "volume $WEEK1_VOLUME left intact for retest"
}

case "$MODE" in
    preflight) preflight ;;
    up) up ;;
    flow) flow "$@" ;;
    status) status ;;
    down) down ;;
    *) usage ;;
esac
