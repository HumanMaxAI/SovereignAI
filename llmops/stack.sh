#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DEPLOY="$ROOT/deploy/compose"
ENV_FILE=${LLMOPS_ENV_FILE:-"$DEPLOY/.env"}
. "$ROOT/llmops/scripts/images.sh"

usage() {
    echo "Usage: $0 {init|init-db|init-langfuse|guardrails-check|kya-check|l3-check|l3-langfuse-check|l3-serve|l3-stop|l3-status} | {opc|enterprise} <docker compose arguments>" >&2
    echo "Operations: opc pull-chat | opc pull-models (online only) or {opc|enterprise} {doctor|smoke|eval [datasets|fetch ID|run ID [--download] [--limit N] [--lens]|lens RUN_ID|moonshot|performance|history|show RUN_ID] [--model ID] [--export]|benchmark [options]|backup <file>|restore-check <file>}" >&2
    echo "Run without arguments for the menu, or use opc {minimal|standard|advanced} [command]." >&2
    echo "Set LLMOPS_ONLINE=1 only while provisioning model artifacts." >&2
    exit 2
}

if [ "$#" -eq 0 ] || { [ "$#" -eq 1 ] && [ "$1" = opc ]; }; then
    cat >&2 <<'MENU'
SovereignAI  /  OPC
  1  最简版   Minimal    多模型网关   LiteLLM、Ollama、PostgreSQL、Redis
  2  标准版   Standard   最简版 + MCP、测试 Agent（含外部工具）
  3  高级版   Advanced   标准版 + Langfuse 观测
  q  退出
切换模式会停止本项目不再使用的可选服务，保留数据卷。启动不会下载模型。
MENU
    while :; do
        printf '请选择 [1/2/3/q]，默认 1 > ' >&2
        IFS= read -r choice || exit 2
        case "$choice" in
            1|'') set -- opc minimal; break ;;
            2) set -- opc standard; break ;;
            3) set -- opc advanced; break ;;
            q|Q) exit 0 ;;
            *) echo "请输入 1、2、3 或 q。" >&2 ;;
        esac
    done
