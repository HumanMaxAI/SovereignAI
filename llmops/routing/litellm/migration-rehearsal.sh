#!/bin/sh
# Isolated LiteLLM 1.110.0 -> 1.115.1 backup, migration and rollback rehearsal.
#
# Creates only randomly suffixed containers, volumes, a network, and a
# private temporary directory, uses synthetic credentials, and removes all
# of them on exit. It never touches existing projects, volumes or images,
# never prunes, and never prints credential values.
set -eu

OLD_IMAGE=${REHEARSAL_OLD_IMAGE:-"dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6"}
NEW_IMAGE=${REHEARSAL_NEW_IMAGE:-"dhi.io/litellm:1.115.1-debian13@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc"}
PG_IMAGE=${REHEARSAL_POSTGRES_IMAGE:-"docker.io/library/postgres:19.0-trixie@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8"}
QUIET_SECONDS=${REHEARSAL_DESTRUCTIVE_QUIET_SECONDS:-180}
OBSERVE_SECONDS=${REHEARSAL_DESTRUCTIVE_OBSERVE_SECONDS:-210}

command -v docker >/dev/null || { echo "docker is required" >&2; exit 2; }
command -v curl >/dev/null || { echo "curl is required" >&2; exit 2; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 2; }
command -v openssl >/dev/null || { echo "openssl is required" >&2; exit 2; }
for image in "$OLD_IMAGE" "$NEW_IMAGE" "$PG_IMAGE"; do
    docker image inspect "$image" >/dev/null 2>&1 || {
        echo "Missing pinned image locally: $image" >&2
        echo "Pull the pinned digest first (DHI login may be required); this script does not pull." >&2
        exit 2
    }
done

SUFFIX=${REHEARSAL_SUFFIX:-$(openssl rand -hex 4)}
PREFIX="sai-mig-$SUFFIX"
NET="${PREFIX}-net"
PG_VOL="${PREFIX}-pgdata"
PG_RB_VOL="${PREFIX}-pgdata-rb"
PG_C="${PREFIX}-pg"
PG_RB_C="${PREFIX}-pg-rb"
GW_OLD="${PREFIX}-gw-old"
GW_NEW="${PREFIX}-gw-new"
GW_RB="${PREFIX}-gw-rb"
STUB_C="${PREFIX}-stub"
LABEL="sai.rehearsal=$PREFIX"

