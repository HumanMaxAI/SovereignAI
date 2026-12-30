#!/bin/sh
set -eu
cd "$(dirname "$0")"
npm run build
unset L3_REGISTRY_DSN L3_REGISTRY_PROJECT L3_MCP_KEY L3_LF_PUBLIC_KEY L3_LF_SECRET_KEY L3_PROJECT L3_CONTROL_PORT
L3_VOLUME="l3-console-test-$(python3 -c 'import uuid;print(uuid.uuid4().hex)')"
L3_ADMIN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
export L3_ADMIN L3_VOLUME L3_PORT=18093
cleanup() {
    sh ../tasks/run.sh l3-stop
    docker volume rm "$L3_VOLUME" >/dev/null
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
sh ../tasks/run.sh l3-serve
node test.mjs