fi
LF_REQUIRED_SECRETS="DB REDIS CLICKHOUSE S3 AUTH SALT ENCRYPTION PASSWORD PUBLIC SECRET"
LF_APP_SECRETS="DB_APP S3_APP"
LF_SECRETS="$LF_REQUIRED_SECRETS $LF_APP_SECRETS"
LF_VOLUMES="lf-v4-pg19 lf-v4-redis lf-v4-clickhouse lf-v4-minio"
docker_required() {
    if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
        echo "Docker engine is unavailable; start Docker and retry. No files were changed." >&2
        exit 1
    fi
}
# Return 0 if the volume exists, 1 if Docker explicitly reports it does not
# exist ("no such volume"/"No such volume"), and stop with a non-zero exit on
# any other inspect error (permissions, daemon/context errors, unknown output)
# so callers never treat an inspection failure as a fresh installation.
volume_exists_or_die() {
    if _vi_output=$(docker volume inspect "$1" 2>&1); then
        return 0
    fi
    case $_vi_output in
        *"no such volume"*|*"No such volume"*) return 1 ;;
    esac
    echo "Failed to inspect Docker volume $1; refusing to continue. No files were changed." >&2
    if [ -n "$_vi_output" ]; then
        printf '%s\n' "$_vi_output" >&2
    fi
    exit 1
}
MODE=$1
shift
case "$MODE" in
    l3-check|l3-langfuse-check|l3-serve|l3-stop|l3-status)
        [ "$#" -eq 0 ] || usage
        exec sh "$ROOT/control-plane/tasks/run.sh" "$MODE"
        ;;
    kya-check)
        [ "$#" -eq 0 ] || usage
        exec sh "$ROOT/control-plane/guardrails/kya.sh"
        ;;
    guardrails-check)
        [ "$#" -eq 0 ] || usage
        # Run the pinned proxy and a synthetic provider on isolated loopback.
        sai_load_images "$ENV_FILE"
        sai_default_notice
        sai_require_dhi "$LITELLM_IMAGE" || exit 1
        LLMOPS_GUARDRAILS=1 LLMOPS_LANGFUSE=0 python3 "$ROOT/llmops/scripts/catalogue.py" opc 0 |
            docker run --rm -i --network none --user "$LITELLM_USER" --cap-drop ALL \
                --security-opt no-new-privileges --read-only --tmpfs /tmp:rw,size=256m \
                -v "$ROOT/control-plane/guardrails:/checks:ro" \
                -v "$ROOT/llmops/routing/litellm/cache_policy.py:/hooks/cache_policy.py:ro" \
                -e HOME=/tmp -e PYTHONPATH=/checks:/hooks -e LITELLM_LOCAL_MODEL_COST_MAP=True \
                -e LITELLM_TELEMETRY=False -e RESPONSE_CACHE_ENABLED=false \
                --entrypoint "$LITELLM_PYTHON" "$LITELLM_IMAGE" -u /checks/check.py
        exit 0
        ;;
    init-langfuse)
        [ "$#" -eq 0 ] || usage
        docker_required
        if [ -L "$ENV_FILE.langfuse" ]; then
            echo "Refusing to operate on a symlinked Langfuse environment file: $ENV_FILE.langfuse. Resolve the symlink or update its target explicitly and retry; no files were changed." >&2
            exit 1
        fi
        # When no project name is supplied, check the default Compose project
        # name as well: a lost environment file for an existing default install
        # must never be replaced by freshly generated credentials.
        lf_project=${LLMOPS_PROJECT_NAME:-${PROJECT:-sovereignai-opc}}
        case "$lf_project" in
            ''|*[!a-z0-9_-]*|[-_]*) echo "Invalid Langfuse Compose project name." >&2; exit 2 ;;
        esac
        if [ ! -f "$ENV_FILE.langfuse" ]; then
            for v in $LF_VOLUMES; do
                if volume_exists_or_die "${lf_project}_${v}"; then
                    echo "Existing Langfuse volume ${lf_project}_${v} found, but $ENV_FILE.langfuse is missing." >&2
                    echo "Refusing to generate new Langfuse credentials for existing volumes; restore the original environment file from backup or handle it manually per deploy/compose/LANGFUSE-HARDENING.md section 4.1." >&2
                    exit 1
                fi
            done
        fi
        if [ ! -e "$ENV_FILE" ]; then
            sh "$ROOT/llmops/stack.sh" init
        fi
        sai_load_images "$ENV_FILE"
        if [ -f "$ENV_FILE.langfuse" ]; then
            missing_required=
            for name in $LF_REQUIRED_SECRETS; do
                if ! grep -Eq "^LF_${name}=[^[:space:]#]+" "$ENV_FILE.langfuse"; then
                    missing_required="$missing_required LF_$name"
                fi
            done
            if [ -n "$missing_required" ]; then
                echo "Missing required Langfuse credential(s) in $ENV_FILE.langfuse:${missing_required}." >&2
                echo "Refusing to generate replacement secrets; restore them from backup or fix the file before retrying." >&2
                exit 1
            fi
            missing=
            for name in $LF_APP_SECRETS; do
                if ! grep -Eq "^LF_${name}=[^[:space:]#]+" "$ENV_FILE.langfuse"; then
                    missing="$missing $name"
                fi
            done
            if [ -z "$missing" ]; then
                chmod 600 "$ENV_FILE.langfuse"
                echo "Reusing existing Langfuse credentials: $ENV_FILE.langfuse"
                exit 0
            fi
            command -v openssl >/dev/null
            umask 077
            tmp=$(mktemp "${ENV_FILE}.langfuse.tmp.XXXXXX")
            trap 'rm -f -- "$tmp"' EXIT
            chmod 600 "$tmp"
            {
                cat "$ENV_FILE.langfuse"
                if [ -s "$ENV_FILE.langfuse" ] &&
                   [ "$(tail -c 1 "$ENV_FILE.langfuse" | wc -l | tr -d ' ')" = 0 ]; then
                    printf '\n'
                fi
                for name in $missing; do
                    value=$(openssl rand -hex 32)
                    printf 'LF_%s=%s\n' "$name" "$value"
                done
            } > "$tmp"
            for name in $LF_SECRETS; do
                if ! grep -Eq "^LF_${name}=[^[:space:]#]+" "$tmp"; then
                    echo "Failed to prepare Langfuse credentials; original file left unchanged." >&2
                    exit 1
                fi
            done
            chmod 600 "$tmp"
            mv -f -- "$tmp" "$ENV_FILE.langfuse"
            trap - EXIT
            echo "Added missing Langfuse credentials:$missing ($ENV_FILE.langfuse)"
            exit 0
        fi
        umask 077
        (
            set -C
            for name in $LF_SECRETS; do
                value=$(openssl rand -hex 32)
                printf 'LF_%s=%s\n' "$name" "$value"
            done > "$ENV_FILE.langfuse"
        )
        chmod 600 "$ENV_FILE.langfuse"
        exit 0
        ;;
    init-db)
        [ "$#" -eq 0 ] || usage
        docker_required
        [ -f "$ENV_FILE" ] || { echo "Run $0 init first." >&2; exit 1; }
        sai_load_images "$ENV_FILE"
        command -v openssl >/dev/null
        chmod 600 "$ENV_FILE"
        for NAME in POSTGRES_PASSWORD LITELLM_DB_PASSWORD LITELLM_SALT_KEY REDIS_PASSWORD; do
            if ! grep -q "^${NAME}=" "$ENV_FILE"; then
                VALUE=$(openssl rand -hex 32)
                printf '\n%s=%s\n' "$NAME" "$VALUE" >> "$ENV_FILE"
            fi
        done
        echo "Added missing database and Redis secrets; existing credentials preserved."
        exit 0
        ;;
    init)
        [ "$#" -eq 0 ] || usage
        docker_required
        if [ -e "$ENV_FILE" ]; then
            echo "Environment file already exists; leaving it unchanged." >&2
            exit 1
        fi
        IMAGE_MODE=${SOVEREIGNAI_IMAGES:-official}
        case "$IMAGE_MODE" in
            official|dhi) ;;
            *) echo "SOVEREIGNAI_IMAGES must be official or dhi." >&2; exit 2 ;;
        esac
        command -v openssl >/dev/null
        GATEWAY_KEY=$(openssl rand -hex 32)
        INFERENCE_KEY=$(openssl rand -hex 32)
        DATABASE_ADMIN_PASSWORD=$(openssl rand -hex 32)
        DATABASE_APP_PASSWORD=$(openssl rand -hex 32)
        REDIS_SECRET=$(openssl rand -hex 32)
        DATABASE_SALT=$(openssl rand -hex 32)
        umask 077
        # noclobber also prevents overwriting a file created concurrently.
        (
            set -C
            { sed "s/^SOVEREIGNAI_IMAGES=.*/SOVEREIGNAI_IMAGES=$IMAGE_MODE/" "$DEPLOY/.env.example"
              printf '\nLITELLM_MASTER_KEY=sk-%s\n' "$GATEWAY_KEY"
              printf 'VLLM_API_KEY=sk-%s\n' "$INFERENCE_KEY"
              printf 'REDIS_PASSWORD=%s\n' "$REDIS_SECRET"
              printf 'POSTGRES_PASSWORD=%s\n' "$DATABASE_ADMIN_PASSWORD"
              printf 'LITELLM_DB_PASSWORD=%s\n' "$DATABASE_APP_PASSWORD"
              printf 'LITELLM_SALT_KEY=%s\n' "$DATABASE_SALT"
            } > "$ENV_FILE"
        )
        echo "Created private environment file: $ENV_FILE"
        exit 0
        ;;
    opc|enterprise) docker_required ;;
    *) usage ;;
