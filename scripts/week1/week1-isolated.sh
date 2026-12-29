#!/bin/sh
# Week 1 isolated L3 helper: preflight, up, flow, status, down.
#
# Only touches resources whose names start with WEEK1_PROJECT (sovereignai-week1-*).
# It never calls docker login/logout, never prunes shared resources, and never
# removes the data volume. The admin credential is read from L3_ADMIN and is
# never written to logs or printed.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
. "$ROOT/deploy/compose/images.lock.env"

usage() {
    cat >&2 <<'USAGE'
Usage: week1-isolated.sh {preflight|up|flow|status|down} [flow options]

Required environment:
  WEEK1_PROJECT  isolated name prefixed with sovereignai-week1-
  WEEK1_PORT     free host loopback port for the L3 API/MCP
  L3_ADMIN       admin secret (>= 32 chars) for up and flow
Optional environment:
  WEEK1_VOLUME   defaults to ${WEEK1_PROJECT}-l3
  WEEK1_NETWORK  defaults to ${WEEK1_PROJECT}-net
  L3_NAME        defaults to ${WEEK1_PROJECT}-l3
  WEEK1_STATE_DIR defaults to /tmp/sovereignai-week1-${WEEK1_PROJECT}
  WEEK1_EVIDENCE defaults to ${WEEK1_STATE_DIR}/flow-evidence.json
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
case "$WEEK1_PORT" in
    ''|*[!0-9]*) echo "WEEK1_PORT must be numeric." >&2; exit 2 ;;
esac
[ "$WEEK1_PORT" -ge 1024 ] && [ "$WEEK1_PORT" -le 65535 ] || {
    echo "WEEK1_PORT must be between 1024 and 65535." >&2; exit 2; }
WEEK1_VOLUME=${WEEK1_VOLUME:-"$WEEK1_PROJECT-l3"}
WEEK1_NETWORK=${WEEK1_NETWORK:-"$WEEK1_PROJECT-net"}
L3_NAME=${L3_NAME:-"$WEEK1_PROJECT-l3"}
WEEK1_STATE_DIR=${WEEK1_STATE_DIR:-"/tmp/sovereignai-week1-${WEEK1_PROJECT}"}
WEEK1_EVIDENCE=${WEEK1_EVIDENCE:-"$WEEK1_STATE_DIR/flow-evidence.json"}
WEEK1_LOG="$WEEK1_STATE_DIR/l3-serve.log"
WEEK1_AUDIT="$WEEK1_STATE_DIR/audit.json"

case "$WEEK1_VOLUME" in
    "$WEEK1_PROJECT"-*) ;;
    *) echo "WEEK1_VOLUME must start with ${WEEK1_PROJECT}-." >&2; exit 2 ;;
esac
case "$WEEK1_NETWORK" in
    "$WEEK1_PROJECT"-*) ;;
    *) echo "WEEK1_NETWORK must start with ${WEEK1_PROJECT}-." >&2; exit 2 ;;
esac
case "$L3_NAME" in
    "$WEEK1_PROJECT"-*) ;;
    *) echo "L3_NAME must start with ${WEEK1_PROJECT}-." >&2; exit 2 ;;
esac

FAILED=0
pass() { printf 'PASS %s\n' "$*"; }
note() { printf 'INFO %s\n' "$*"; }
warn() { printf 'WARN %s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*"; FAILED=1; }

require_admin() {
    if [ -z "${L3_ADMIN:-}" ] || [ "${#L3_ADMIN}" -lt 32 ]; then
        echo "Set L3_ADMIN to a random secret of at least 32 characters." >&2
        exit 2
    fi
}

check_running_container() {
    existing=$(docker ps -a --filter "name=^/${L3_NAME}$" --format '{{.ID}}')
    [ -n "$existing" ] || return 1
    volume=$(docker inspect "$existing" --format '{{range .Mounts}}{{if eq .Destination "/home/nonroot"}}{{.Name}}{{end}}{{end}}' 2>/dev/null || true)
    if [ "$volume" != "$WEEK1_VOLUME" ]; then
        echo "Container name $L3_NAME exists but does not mount $WEEK1_VOLUME; refusing to touch it." >&2
        exit 1
    fi
    case "$(docker inspect "$existing" --format '{{.State.Running}}')" in
        true) echo "$existing" ;;
        *) return 1 ;;
    esac
}

