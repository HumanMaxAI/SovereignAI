#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DEPLOY="$ROOT/deploy/compose"
ENV_FILE=${LLMOPS_ENV_FILE:-"$DEPLOY/.env"}

usage() {
    echo "Usage: $0 {init|init-db} | {opc|enterprise} <docker compose arguments>" >&2
    echo "Operations: opc pull-models (online only) or {opc|enterprise} {doctor|smoke|eval [datasets|fetch ID|run ID [--download] [--limit N]|moonshot|performance|history|show RUN_ID] [--model ID] [--export]|benchmark [options]|backup <file>|restore-check <file>}" >&2
    echo "Set LLMOPS_ONLINE=1 only while provisioning model artifacts." >&2
    exit 2
}

[ "$#" -gt 0 ] || usage
MODE=$1
shift
case "$MODE" in
    init-db)
        [ "$#" -eq 0 ] || usage
        [ -f "$ENV_FILE" ] || { echo "Run $0 init first." >&2; exit 1; }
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
        if [ -e "$ENV_FILE" ]; then
            echo "Environment file already exists; leaving it unchanged." >&2
            exit 1
        fi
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
            { cat "$DEPLOY/.env.example"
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
    opc|enterprise) ;;
    *) usage ;;
esac
[ "$#" -gt 0 ] || usage
if [ "$1" = eval ] && { [ "${2:-}" = datasets ] || [ "${2:-}" = fetch ]; }; then
    shift
    exec python3 "$ROOT/evaluation/moonshot/catalog.py" "$@"
fi
if [ ! -f "$ENV_FILE" ]; then
    echo "Missing environment file. Run $0 init first." >&2
    exit 1
fi

PROJECT=${LLMOPS_PROJECT_NAME:-"sovereignai-$MODE"}
case "$PROJECT" in
    ''|*[!a-z0-9_-]*|[-_]*) echo "Invalid LLMOPS_PROJECT_NAME." >&2; exit 2 ;;
esac
ONLINE=${LLMOPS_ONLINE:-0}
case "$ONLINE" in
    0|1) ;;
    *) echo "LLMOPS_ONLINE must be 0 or 1." >&2; exit 2 ;;
esac
# Explicit files make invocation independent of the working directory.
OVERLAY=$(mktemp)
trap 'rm -f "$OVERLAY"' EXIT
python3 "$ROOT/llmops/scripts/catalogue.py" "$MODE" "$ONLINE" > "$OVERLAY"
compose() {
    if [ "$ONLINE" = 1 ]; then
        set -- -f "$DEPLOY/compose.online.yaml" "$@"
    fi
    docker compose --project-name "$PROJECT" \
        --env-file "$DEPLOY/images.lock.env" --env-file "$ENV_FILE" \
        -f "$DEPLOY/compose.yaml" -f "$OVERLAY" -f "$DEPLOY/compose.$MODE.yaml" "$@"
}
case "$1" in
    backup|restore-check)
        [ "$#" -eq 2 ] || usage
        command -v python3 >/dev/null
        python3 "$ROOT/llmops/scripts/database.py" "$1" "$MODE" "$2"
        ;;
    pull-models)
        [ "$#" -eq 1 ] && [ "$MODE" = opc ] && [ "$ONLINE" = 1 ] || usage
        compose exec -T litellm /opt/litellm/bin/python /etc/sovereignai/smoke.py pull-models
        ;;
    eval|benchmark)
        ACTION=$1
        shift
        python3 "$ROOT/evaluation/cli.py" "$MODE" "$PROJECT" "$ACTION" "$@"
        ;;
    smoke)
        [ "$#" -eq 1 ] || usage
        compose exec -T litellm /opt/litellm/bin/python /etc/sovereignai/smoke.py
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
        echo "PASS: Compose configuration and Docker engine; project=$PROJECT profile=$MODE online=$ONLINE"
        if [ "$MODE" = enterprise ]; then
            echo "NVIDIA device access and GPU compatibility still require live serving validation."
        fi
        ;;
    *) compose "$@" ;;
esac