esac
[ "$#" -gt 0 ] || usage
PRESET=custom
case "$MODE:$1" in
    opc:minimal|opc:standard|opc:advanced|opc:unified)
        PRESET=$1
        shift
        if [ "$#" -eq 0 ]; then set -- up -d --wait; fi
        case "$PRESET" in
            minimal|standard)
                tools=0
                if [ "$PRESET" = standard ]; then tools=1; fi
                export LLMOPS_MCP="$tools" LLMOPS_AGENT="$tools" LLMOPS_LANGFUSE=0
                if [ "$1" = up ] && [ ! -e "$ENV_FILE" ]; then sh "$ROOT/llmops/stack.sh" init; fi
                ;;
            advanced|unified)
                export LLMOPS_MCP=1 LLMOPS_AGENT=1 LLMOPS_LANGFUSE=1
                if [ "$1" = up ]; then
                    lf_project=${LLMOPS_PROJECT_NAME:-"sovereignai-$MODE"}
                    existing_volume=
                    case "$lf_project" in
                        ''|*[!a-z0-9_-]*|[-_]*) echo "Invalid Langfuse Compose project name." >&2; exit 2 ;;
                    esac
                    for v in $LF_VOLUMES; do
                        if volume_exists_or_die "${lf_project}_${v}"; then
                            existing_volume="$v"
                            break
                        fi
                    done
                    if [ -n "$existing_volume" ]; then
                        if [ ! -f "$ENV_FILE.langfuse" ]; then
                            echo "Existing Langfuse volume ${lf_project}_${existing_volume} found, but $ENV_FILE.langfuse is missing." >&2
                            echo "Refusing to upgrade existing Langfuse volumes in place automatically." >&2
                            echo "Back up the environment file and all four volumes first (deploy/compose/LANGFUSE-HARDENING.md section 4.1), then restore the original environment file or handle credentials manually and run:" >&2
                            echo "  LLMOPS_LANGFUSE=1 ./llmops/stack.sh init-langfuse" >&2
                            echo "  LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait" >&2
                            exit 1
                        fi
                        missing=
                        for name in $LF_SECRETS; do
                            if ! grep -Eq "^LF_${name}=[^[:space:]#]+" "$ENV_FILE.langfuse"; then
                                missing="$missing LF_$name"
                            fi
                        done
                        if [ -n "$missing" ]; then
                            echo "Existing Langfuse volume ${lf_project}_${existing_volume} found, but $ENV_FILE.langfuse is missing:${missing}." >&2
                            echo "Refusing to upgrade existing Langfuse volumes in place automatically." >&2
                            echo "Back up the environment file and all four volumes first (deploy/compose/LANGFUSE-HARDENING.md section 4.1), then restore or prepare the credentials manually and run:" >&2
                            echo "  LLMOPS_LANGFUSE=1 ./llmops/stack.sh init-langfuse" >&2
                            echo "  LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait" >&2
                            exit 1
                        fi
                    fi
                    sh "$ROOT/llmops/stack.sh" init-langfuse
                fi
                ;;
        esac
        ;;