preflight() {
    FAILED=0
    ours_running=""
    ours_port_match=0
    if running=$(check_running_container); then
        ours_running=$running
        published=$(docker port "$L3_NAME" 8000/tcp 2>/dev/null || true)
        if printf '%s\n' "$published" | grep -qE "[:.]${WEEK1_PORT}$"; then
            ours_port_match=1
        fi
    fi
    note "host=$(uname -srm)"
    command -v python3 >/dev/null 2>&1 && note "python=$(python3 --version 2>&1)" || fail "python3 not found"
    command -v docker >/dev/null 2>&1 || { fail "docker CLI not found"; return 1; }
    note "docker=$(docker --version 2>&1)"
    note "compose=$(docker compose version 2>&1)"
    if docker info >/dev/null 2>&1; then
        pass "Docker engine reachable"
    else
        fail "Docker engine unavailable; start Docker Desktop/dockerd and retry"
        return 1
    fi
    if docker image inspect "$LITELLM_IMAGE" >/dev/null 2>&1; then
        pass "pinned LiteLLM image present locally: ${LITELLM_IMAGE%%@*}@sha256:... (digest matched)"
    else
        fail "pinned LiteLLM image missing: $LITELLM_IMAGE (requires DHI pull; check read-only login state below)"
    fi
    if python3 - "$HOME/.docker/config.json" <<'PY'
import json, os, sys
path = sys.argv[1]
if not os.path.exists(path):
    print("WARN ~/.docker/config.json missing; DHI login state unknown")
    sys.exit(0)
data = json.load(open(path))
if data.get("credsStore"):
    print("INFO credential store: " + str(data["credsStore"]))
servers = list((data.get("auths") or {}).keys())
if any("dhi.io" in server for server in servers):
    print("INFO dhi.io credential entry present (read-only config keys; secret not read)")
else:
    print("WARN no dhi.io auth entry in config; private DHI pull may require docker login")
PY
    then :; fi
    if command -v lsof >/dev/null 2>&1; then
        if lsof -nP -iTCP:"$WEEK1_PORT" -sTCP:LISTEN >/dev/null 2>&1; then
            if [ "$ours_port_match" = 1 ]; then
                pass "host port $WEEK1_PORT is used by our isolated container $L3_NAME (lsof)"
            else
                fail "host port $WEEK1_PORT is in use by another process (lsof)"
            fi
        else
            pass "host port $WEEK1_PORT is free (lsof)"
        fi
    else
        warn "lsof not found; skipped host port check"
    fi
    published_ids=$(docker ps --filter "publish=${WEEK1_PORT}" --format '{{.ID}}')
    if [ -n "$published_ids" ]; then
        if [ "$ours_port_match" = 1 ] && printf '%s\n' "$published_ids" | grep -q "$ours_running"; then
            pass "host port $WEEK1_PORT is published by our isolated container $L3_NAME"
        else
            fail "host port $WEEK1_PORT is published by another running container"
        fi
    else
        pass "host port $WEEK1_PORT is not published by running containers"
    fi
    if command -v orca >/dev/null 2>&1; then
        orca_ports=$(orca ports --json 2>/dev/null || true)
        if [ -n "$orca_ports" ]; then
            result=$(printf '%s' "$orca_ports" | python3 -c '
import json, sys
port = int(sys.argv[1])
try:
    data = json.load(sys.stdin)
except Exception:
    print("unknown")
    sys.exit(0)
ports = []
def walk(value):
    if isinstance(value, dict):
        if "port" in value:
            ports.append(value["port"])
        for item in value.values():
            walk(item)
    elif isinstance(value, list):
        for item in value:
            walk(item)
walk(data)
print("conflict" if port in ports else "ok")
' "$WEEK1_PORT" 2>/dev/null || echo unknown)
            case "$result" in
                conflict)
                    if [ "$ours_port_match" = 1 ]; then
                        pass "host port $WEEK1_PORT reported by orca ports (expected for our isolated container)"
                    else
                        fail "host port $WEEK1_PORT reported by orca ports"
                    fi
                    ;;
                ok) pass "host port $WEEK1_PORT not reported by orca ports" ;;
                *) warn "orca ports output not understood; skipped" ;;
            esac
        fi
    fi
    if docker volume inspect "$WEEK1_VOLUME" >/dev/null 2>&1; then
        note "volume $WEEK1_VOLUME already exists (isolated, will be reused)"
    else
        note "volume $WEEK1_VOLUME does not exist yet (created on first run)"
    fi
    if docker network inspect "$WEEK1_NETWORK" >/dev/null 2>&1; then
        note "network $WEEK1_NETWORK already exists (isolated, will be reused)"
    else
        note "network $WEEK1_NETWORK does not exist yet (created by up)"
    fi
    if [ -n "$ours_running" ]; then
        note "isolated l3-serve $L3_NAME already running ($ours_running)"
    else
        note "isolated l3-serve $L3_NAME is not running"
    fi
    if [ -n "${L3_ADMIN:-}" ]; then
        if [ "${#L3_ADMIN}" -ge 32 ]; then pass "L3_ADMIN is set (${#L3_ADMIN} chars, value not displayed)"; else fail "L3_ADMIN shorter than 32 characters"; fi
    else
        note "L3_ADMIN not set (required for up/flow)"
    fi
    [ "$FAILED" -eq 0 ]
}

