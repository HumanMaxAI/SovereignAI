#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
ENV_FILE=${LLMOPS_ENV_FILE:-"$ROOT/deploy/compose/.env"}
. "$ROOT/llmops/scripts/images.sh"
sai_load_images "$ENV_FILE"
sai_default_notice
sai_require_dhi "$LITELLM_IMAGE" || exit 1
case "$1" in
    l3-check)
        L3_ADMIN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
        export L3_ADMIN
        program=check_tasks.py
        set -- --network none -e L3_DB=/tmp/tasks.sqlite
        ;;
    l3-serve)
        : "${L3_ADMIN:?Set L3_ADMIN to a random secret first}"
        program=server.py
        set -- -p "127.0.0.1:${L3_PORT:-8093}:8000" -v "${L3_VOLUME:-sovereignai-l3}:/home/nonroot" -e L3_DB=/home/nonroot/tasks.sqlite
        if [ -n "${L3_NAME:-}" ]; then
            set -- "$@" --name "$L3_NAME"
        fi
        if [ -n "${L3_NETWORK:-}" ]; then
            set -- "$@" --network "$L3_NETWORK"
        fi
        ;;
    *) exit 2 ;;
esac
exec docker run --rm --read-only --tmpfs /tmp:rw,size=128m --user "$LITELLM_USER" --cap-drop ALL --security-opt no-new-privileges \
    -v "$ROOT/control-plane/tasks:/tasks:ro" -v "$ROOT/trust-engine:/trust:ro" \
    -e PYTHONPATH=/tasks:/trust -e L3_ADMIN -e HOME=/tmp "$@" \
    --entrypoint "$LITELLM_PYTHON" "$LITELLM_IMAGE" "/tasks/$program"
