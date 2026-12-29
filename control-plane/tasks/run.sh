#!/bin/sh
# Thin commands around compose.yaml: check, serve, stop, status.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
TASKS="$ROOT/control-plane/tasks"
. "$ROOT/llmops/scripts/images.sh"
# The caller's shell must not add files, profiles or orphan removal.
unset COMPOSE_FILE COMPOSE_PROFILES COMPOSE_ENV_FILES COMPOSE_REMOVE_ORPHANS

die() { echo "ERROR: $*" >&2; exit 1; }
need() { eval "[ -n \"\${$1-}\" ]" || die "$1: $2"; }
load_images() {
    sai_load_images "${LLMOPS_ENV_FILE:-"$ROOT/deploy/compose/.env"}"
    sai_default_notice
    sai_require_dhi "$LITELLM_IMAGE" || exit 1
}
internal_network() {
    [ "$(docker network inspect -f '{{.Internal}}' "$1" 2>/dev/null)" = true ] ||
        die "Docker network $1 must exist and be internal"
}
# Containers and networks of this Compose project, as name|managed|volume.
list_project() {
    format='{{.Names}}|{{.Label "sovereignai.l3.managed"}}|{{.Label "sovereignai.l3.volume"}}'
    docker ps -a --filter "$in_project" --format "$format" &&
        docker network ls --filter "$in_project" --format "$(echo "$format" | sed s/Names/Name/)"
}
# Nothing may be started, changed or removed in a project that is not all ours.
require_ownership() {
    existing=$(list_project) || die "docker query failed; nothing was changed"
    foreign=$(printf '%s\n' "$existing" | awk -F'|' -v v="$L3_VOLUME" 'NF && !($2 == "true" && $3 == v) {print $1}')
    [ -z "$foreign" ] ||
        die "Compose project $project holds objects that are not L3 on volume $L3_VOLUME; nothing was changed:" $foreign
}
container() { docker ps -aq --filter "$in_project" --filter "label=com.docker.compose.service=$1"; }
published() {
    docker inspect -f '{{range $p, $b := .NetworkSettings.Ports}}{{range $b}}{{.HostPort}} {{end}}{{end}}' "$1"
}
# Other L3 instances keep their own ledger. Includes unlabeled older releases.
warn_other_instances() {
    all=$(docker ps -a --no-trunc --format '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "sovereignai.l3.managed"}}|{{.Label "sovereignai.l3.volume"}}|{{.Mounts}}|{{.State}}|{{.Ports}}') ||
        die "docker ps failed"
    others=$(printf '%s\n' "$all" | awk -F'|' -v p="$project" '
        $2 != p && ($3 == "true" || $1 ~ /^l3-(serve|forward)-/) {
            print "  " $1 "  volume=" ($4 ? $4 : $5) "  state=" $6 "  ports=" $7 }')
    [ -z "$others" ] || cat >&2 <<NOTICE
NOTICE: other L3 containers exist on this host:
$others
Revoking or disabling here has no effect on them. 在这里撤销对它们无效。
Revoke on each of them, or stop them.
NOTICE
}
status() {
    bad=
    docker ps -a --filter "$in_project" --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}' || die "docker ps failed"
    services="l3 edge"
    case "$existing" in *"${project}_lf|"*) services="$services lf-proxy" ;; esac
    for service in $services; do
        id=$(container "$service") || die "docker ps failed"
        if [ -z "$id" ]; then
            bad=1
            echo "PROBLEM: $service does not exist. Recover: run l3-serve with the same settings" >&2
            continue
        fi
        detail=$(docker inspect -f '{{.State.Status}}{{if .State.Health}} {{.State.Health.Status}}{{end}}, last exit code {{.State.ExitCode}}, restarted {{.RestartCount}} times{{if .State.OOMKilled}}, out of memory{{end}} {{.State.Error}}' "$id") ||
            die "docker inspect failed"
        name=$(docker inspect -f '{{slice .Name 1}}' "$id")
        case "$detail" in
            "running unhealthy"*|restarting*) fix=restart ;;
            running*) continue ;;
            *) fix=start ;;
        esac
        bad=1
        echo "PROBLEM: $name is $detail. Recover: docker $fix $name" >&2
        docker logs --tail 3 "$id" >&2 || true
    done
    id=$(container edge)
    if [ -z "$bad" ]; then
        # shellcheck disable=SC2046
        python3 "$TASKS/launch.py" probe 3 $(published "$id") || {
            bad=1
            echo "PROBLEM: an entry does not answer; it may be overloaded. Use the emergency command below, or: docker restart $name" >&2
        }
    fi
    id=$(container l3)
    if [ -n "$id" ]; then
        echo "Emergency revoke/disable that needs neither port (one JSON line on stdin, see control-plane/tasks/README.md):"
        docker inspect -f '  docker exec -i {{slice .Name 1}} {{index .Config.Entrypoint 0}} /tasks/emergency_control.py' "$id"
    fi
    [ -z "$bad" ]
}