PORT=${REHEARSAL_PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')}
WORK=$(mktemp -d "${TMPDIR:-/tmp}/litellm-migration.XXXXXX")
chmod 700 "$WORK"
START=$(date +%s)

cleanup() {
    rc=$?
    trap - EXIT INT TERM
    set +e
    for name in "$GW_OLD" "$GW_NEW" "$GW_RB" "$STUB_C" "$PG_C" "$PG_RB_C"; do
        docker rm -f "$name" >/dev/null 2>&1
    done
    for volume in "$PG_VOL" "$PG_RB_VOL"; do
        docker volume rm "$volume" >/dev/null 2>&1
    done
    docker network rm "$NET" >/dev/null 2>&1
    rm -rf "$WORK"
    exit "$rc"
}
trap cleanup EXIT INT TERM

now() { date +%s; }
log() { printf '[+%4ss] %s\n' "$(( $(now) - START ))" "$*"; }
redact() {
    APP_PASS="$APP_PASS" PG_ADMIN_PASS="$PG_ADMIN_PASS" SALT="$SALT" \
    MASTER_KEY="$MASTER_KEY" VK="${VK:-}" python3 -c '
import os, sys
data = sys.stdin.read()
for key in ("APP_PASS", "PG_ADMIN_PASS", "SALT", "MASTER_KEY", "VK"):
    value = os.environ.get(key, "")
    if value:
        data = data.replace(value, "[redacted]")
sys.stdout.write(data)
'
}

PG_ADMIN_PASS=$(openssl rand -hex 24)
APP_PASS=$(openssl rand -hex 24)
SALT=$(openssl rand -hex 24)
MASTER_KEY="sk-$(openssl rand -hex 24)"
USER_ID="synthetic-user-$SUFFIX"
USER_EMAIL="synthetic-$SUFFIX@example.invalid"
TEAM_ALIAS="synthetic-team-$SUFFIX"
KEY_ALIAS="synthetic-key-$SUFFIX"

psql_q() {
    container=$1
    sql=$2
    docker exec -e PGPASSWORD="$PG_ADMIN_PASS" "$container" \
        psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U postgres -d litellm -At -c "$sql"
}

wait_pg() {
    container=$1
    i=0
    while [ "$i" -lt 90 ]; do
        if docker exec "$container" pg_isready -h 127.0.0.1 -U postgres -d litellm >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    log "PostgreSQL $container did not become ready"
    docker logs "$container" 2>&1 | tail -30 | redact >&2
    return 1
}

start_pg() {
    container=$1
    volume=$2
    alias=$3
    docker volume create --label "$LABEL" "$volume" >/dev/null
    docker run -d --name "$container" --label "$LABEL" --network "$NET" --network-alias "$alias" \
        --user 999:999 --cap-drop ALL --security-opt no-new-privileges \
        -e POSTGRES_USER=postgres -e POSTGRES_DB=litellm \
        -e POSTGRES_PASSWORD="$PG_ADMIN_PASS" \
        -e POSTGRES_HOST_AUTH_METHOD=scram-sha-256 \
        -e POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 \
        -v "$volume:/var/lib/postgresql" "$PG_IMAGE" >/dev/null
    wait_pg "$container"
    docker exec -i -e PGPASSWORD="$PG_ADMIN_PASS" "$container" \
        psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U postgres -d postgres -v app_pass="$APP_PASS" >/dev/null <<'SQL'
SELECT format('CREATE ROLE litellm LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', :'app_pass');
\gexec
ALTER DATABASE litellm OWNER TO litellm;
SQL
}

run_migrate() {
    image=$1
    db_host=$2
    logfile=$3
    docker run --rm --network "$NET" --label "$LABEL" \
        --user 65532:65532 --cap-drop ALL --security-opt no-new-privileges \
        -e DATABASE_URL="postgresql://litellm:${APP_PASS}@${db_host}:5432/litellm" \
        -e LITELLM_SALT_KEY="$SALT" \
        -e LITELLM_LOCAL_MODEL_COST_MAP=True \
        -e LITELLM_TELEMETRY=False \
        -e DO_NOT_TRACK=1 \
        -e DISABLE_SCHEMA_UPDATE=false \
        --entrypoint /usr/bin/litellm "$image" --skip_server_startup >"$logfile" 2>&1
}

start_gateway() {
    image=$1
    container=$2
    db_host=$3
    shift 3
    docker run -d --name "$container" --label "$LABEL" --network "$NET" \
        --user 65532:65532 --cap-drop ALL --security-opt no-new-privileges \
        -p "127.0.0.1:${PORT}:4000" \
        -e DATABASE_URL="postgresql://litellm:${APP_PASS}@${db_host}:5432/litellm" \
        -e LITELLM_SALT_KEY="$SALT" \
        -e LITELLM_MASTER_KEY="$MASTER_KEY" \
        -e DISABLE_SCHEMA_UPDATE=true \
        -e LITELLM_LOCAL_MODEL_COST_MAP=True \
        -e LITELLM_TELEMETRY=False \
        -e DO_NOT_TRACK=1 \
        "$@" \
        -v "$WORK/config.yaml:/etc/sovereignai/litellm.yaml:ro" \
        "$image" --config /etc/sovereignai/litellm.yaml --host 0.0.0.0 --port 4000 >/dev/null
}

wait_gateway() {
    container=$1
    i=0
    while [ "$i" -lt 90 ]; do
        if [ "$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null)" != "true" ]; then
            log "gateway $container exited"
            docker logs "$container" 2>&1 | tail -60 | redact >&2
            return 1
        fi
        code=$(curl -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/health/readiness" 2>/dev/null || true)
        if [ "$code" = "200" ]; then
            return 0
        fi
        sleep 2
        i=$((i + 1))
    done
    log "gateway $container did not become ready"
    docker logs "$container" 2>&1 | tail -60 | redact >&2
    return 1
}

api_get() {
    path=$1
    token=$2
    out=$3
    code=$(curl -sS -o "$out" -w '%{http_code}' -H "Authorization: Bearer $token" "http://127.0.0.1:${PORT}${path}")
    if [ "$code" != "200" ]; then
        log "GET $path failed with HTTP $code"
        redact < "$out" >&2
        echo >&2
        return 1
    fi
}

api_post() {
    path=$1
    token=$2
    body=$3
    out=$4
    code=$(curl -sS -o "$out" -w '%{http_code}' -X POST \
        -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
        --data-binary @"$body" "http://127.0.0.1:${PORT}${path}")
    if [ "$code" != "200" ]; then
        log "POST $path failed with HTTP $code"
        redact < "$out" >&2
        echo >&2
        return 1
    fi
}

json_field() {
    python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
print(data.get(sys.argv[2], ""))
' "$1" "$2"
}

check_completion() {
    response=$1
    python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
content = data["choices"][0]["message"]["content"]
usage = data.get("usage", {})
if content != "synthetic-ok":
    raise SystemExit("unexpected completion content: " + repr(content))
print("completion_ok tokens=%s/%s" % (usage.get("prompt_tokens"), usage.get("completion_tokens")))
' "$response"
}

check_models() {
    response=$1
    python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
ids = [entry.get("id") for entry in data.get("data", [])]
if "synthetic-chat" not in ids:
    raise SystemExit("synthetic-chat missing from /v1/models: " + repr(ids))
print("models_ok count=%d" % len(ids))
' "$response"
}

snapshot() {
    container=$1
    out=$2
    {
        echo "schema_tables=$(psql_q "$container" "SELECT string_agg(table_name, ',' ORDER BY table_name) FROM information_schema.tables WHERE table_schema='public'")"
        echo "prisma_migrations=$(psql_q "$container" "SELECT count(*) FROM \"_prisma_migrations\"")"
        echo "prisma_finished=$(psql_q "$container" "SELECT count(*) FROM \"_prisma_migrations\" WHERE finished_at IS NOT NULL")"
        echo "core_columns=$(psql_q "$container" "SELECT string_agg(table_name || '.' || column_name, ',' ORDER BY table_name, column_name) FROM information_schema.columns WHERE table_schema='public' AND table_name IN ('LiteLLM_UserTable','LiteLLM_VerificationToken','LiteLLM_TeamTable','LiteLLM_SpendLogs','LiteLLM_DailyTeamSpend','LiteLLM_DailyUserSpend')")"
        echo "users=$(psql_q "$container" "SELECT count(*) FROM \"LiteLLM_UserTable\"")"
        echo "user_row=$(psql_q "$container" "SELECT user_id || '|' || coalesce(user_email,'') || '|' || user_role FROM \"LiteLLM_UserTable\" WHERE user_id='$USER_ID'")"
        echo "teams=$(psql_q "$container" "SELECT count(*) FROM \"LiteLLM_TeamTable\"")"
        echo "team_row=$(psql_q "$container" "SELECT team_id || '|' || coalesce(team_alias,'') FROM \"LiteLLM_TeamTable\" WHERE team_id='$TEAM_ID'")"
        echo "verification_tokens=$(psql_q "$container" "SELECT count(*) FROM \"LiteLLM_VerificationToken\"")"
        echo "key_row=$(psql_q "$container" "SELECT coalesce(key_alias,'') || '|' || coalesce(user_id,'') || '|' || coalesce(team_id,'') FROM \"LiteLLM_VerificationToken\" WHERE key_alias='$KEY_ALIAS'")"
        echo "spend_logs=$(psql_q "$container" "SELECT count(*) || '|' || coalesce(sum(prompt_tokens),0) || '|' || coalesce(sum(completion_tokens),0) || '|' || coalesce(round(sum(spend)::numeric,6),0) FROM \"LiteLLM_SpendLogs\"")"
        echo "daily_team_spend=$(psql_q "$container" "SELECT count(*) || '|' || coalesce(round(sum(spend)::numeric,6),0) FROM \"LiteLLM_DailyTeamSpend\"")"
        echo "daily_user_spend=$(psql_q "$container" "SELECT count(*) FROM \"LiteLLM_DailyUserSpend\"")"
        echo "daily_team_spend_indexes=$(psql_q "$container" "SELECT coalesce(string_agg(indexname, ',' ORDER BY indexname),'') FROM pg_indexes WHERE schemaname='public' AND tablename='LiteLLM_DailyTeamSpend'")"
        if [ "$(psql_q "$container" "SELECT to_regclass('public.\"LiteLLM_DestructiveMigration\"') IS NOT NULL")" = "t" ]; then
            echo "destructive_migration_rows=$(psql_q "$container" "SELECT count(*) FROM \"LiteLLM_DestructiveMigration\"")"
        else
            echo "destructive_migration_rows=absent"
        fi
    } > "$out"
}