esac
export LLMOPS_PRESET="$PRESET"
if [ "$1" = eval ] && { [ "${2:-}" = datasets ] || [ "${2:-}" = fetch ]; }; then
    shift
    exec python3 "$ROOT/evaluation/moonshot/catalog.py" "$@"
fi
if [ ! -f "$ENV_FILE" ]; then
    echo "Missing environment file. Run $0 init first." >&2
    exit 1
fi
IMAGE_ENV=$(mktemp)
sai_load_images "$ENV_FILE" "$IMAGE_ENV"

PROJECT=${LLMOPS_PROJECT_NAME:-"sovereignai-$MODE"}
case "$PROJECT" in
    ''|*[!a-z0-9_-]*|[-_]*) echo "Invalid LLMOPS_PROJECT_NAME." >&2; exit 2 ;;
esac
case "${LLMOPS_MCP:-0}:${LLMOPS_AGENT:-0}" in
    0:0) ;;
    1:0|0:1|1:1)
        [ "$MODE" = opc ] || usage
        export LLMOPS_MCP=1
        export LLMOPS_AGENT_FILE="$DEPLOY/.env.mcp-agent.$PROJECT"
        ;;
    *) echo "LLMOPS_MCP and LLMOPS_AGENT must be 0 or 1." >&2; exit 2 ;;
esac
# Compose 2.x expands required variables even for inactive profiles.
# Validate generated credentials here without sourcing the file or logging values.
# Stop/down/ps must keep working with an older 10-key Langfuse environment file
# (before init-langfuse adds the application credentials), so operators can
# always stop running services; all other commands still require full keys.
case "${1:-}" in
    stop|down|ps) ;;
    *)
        if [ "${LLMOPS_LANGFUSE:-0}" = 1 ]; then
            for name in $LF_SECRETS; do
                if ! grep -Eq "^LF_${name}=[^[:space:]#]+" "$ENV_FILE.langfuse"; then
                    echo "Missing LF_$name in $ENV_FILE.langfuse. Check the Langfuse credentials." >&2
                    exit 1
                fi
            done
        fi
        ;;