case "$1" in
    l3-check|l3-langfuse-check)
        L3_ADMIN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
        export L3_ADMIN
        if [ "$1" = l3-langfuse-check ]; then
            need L3_REGISTRY_PROJECT "Set the Compose project running Langfuse"
            python3 "$TASKS/langfuse_config.py" --require-enabled --gateway || exit 1
            set -- --network "${L3_REGISTRY_PROJECT}_lf-link" -e L3_LF_PUBLIC_KEY -e L3_LF_SECRET_KEY
        else
            set -- --network none -e L3_TEST_EVIDENCE
        fi
        load_images
        exec docker run --rm --read-only --tmpfs /tmp:rw,size=128m --user "$LITELLM_USER" --cap-drop ALL --security-opt no-new-privileges \
            -v "$TASKS:/tasks:ro" -v "$ROOT/trust-engine:/trust:ro" \
            -e PYTHONPATH=/tasks:/trust -e L3_ADMIN -e HOME=/tmp -e L3_DB=/tmp/tasks.sqlite "$@" \
            --entrypoint "$LITELLM_PYTHON" "$LITELLM_IMAGE" /tasks/check_tasks.py
        ;;
    l3-serve|l3-stop|l3-status) ;;
    *) exit 2 ;;
esac

need L3_VOLUME "Set a dedicated Docker volume name"
[ -z "${L3_NAME+x}" ] || die "L3_NAME is not supported any more; set L3_PROJECT and read the container name from l3-status"
project=${L3_PROJECT:-$L3_VOLUME}
case "$project" in
    [!a-z0-9]*|*[!a-z0-9_-]*) die "L3_PROJECT must be a Compose project name (a-z, 0-9, _ and -); it defaults to L3_VOLUME" ;;
esac
[ "$project" != "${L3_REGISTRY_PROJECT:-}" ] || die "L3_PROJECT must differ from L3_REGISTRY_PROJECT ($project)"
in_project="label=com.docker.compose.project=$project"
case "$1" in
    l3-serve)
        need L3_ADMIN "Set a random secret first"
        # What L3 refuses at startup is refused here, while a running instance still serves.
        python3 "$TASKS/launch.py" settings || exit 1
        [ -z "${L3_NETWORK:-}" ] || die "L3_NETWORK is not supported; clients use the published port"
        ports=$(python3 "$TASKS/launch.py" ports "${L3_PORT:-8093}" "${L3_CONTROL_PORT:-}") || exit 1
        L3_PORT=${ports% *} L3_CONTROL_PORT=${ports#* }
        # Without a built console, mount a directory that has no index.html.
        L3_CONSOLE_DIR="$ROOT/control-plane/console/dist"
        [ -f "$L3_CONSOLE_DIR/index.html" ] || L3_CONSOLE_DIR=$TASKS
        # A label, so that changed code or proxy configuration recreates the containers.
        L3_SOURCE=$(python3 "$TASKS/launch.py" hash "$TASKS" "$ROOT/trust-engine" "$L3_CONSOLE_DIR")
        export L3_VOLUME L3_PORT L3_CONTROL_PORT L3_CONSOLE_DIR L3_SOURCE
        python3 "$TASKS/langfuse_config.py" --gateway || exit 1
        set -- -f "$TASKS/compose.yaml"
        if [ "${L3_REGISTRY_DSN+x}${L3_REGISTRY_PROJECT+x}${L3_MCP_KEY+x}${L3_LF_PUBLIC_KEY+x}" ]; then
            [ -z "${L3_MCP_KEY+x}" ] || need L3_MCP_KEY "Set the dedicated scoped MCP key"
            need L3_REGISTRY_DSN "Set the read-only registry DSN"
            need L3_REGISTRY_PROJECT "Set the LiteLLM Compose project"
            internal_network "${L3_REGISTRY_PROJECT}_l3-link"
            set -- "$@" -f "$TASKS/compose.linked.yaml"
        fi
        if [ "${L3_LF_PUBLIC_KEY+x}" ]; then
            need L3_MCP_KEY "Enable scoped MCP forwarding first"
            internal_network "${L3_REGISTRY_PROJECT}_lf-link"
            set -- "$@" -f "$TASKS/compose.langfuse.yaml"
        fi
        load_images
        require_ownership
        # Early, readable refusal. The lock inside the volume is what enforces it.
        users=$(docker ps --filter "volume=$L3_VOLUME" --format '{{.Names}} {{.Label "com.docker.compose.project"}}') ||
            die "docker ps failed"
        others=$(printf '%s\n' "$users" | awk -v p="$project" 'NF && $2 != p {print $1}')
        [ -z "$others" ] || die "volume $L3_VOLUME is already in use by: $others"
        warn_other_instances
        edge=$(container edge) || die "docker ps failed"
        own=
        [ -z "$edge" ] || own=$(published "$edge") || die "docker inspect failed"
        python3 "$TASKS/launch.py" free "$own" "$L3_PORT" "$L3_CONTROL_PORT" || exit 1
        docker volume create "$L3_VOLUME" >/dev/null
        if ! docker compose --env-file /dev/null -p "$project" "$@" up -d --wait --wait-timeout 90 ||
            ! python3 "$TASKS/launch.py" probe 15 "$L3_PORT" "$L3_CONTROL_PORT"; then
            docker compose -p "$project" "$@" logs --no-log-prefix --tail 5 l3 edge >&2 || true
            [ -z "$existing" ] ||
                die "L3 did not start with the new settings; its containers were left in place, see l3-status"
            docker compose --env-file /dev/null -p "$project" "$@" down >&2 || true
            die "L3 did not start; its containers and networks were removed, volume $L3_VOLUME was kept"
        fi
        echo "L3 http://127.0.0.1:$L3_PORT  revoke/disable also http://127.0.0.1:$L3_CONTROL_PORT"
        echo "It runs in the background: l3-status shows its state, l3-stop stops it."
        ;;
    l3-stop)
        require_ownership
        # From / so that no compose.yaml or .env of the caller's directory is read.
        cd /
        docker compose -p "$project" down
        ;;
    l3-status)
        require_ownership
        status
        ;;
esac