wait_spend() {
    container=$1
    target=$2
    i=0
    while [ "$i" -lt 45 ]; do
        count=$(psql_q "$container" "SELECT count(*) FROM \"LiteLLM_SpendLogs\"")
        if [ "$count" -ge "$target" ]; then
            return 0
        fi
        sleep 2
        i=$((i + 1))
    done
    return 1
}

cat > "$WORK/stub.py" <<'PY'
import json
import itertools
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


_counter = itertools.count(1)
_counter_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"object": "list", "data": [{"id": "synthetic-chat", "object": "model", "created": 0, "owned_by": "synthetic"}]})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        with _counter_lock:
            request_id = "chatcmpl-synthetic-%d" % next(_counter)
        self._send({
            "id": request_id,
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-4o-mini",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "synthetic-ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        })


ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
PY
cat > "$WORK/config.yaml" <<'YAML'
model_list:
  - model_name: synthetic-chat
    litellm_params:
      model: openai/gpt-4o-mini
      api_base: http://stub:8080/v1
      api_key: synthetic-stub-key
general_settings:
  database_url: os.environ/DATABASE_URL
  master_key: os.environ/LITELLM_MASTER_KEY
  store_prompts_in_spend_logs: false
litellm_settings:
  telemetry: false
  set_verbose: false
  turn_off_message_logging: true