esac
ONLINE=${LLMOPS_ONLINE:-0}
case "$ONLINE" in
    0|1) ;;
    *) echo "LLMOPS_ONLINE must be 0 or 1." >&2; exit 2 ;;
esac
# Explicit files make invocation independent of the working directory.
OVERLAY=$(mktemp)
MODEL_OVERLAY=$(mktemp)
trap 'rm -f "$IMAGE_ENV" "$OVERLAY" "$MODEL_OVERLAY"' EXIT
python3 "$ROOT/llmops/scripts/catalogue.py" "$MODE" "$ONLINE" > "$OVERLAY"
compose() {
    if [ -s "$MODEL_OVERLAY" ]; then
        set -- -f "$MODEL_OVERLAY" "$@"
    fi
    # Inherited profiles must not enable services without their gateway settings.
    export COMPOSE_PROFILES=""
    case "$PRESET" in
        standard) set -- --profile standard "$@" ;;
        advanced|unified) set -- --profile advanced "$@" ;;
        custom)
            if [ "${LLMOPS_MCP:-0}" = 1 ]; then set -- --profile mcp "$@"; fi
            if [ "${LLMOPS_AGENT:-0}" = 1 ]; then set -- --profile agent "$@"; fi
            if [ "${LLMOPS_LANGFUSE:-0}" = 1 ]; then set -- --profile langfuse "$@"; fi
            ;;
    esac
    set -- -f "$OVERLAY" "$@"
    if [ "$MODE" = enterprise ]; then set -- -f "$DEPLOY/compose.enterprise.yaml" "$@"; fi
    case "${LLMOPS_LANGFUSE:-0}" in
        1) set -- --env-file "$ENV_FILE.langfuse" "$@" ;;
        0) ;;
        *) echo "LLMOPS_LANGFUSE must be 0 or 1" >&2; exit 2 ;;
    esac
    docker compose --project-name "$PROJECT" \
        --env-file "$IMAGE_ENV" --env-file "$ENV_FILE" \
        -f "$DEPLOY/compose.yaml" "$@"
}
manage_mcp() {
    endpoint=$(compose port litellm 4000)
    LLMOPS_ENV_FILE="$ENV_FILE" MCP_PORT="${endpoint##*:}" \
        python3 "$ROOT/apps/mcp-check/manage.py" "$1"
}
prepare_models() {
    # Resolve the same external volume and pinned Python image as Compose.
    cache=$(compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["volumes"]["ollama-models"]["name"])')
    home_volume=$(compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["volumes"].get("ollama-home", {}).get("name", ""))')
    [ -n "$home_volume" ] || home_volume="${PROJECT}_ollama-home"
    image=$(compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["litellm"]["image"])')
    case "$cache" in
        ''|[!a-zA-Z0-9]*|*[!a-zA-Z0-9_.-]*|*_ollama-data)
            echo "Use a dedicated named Docker volume for the model cache." >&2; exit 2 ;;
    esac
    models=$(compose config --format json | python3 -c '
import json, sys
env = json.load(sys.stdin)["services"]["litellm"]["environment"]
print(env["MODEL_NAME"])
for name in env.get("EXTRA_ROUTES", "").split(","):
    if name:
        print(env[name.upper() + "_MODEL"])')
    docker volume create "$cache" >/dev/null
    if ! docker volume inspect "$home_volume" >/dev/null 2>&1; then
        docker volume create \
            --label "com.docker.compose.project=$PROJECT" \
            --label com.docker.compose.volume=ollama-home \
            "$home_volume" >/dev/null
    fi
    homes=$(docker volume ls --filter label=com.docker.compose.volume=ollama-data --format '{{.Name}}')
    set --
    for home in $homes; do
        if [ "$cache" != sovereignai-ollama-models ]; then
            continue
        fi
        case "$home" in
            "${PROJECT}_ollama-data"|sovereignai-opc_ollama-data|opc-test-*_ollama-data|sai-mcp-check_ollama-data)
                set -- "$@" -v "$home:/legacy/$home:ro" ;;
        esac
    done
    set -- "$@" -v "$home_volume:/home/ollama" -v "$cache:/models" \
        --entrypoint "$LITELLM_PYTHON" "$image" -I -B -
    while IFS= read -r model; do
        set -- "$@" "$model"
    done <<EOF
