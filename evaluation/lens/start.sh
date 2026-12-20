#!/bin/sh
set -eu
umask 077
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$HERE/../.." && pwd)
: "${LLMOPS_PROJECT_NAME:?Set the target Compose project name}"
DIR=${LENS_DIR:-"$ROOT/.lens/$LLMOPS_PROJECT_NAME"}
mkdir -p "$DIR"
DIR=$(cd "$DIR" && pwd)
export LENS_LINK_ENV="$ROOT/deploy/compose/.env.lens"
export LENS_SIGN_IN_LINK=false
export LENS_IMAGE=ghcr.io/berriai/lens:0.15.0@sha256:04adc1f3595db45c53c31039778838f4f3e0f568dc80aba70bd65324c4523029
cd "$DIR"
if [ ! -f compose.yaml ]; then
    curl -fsSL https://raw.githubusercontent.com/BerriAI/lens/9acb2d0738cf490402d4c4d3476853e8fd0dc23b/deploy/lens/compose.yaml -o compose.yaml.tmp
    mv compose.yaml.tmp compose.yaml
fi
echo "eb2eb05fcf47da84a2051359eb50aea344cd96bb58ba91f9bf45bf0d30478eea  compose.yaml" | shasum -a 256 -c -
if [ ! -e "$LENS_LINK_ENV" ]; then
    secret=$(openssl rand -hex 32)
    token=$(openssl rand -hex 32)
    (set -C; printf 'LENS_GATEWAY_SECRET=%s\nLITELLM_LENS_SERVICE_TOKEN=%s\n' "$secret" "$token" > "$LENS_LINK_ENV")
fi
exec docker compose -p "${LENS_PROJECT:-$LLMOPS_PROJECT_NAME-lens}" -f compose.yaml -f "$HERE/service.yaml" up -d --wait "$@"