YAML
chmod 644 "$WORK/stub.py" "$WORK/config.yaml"

cat > "$WORK/chat.json" <<'JSON'
{"model":"synthetic-chat","messages":[{"role":"user","content":"synthetic migration rehearsal ping"}],"max_tokens":16}
JSON

log "rehearsal prefix=$PREFIX port=$PORT quiet_seconds=$QUIET_SECONDS observe_seconds=$OBSERVE_SECONDS"
docker network create --label "$LABEL" "$NET" >/dev/null
docker run -d --name "$STUB_C" --label "$LABEL" --network "$NET" --network-alias stub \
    --user 65532:65532 --cap-drop ALL --security-opt no-new-privileges \
    --read-only --tmpfs /tmp \
    --entrypoint /opt/litellm/bin/python -v "$WORK/stub.py:/stub.py:ro" \
    "$OLD_IMAGE" -I -B -u /stub.py >/dev/null
log "stub started"

T_PHASE=$(now)
start_pg "$PG_C" "$PG_VOL" pg
log "old PostgreSQL ready in $(( $(now) - T_PHASE ))s (19.0-trixie pinned digest)"

T_PHASE=$(now)
run_migrate "$OLD_IMAGE" pg "$WORK/old-migrate.log"
log "1.110.0 migration job exit=0 in $(( $(now) - T_PHASE ))s"

T_PHASE=$(now)
start_gateway "$OLD_IMAGE" "$GW_OLD" pg
wait_gateway "$GW_OLD"
log "1.110.0 gateway ready in $(( $(now) - T_PHASE ))s"