$models
EOF
    docker run --rm -i --network none --read-only --user 0:0 --cap-drop ALL \
        --cap-add CHOWN --cap-add SETUID --cap-add SETGID --security-opt no-new-privileges \
        "$@" < "$ROOT/llmops/scripts/model_cache.py" > "$MODEL_OVERLAY"
}
stop_extras() {
    # Only stop known optional services of this project. Leave volumes and other projects intact.
    running=$(docker ps --filter "label=com.docker.compose.project=$PROJECT" \
        --format '{{.ID}} {{.Label "com.docker.compose.service"}}')
    set --
    while read -r id service; do
        case "$service" in
            mcp-agent|clock|weather)
                if [ "$PRESET" = minimal ]; then set -- "$@" "$id"; fi ;;
            langfuse|lf-worker|lf-db|lf-db-init|lf-minio|lf-minio-init|lf-redis|lf-clickhouse)
                set -- "$@" "$id" ;;
        esac
    done <<EOF
$running
EOF
    if [ "$#" -gt 0 ]; then docker stop "$@"; fi
}
up_is_full_start() {
    # Return success only for a full project `up` (no explicit service operands
    # and no --no-deps). Explicit service starts must not trigger the implicit
    # MCP litellm/clock/weather start or drop their flags.
    shift
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --)
                shift
                [ "$#" -eq 0 ] && return 0 || return 1
                ;;
            --no-deps) return 1 ;;
            --no-deps=*)
                case "${1#--no-deps=}" in
                    true|TRUE|True|1|yes|YES) return 1 ;;
                    false|FALSE|False|0|no|NO) shift ;;
                    *) return 1 ;;
                esac
                ;;
            --attach|--exit-code-from|--no-attach|--pull|--scale|--timeout|--wait-timeout)
                [ "$#" -ge 2 ] || return 1
                shift 2
                ;;
            --attach=*|--exit-code-from=*|--no-attach=*|--pull=*|--scale=*|--timeout=*|--wait-timeout=*)
                shift
                ;;
            -t)
                [ "$#" -ge 2 ] || return 1
                shift 2
                ;;
            -t*)
                shift
                ;;
            --*)
                shift
                ;;
            -?*)
                _cluster=${1#-}
                while [ -n "$_cluster" ]; do
                    _char=${_cluster%"${_cluster#?}"}
                    _cluster=${_cluster#?}
                    case "$_char" in
                        d) ;;
                        t)
                            if [ -n "$_cluster" ]; then
                                _cluster=
                            else
                                [ "$#" -ge 2 ] || return 1
                                shift
                            fi
                            ;;
                        *) return 1 ;;
                    esac
                done
                shift
                ;;
            -*) shift ;;
            *) return 1 ;;
        esac
    done
    return 0
}
if [ "$SOVEREIGNAI_IMAGE_MODE" = dhi ]; then
    case "$1" in
        up|create|run|pull|pull-chat|pull-models)
            images=$(compose config --format json | python3 -c '
import json, sys
print("\n".join(sorted({
    service.get("image", "")
    for service in json.load(sys.stdin)["services"].values()
    if service.get("image")})))')
            # shellcheck disable=SC2086
            sai_require_dhi $images || exit 1
            ;;
    esac
elif [ "$SOVEREIGNAI_IMAGE_MODE" = official ]; then
    case "$1" in
        up|create|run) sai_default_notice ;;
    esac
