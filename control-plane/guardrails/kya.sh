#!/bin/sh
# Disposable database and proxy share an isolated loopback network.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
ENV_FILE=${LLMOPS_ENV_FILE:-"$ROOT/deploy/compose/.env"}
. "$ROOT/llmops/scripts/images.sh"
sai_load_images "$ENV_FILE"
sai_default_notice
sai_require_dhi "$LITELLM_IMAGE" || exit 1
POSTGRES_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
export POSTGRES_PASSWORD
db=$(docker run -d --network none --user 999:999 --cap-drop ALL \
    --security-opt no-new-privileges --tmpfs /var/lib/postgresql:rw,uid=999,gid=999 \
    -e POSTGRES_PASSWORD -e POSTGRES_DB=litellm "$POSTGRES_IMAGE")
trap 'docker rm -fv "$db" >/dev/null' EXIT
trap 'exit 1' HUP INT TERM
for i in $(seq 1 45); do
    if docker exec "$db" pg_isready -q -h 127.0.0.1 -U postgres -d litellm; then break; fi
    sleep 1
done
export DATABASE_URL="postgresql://postgres:$POSTGRES_PASSWORD@127.0.0.1:5432/litellm"
LITELLM_SALT_KEY="sk-$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
export LITELLM_SALT_KEY
LLMOPS_GUARDRAILS=1 LLMOPS_LANGFUSE=0 python3 "$ROOT/llmops/scripts/catalogue.py" opc 0 |
    docker run --rm -i --network "container:$db" --user "$LITELLM_USER" --cap-drop ALL \
        --security-opt no-new-privileges --tmpfs /tmp:rw,size=256m \
        -v "$ROOT/control-plane/guardrails:/checks:ro" \
        -v "$ROOT/llmops/routing/litellm/cache_policy.py:/hooks/cache_policy.py:ro" \
        -v "$ROOT/control-plane/tasks:/tasks:ro" -v "$ROOT/trust-engine:/trust:ro" \
        -e HOME=/tmp -e PYTHONPATH=/checks:/hooks:/tasks:/trust -e LITELLM_LOCAL_MODEL_COST_MAP=True \
        -e DATABASE_URL -e LITELLM_SALT_KEY -e DISABLE_SCHEMA_UPDATE=false \
        -e L3_TEST_EVIDENCE -e LITELLM_TELEMETRY=False -e RESPONSE_CACHE_ENABLED=false \
        --entrypoint "$LITELLM_PYTHON" "$LITELLM_IMAGE" -u /checks/check.py --kya

# Resolve authenticated identities through active and revoked token records.
count=$(docker exec -i "$db" psql -XAt -v ON_ERROR_STOP=1 -U postgres -d litellm <<'SQL'
WITH bindings AS (
    SELECT token, agent_id FROM "LiteLLM_VerificationToken"
    UNION ALL
    SELECT token, agent_id FROM "LiteLLM_DeletedVerificationToken"
)
SELECT count(DISTINCT l.session_id)
FROM "LiteLLM_SpendLogs" l
JOIN bindings b ON b.token = l.api_key
LEFT JOIN "LiteLLM_AgentsTable" a ON a.agent_id = b.agent_id
WHERE l.status = 'success' AND (l.agent_id IS NULL OR l.agent_id = b.agent_id)
  AND ((a.agent_name IN ('kya-support','kya-other')
        AND l.session_id IN (a.agent_name || '-internal', a.agent_name || '-external'))
    OR (a.agent_name = 'kya-other' AND l.session_id IN ('spoof-other-internal','spoof-other-external'))
    OR (b.agent_id IS NULL AND l.session_id = 'spoof-unbound-internal'));
SQL
)
[ "$count" = 7 ] || { echo "Expected 7 Agent/trace matches, got $count" >&2; exit 1; }
echo "PASS PostgreSQL matched 4 regular and 3 spoofed traces to key bindings"