cat > "$WORK/user.json" <<JSON
{"user_id":"$USER_ID","user_email":"$USER_EMAIL","user_alias":"synthetic-user","user_role":"internal_user","models":["synthetic-chat"],"max_budget":100}
JSON
cat > "$WORK/team.json" <<JSON
{"team_alias":"$TEAM_ALIAS","models":["synthetic-chat"],"max_budget":100}
JSON
api_post /user/new "$MASTER_KEY" "$WORK/user.json" "$WORK/user-new.json"
api_post /team/new "$MASTER_KEY" "$WORK/team.json" "$WORK/team-new.json"
TEAM_ID=$(json_field "$WORK/team-new.json" "team_id")
[ -n "$TEAM_ID" ] || { log "team_id missing in /team/new response"; exit 1; }
cat > "$WORK/key.json" <<JSON
{"models":["synthetic-chat"],"user_id":"$USER_ID","team_id":"$TEAM_ID","key_alias":"$KEY_ALIAS","duration":"1d","max_budget":100}
JSON
api_post /key/generate "$MASTER_KEY" "$WORK/key.json" "$WORK/key-new.json"
VK=$(json_field "$WORK/key-new.json" "key")
[ -n "$VK" ] || { log "key missing in /key/generate response"; exit 1; }
log "synthetic user, team and virtual key created via admin API (key value suppressed)"

api_get /v1/models "$VK" "$WORK/old-models.json"
check_models "$WORK/old-models.json"
for i in 1 2 3; do
    api_post /v1/chat/completions "$VK" "$WORK/chat.json" "$WORK/old-chat-$i.json"
    check_completion "$WORK/old-chat-$i.json" >/dev/null
done
log "1.110.0 virtual-key /v1/models and 3 completions succeeded through the local stub"

if ! wait_spend "$PG_C" 3; then
    log "spend logs did not flush in time"
    exit 1
fi
T_PHASE=$(now)
i=0
while [ "$i" -lt 15 ]; do
    if [ "$(psql_q "$PG_C" "SELECT count(*) FROM \"LiteLLM_DailyTeamSpend\"")" -ge 1 ]; then
        break
    fi
    sleep 2
    i=$((i + 1))
done
snapshot "$PG_C" "$WORK/before.snapshot"
BEFORE_SPEND=$(psql_q "$PG_C" "SELECT count(*) FROM \"LiteLLM_SpendLogs\"")
log "pre-upgrade snapshot written (spend_logs=$BEFORE_SPEND, daily_team_spend=$(psql_q "$PG_C" "SELECT count(*) FROM \"LiteLLM_DailyTeamSpend\""))"
sed 's/^/  before: /' "$WORK/before.snapshot"

T_PHASE=$(now)
docker exec -e PGPASSWORD="$PG_ADMIN_PASS" "$PG_C" \
    pg_dump -h 127.0.0.1 -U postgres -d litellm -Fc > "$WORK/pre-upgrade.dump"
chmod 600 "$WORK/pre-upgrade.dump"
BACKUP_BYTES=$(wc -c < "$WORK/pre-upgrade.dump" | tr -d ' ')
BACKUP_SHA=$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$WORK/pre-upgrade.dump")
BACKUP_ENTRIES=$(docker exec -i "$PG_C" pg_restore -l < "$WORK/pre-upgrade.dump" | grep -vc '^;' || true)
log "pg_dump -Fc backup complete in $(( $(now) - T_PHASE ))s bytes=$BACKUP_BYTES sha256=$BACKUP_SHA toc_entries=$BACKUP_ENTRIES"

docker stop -t 30 "$GW_OLD" >/dev/null
docker rm "$GW_OLD" >/dev/null
log "old gateway stopped"

T_PHASE=$(now)
if ! run_migrate "$NEW_IMAGE" pg "$WORK/new-migrate.log"; then
    log "1.115.1 migration job failed"
    redact < "$WORK/new-migrate.log" | tail -60 >&2
    exit 1
fi
log "1.115.1 migration job exit=0 in $(( $(now) - T_PHASE ))s"
snapshot "$PG_C" "$WORK/after-migrate.snapshot"
log "snapshot diff after 1.115.1 migration:"
if diff -u "$WORK/before.snapshot" "$WORK/after-migrate.snapshot" > "$WORK/migrate.diff"; then
    log "  (no differences)"