fi
case "$1" in
    up|create|run)
        if [ "$MODE" = opc ]; then prepare_models; fi
        if [ "$1" = up ] && [ "${LLMOPS_MCP:-0}" = 1 ]; then
            if up_is_full_start "$@"; then
                compose up -d --wait litellm clock weather
                if [ "${LLMOPS_AGENT:-0}" = 1 ]; then
                    manage_mcp setup
                else
                    manage_mcp servers
                fi
            else
                echo "MCP auto-start skipped: MCP service registration, Agent key binding, and trace-ID check were not run because this 'up' used explicit services or --no-deps; run a full 'up' (without explicit services or --no-deps) if needed." >&2
            fi
        fi
        compose "$@"
        case "$PRESET:$1" in
            minimal:up|standard:up) stop_extras ;;
        esac
        ;;
    mcp-smoke)
        [ "${LLMOPS_AGENT:-0}" = 1 ] || usage
        manage_mcp check
        ;;
    backup|restore-check)
        [ "$#" -eq 2 ] || usage
        command -v python3 >/dev/null
        python3 "$ROOT/llmops/scripts/database.py" "$1" "$MODE" "$2"
        ;;
    pull-chat)
        [ "$#" -eq 1 ] && [ "$MODE" = opc ] && [ "$ONLINE" = 0 ] || usage
        prepare_models
        compose up -d --no-deps --wait inference
        if compose exec -T litellm "$LITELLM_PYTHON" /etc/sovereignai/smoke.py check-chat; then
            exit 0
        else
            code=$?
            [ "$code" = 44 ] || exit "$code"
        fi
        MODEL=$(compose exec -T litellm "$LITELLM_PYTHON" -c 'import os; print(os.environ["MODEL_NAME"])')
        [ -n "$MODEL" ] || exit 1
        (
            offline_overlay=$OVERLAY
            OVERLAY=$(mktemp)
            trap 'rm -f "$OVERLAY"' EXIT
            python3 "$ROOT/llmops/scripts/catalogue.py" opc 1 > "$OVERLAY"
            trap 'rm -f "$OVERLAY"; OVERLAY=$offline_overlay; compose up -d --no-deps --wait inference || exit 1' EXIT
            compose up -d --no-deps --wait inference
            compose exec -T inference /usr/bin/ollama pull "$MODEL"
        )
        ;;
    pull-models)
        [ "$#" -eq 1 ] && [ "$MODE" = opc ] && [ "$ONLINE" = 1 ] || usage
        compose exec -T litellm "$LITELLM_PYTHON" /etc/sovereignai/smoke.py pull-models
        ;;
    eval|benchmark)
        ACTION=$1
        shift
        python3 "$ROOT/evaluation/cli.py" "$MODE" "$PROJECT" "$ACTION" "$@"
        ;;
    langfuse-cleanup)
        [ "$#" -eq 1 ] || usage
        # Only retired Compose volumes, never current stores or unrelated projects.
        unused=$(docker volume ls --filter "label=com.docker.compose.project=$PROJECT" \
            --filter dangling=true --format '{{.Name}} {{.Label "com.docker.compose.volume"}}')
        while read -r volume key; do
            case "$key" in
                lf-db|lf-redis|lf-clickhouse|lf-minio|lf-v4-db)
                    [ "$volume" = "${PROJECT}_$key" ] || continue
                    docker volume rm "$volume"
                    ;;
            esac
        done <<EOF
$unused
EOF
        ;;
    langfuse-smoke)
        [ "${LLMOPS_LANGFUSE:-0}" = 1 ] || usage
        compose exec -T litellm "$LITELLM_PYTHON" /etc/sovereignai/lf_export.py
        ;;
    smoke)
        [ "$#" -eq 1 ] || usage
        compose exec -T litellm "$LITELLM_PYTHON" /etc/sovereignai/smoke.py
        ;;
    doctor)
        [ "$#" -eq 1 ] || usage
        if ! compose config --quiet >/dev/null 2>&1; then
            echo "Compose configuration is invalid; check environment settings." >&2
            exit 1
        fi
        if ! docker info >/dev/null 2>&1; then
            echo "Docker engine is unavailable; start it and retry." >&2
            exit 1
        fi
        echo "PASS: Compose configuration and Docker engine; project=$PROJECT profile=$MODE online=$ONLINE image_mode=$SOVEREIGNAI_IMAGE_MODE"
        if [ "$MODE" = enterprise ]; then
            echo "NVIDIA device access and GPU compatibility still require live serving validation."
        fi
        ;;
    *) compose "$@" ;;
esac