up() {
    require_admin
    if ! preflight; then
        echo "Preflight failed; not starting the isolated stack." >&2
        exit 1
    fi
    if running=$(check_running_container); then
        note "isolated l3-serve already running: $L3_NAME ($running)"
        return 0
    fi
    umask 077
    mkdir -p "$WEEK1_STATE_DIR"
    chmod 700 "$WEEK1_STATE_DIR"
    if ! docker network inspect "$WEEK1_NETWORK" >/dev/null 2>&1; then
        docker network create --label "sovereignai.week1.project=$WEEK1_PROJECT" "$WEEK1_NETWORK" >/dev/null
        note "created isolated network $WEEK1_NETWORK"
    fi
    start=$(python3 -c 'import time; print(time.time())')
    L3_ADMIN="$L3_ADMIN" L3_PORT="$WEEK1_PORT" L3_VOLUME="$WEEK1_VOLUME" \
        L3_NETWORK="$WEEK1_NETWORK" L3_NAME="$L3_NAME" \
        nohup "$ROOT/llmops/stack.sh" l3-serve >"$WEEK1_LOG" 2>&1 </dev/null &
    echo $! > "$WEEK1_STATE_DIR/l3-serve.pid"
    if python3 - "$WEEK1_PORT" "$L3_NAME" <<'PY'
import subprocess, sys, time, urllib.error, urllib.request
port, name = int(sys.argv[1]), sys.argv[2]
deadline = time.time() + 30
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
while time.time() < deadline:
    state = subprocess.run(
        ["docker", "inspect", name, "--format", "{{.State.Running}}"],
        capture_output=True, text=True,
    )
    if state.returncode == 0 and state.stdout.strip() == "true":
        # Unauthenticated /v1/policies returns 401 without writing an audit event.
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/policies",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(request, timeout=1) as response:
                if response.status in (200, 401, 403):
                    sys.exit(0)
        except urllib.error.HTTPError as error:
            if error.code in (200, 401, 403):
                sys.exit(0)
        except Exception:
            pass
    time.sleep(0.2)
sys.exit(1)
PY
    then
        end=$(python3 -c 'import time; print(time.time())')
        elapsed=$(python3 -c "print(round($end - $start, 2))")
        container=$(docker ps --filter "name=^/${L3_NAME}$" --format '{{.ID}}')
        echo "READY project=$WEEK1_PROJECT port=$WEEK1_PORT volume=$WEEK1_VOLUME network=$WEEK1_NETWORK container=$L3_NAME($container) ready_seconds=$elapsed"
        echo "日志：$WEEK1_LOG"
    else
        echo "l3-serve did not become ready; log tail:" >&2
        tail -n 20 "$WEEK1_LOG" >&2 || true
        exit 1
    fi
}

flow() {
    require_admin
    mkdir -p "$WEEK1_STATE_DIR"
    chmod 700 "$WEEK1_STATE_DIR"
    L3_ADMIN="$L3_ADMIN" python3 "$ROOT/scripts/week1/l3_flow_check.py" \
        --base-url "http://127.0.0.1:$WEEK1_PORT" \
        --evidence "$WEEK1_EVIDENCE" \
        --audit-output "$WEEK1_AUDIT" \
        --project "$WEEK1_PROJECT" "$@"
}

status() {
    echo "project=$WEEK1_PROJECT port=$WEEK1_PORT volume=$WEEK1_VOLUME network=$WEEK1_NETWORK name=$L3_NAME"
    if running=$(check_running_container); then
        echo "container=running id=$running"
        docker port "$L3_NAME" 2>/dev/null || true
    else
        echo "container=not running"
    fi
    if docker volume inspect "$WEEK1_VOLUME" >/dev/null 2>&1; then
        echo "volume=present (retained for retest)"
    else
        echo "volume=absent"
    fi
    if docker network inspect "$WEEK1_NETWORK" >/dev/null 2>&1; then
        echo "network=present"
    else
        echo "network=absent"
    fi
}

down() {
    if running=$(check_running_container); then
        docker stop "$L3_NAME" >/dev/null
        note "stopped isolated container $L3_NAME ($running)"
    else
        note "isolated container $L3_NAME is not running"
    fi
    note "volume $WEEK1_VOLUME and network $WEEK1_NETWORK left intact for retest"
}

case "$MODE" in
    preflight) preflight ;;
    up) up ;;
    flow) flow "$@" ;;
    status) status ;;
    down) down ;;
    *) usage ;;
esac