else
    sed 's/^/  /' "$WORK/migrate.diff"
fi
python3 - "$WORK/before.snapshot" "$WORK/after-migrate.snapshot" <<'PY'
import sys


def load(path):
    values = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            key, _, value = line.rstrip("\n").partition("=")
            values[key] = value
    return values


before = load(sys.argv[1])
after = load(sys.argv[2])
before_tables = set(filter(None, before["schema_tables"].split(",")))
after_tables = set(filter(None, after["schema_tables"].split(",")))
removed_tables = sorted(before_tables - after_tables)
added_tables = sorted(after_tables - before_tables)
before_columns = set(filter(None, before["core_columns"].split(",")))
after_columns = set(filter(None, after["core_columns"].split(",")))
removed_columns = sorted(before_columns - after_columns)
added_columns = sorted(after_columns - before_columns)
ignored = {"schema_tables", "core_columns", "prisma_migrations", "prisma_finished", "destructive_migration_rows"}
changed_data = [key for key in sorted(before) if key not in ignored and before.get(key) != after.get(key)]
print("  table_delta added=%d removed=%d" % (len(added_tables), len(removed_tables)))
print("  core_column_delta added=%d removed=%d" % (len(added_columns), len(removed_columns)))
print("  prisma_migrations: %s -> %s (finished: %s -> %s)" % (
    before["prisma_migrations"], after["prisma_migrations"], before["prisma_finished"], after["prisma_finished"]))
if removed_tables or removed_columns or changed_data:
    print("  unexpected data/schema loss: removed_tables=%r removed_columns=%r changed_data=%r" % (
        removed_tables, removed_columns, changed_data))
    sys.exit(1)
PY

T_PHASE=$(now)
start_gateway "$NEW_IMAGE" "$GW_NEW" pg \
    -e LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true \
    -e LITELLM_DESTRUCTIVE_MIGRATION_QUIET_SECONDS="$QUIET_SECONDS"
wait_gateway "$GW_NEW"
NEW_GW_READY=$(now)
log "1.115.1 gateway ready in $(( NEW_GW_READY - T_PHASE ))s with LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true"

api_get "/user/info?user_id=$USER_ID" "$MASTER_KEY" "$WORK/new-user-info.json"
python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
info = data.get("user_info", data)
if info.get("user_email") != sys.argv[2]:
    raise SystemExit("user email mismatch after migration")
print("admin_auth_ok user_email_preserved")
' "$WORK/new-user-info.json" "$USER_EMAIL"
api_get /v1/models "$VK" "$WORK/new-models.json"
check_models "$WORK/new-models.json"
api_post /v1/chat/completions "$VK" "$WORK/chat.json" "$WORK/new-chat.json"
check_completion "$WORK/new-chat.json"
if ! wait_spend "$PG_C" "$((BEFORE_SPEND + 1))"; then
    log "post-upgrade spend log did not flush"
    exit 1
fi
snapshot "$PG_C" "$WORK/after-new-verify.snapshot"
log "snapshot diff after 1.115.1 auth and completion verification (expected new usage row):"
if diff -u "$WORK/before.snapshot" "$WORK/after-new-verify.snapshot" > "$WORK/new-verify.diff"; then
    log "  (no differences)"
else
    sed 's/^/  /' "$WORK/new-verify.diff"
fi

inproc=$(docker exec "$GW_NEW" /opt/litellm/bin/python -I -B -c \
    'from litellm.proxy.db.destructive_migrations import destructive_migrations_enabled; print(destructive_migrations_enabled())' 2>/dev/null || true)
log "in-process destructive_migrations_enabled() with gateway env: $inproc"
INDEXES_BEFORE_OBSERVE=$(psql_q "$PG_C" "SELECT coalesce(string_agg(indexname, ',' ORDER BY indexname),'') FROM pg_indexes WHERE schemaname='public' AND tablename='LiteLLM_DailyTeamSpend'")

if [ "$OBSERVE_SECONDS" -gt 0 ]; then
    log "observing 1.115.1 gateway for ${OBSERVE_SECONDS}s (quiet window set to ${QUIET_SECONDS}s, minimum allowed 180s)"
    sleep "$OBSERVE_SECONDS"
fi
HB=$(psql_q "$PG_C" "SELECT count(*) || '|' || coalesce(max(newest_migration),'') FROM \"LiteLLM_ProxyWorkerHeartbeat\" WHERE last_heartbeat_at > NOW() - interval '5 minutes'")
HB_ROWS=${HB%%|*}
HB_NEWEST=${HB#*|}
DESTRUCTIVE_ROWS=$(psql_q "$PG_C" "SELECT count(*) FROM \"LiteLLM_DestructiveMigration\"")
DESTRUCTIVE_LOG_HITS=$(docker logs "$GW_NEW" 2>&1 | grep -c -E 'Applied destructive migration|Destructive migration' || true)
INDEXES=$(psql_q "$PG_C" "SELECT coalesce(string_agg(indexname, ',' ORDER BY indexname),'') FROM pg_indexes WHERE schemaname='public' AND tablename='LiteLLM_DailyTeamSpend'")
log "after observation: live_heartbeat_rows|newest_migration=$HB"
log "after observation: LiteLLM_DestructiveMigration rows=$DESTRUCTIVE_ROWS log_hits=$DESTRUCTIVE_LOG_HITS"
log "after observation: LiteLLM_DailyTeamSpend indexes=$INDEXES"
if [ "$HB_ROWS" -lt 1 ] || [ -z "$HB_NEWEST" ]; then
    log "heartbeat job did not report a newest migration during observation"
    exit 1
fi
if [ "$DESTRUCTIVE_ROWS" != "0" ] || [ "$DESTRUCTIVE_LOG_HITS" != "0" ]; then
    log "destructive migration ran despite LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true"
    exit 1
fi
if [ "$INDEXES" != "$INDEXES_BEFORE_OBSERVE" ]; then
    log "LiteLLM_DailyTeamSpend indexes changed during observation"
    exit 1
fi
log "after observation: daily team spend indexes unchanged; destructive migration did not run"

T_PHASE=$(now)
docker stop -t 30 "$GW_NEW" >/dev/null
docker rm "$GW_NEW" >/dev/null
log "new gateway stopped; starting fresh rollback PostgreSQL"
start_pg "$PG_RB_C" "$PG_RB_VOL" pg-rb
docker exec -i -e PGPASSWORD="$PG_ADMIN_PASS" "$PG_RB_C" \
    pg_restore -h 127.0.0.1 -U postgres --role=litellm --no-owner --no-privileges \
    --exit-on-error --single-transaction -d litellm < "$WORK/pre-upgrade.dump"
log "backup restored into fresh PostgreSQL volume in $(( $(now) - T_PHASE ))s"
snapshot "$PG_RB_C" "$WORK/restored.snapshot"
if diff -u "$WORK/before.snapshot" "$WORK/restored.snapshot"; then
    log "restored PostgreSQL snapshot matches pre-upgrade snapshot exactly"
else
    log "restored PostgreSQL snapshot differs from pre-upgrade snapshot"
    exit 1
fi

T_PHASE=$(now)
start_gateway "$OLD_IMAGE" "$GW_RB" pg-rb
wait_gateway "$GW_RB"
log "1.110.0 gateway on restored database ready in $(( $(now) - T_PHASE ))s"
api_get "/user/info?user_id=$USER_ID" "$MASTER_KEY" "$WORK/rb-user-info.json"
python3 -c '
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
info = data.get("user_info", data)
if info.get("user_email") != sys.argv[2]:
    raise SystemExit("user email mismatch after rollback")
print("rollback_admin_auth_ok user_email_preserved")
' "$WORK/rb-user-info.json" "$USER_EMAIL"
api_get /v1/models "$VK" "$WORK/rb-models.json"
check_models "$WORK/rb-models.json"
api_post /v1/chat/completions "$VK" "$WORK/chat.json" "$WORK/rb-chat.json"
check_completion "$WORK/rb-chat.json"
log "rollback: existing virtual key and master key work against restored 1.110.0 schema"
log "rehearsal complete in $(( $(now) - START ))s"
