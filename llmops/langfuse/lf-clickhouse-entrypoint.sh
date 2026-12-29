#!/bin/bash
set -euo pipefail

CLICKHOUSE_CONFIG="${CLICKHOUSE_CONFIG:-/etc/clickhouse-server/config.xml}"
ADMIN_USER="langfuse_admin"
ADMIN_PASSWORD_FILE="/tmp/lf-clickhouse-admin-password"

# Create the same data directories the image entrypoint prepares (we already
# run as the unprivileged clickhouse user, so no chown is needed).
DATA_DIR="$(clickhouse extract-from-config --config-file "$CLICKHOUSE_CONFIG" --key=path)"
TMP_DIR="$(clickhouse extract-from-config --config-file "$CLICKHOUSE_CONFIG" --key=tmp_path || true)"
USER_PATH="$(clickhouse extract-from-config --config-file "$CLICKHOUSE_CONFIG" --key=user_files_path || true)"
FORMAT_SCHEMA_PATH="$(clickhouse extract-from-config --config-file "$CLICKHOUSE_CONFIG" --key=format_schema_path || true)"
for dir in "$DATA_DIR" "$TMP_DIR" "$USER_PATH" "$FORMAT_SCHEMA_PATH"; do
    [ -n "$dir" ] || continue
    mkdir -p "$dir"
done
cd "$DATA_DIR"

# Generate a fresh random management password on every container start and
# expose it only through the environment consumed by the users.d `from_env`
# password field and inherited by local admin clients. The password is never
# passed on a command line or written to logs. /tmp/lf-clickhouse-admin-
# password (0600) is only for local operator inventory commands inside this
# container.
rm -f "$ADMIN_PASSWORD_FILE"
LF_CLICKHOUSE_ADMIN_PASSWORD="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
if [ "${#LF_CLICKHOUSE_ADMIN_PASSWORD}" != 64 ]; then
    echo "Failed to generate the ClickHouse management password." >&2
    exit 1
fi
(
    umask 077
    printf '%s' "$LF_CLICKHOUSE_ADMIN_PASSWORD" > "$ADMIN_PASSWORD_FILE"
)
chmod 600 "$ADMIN_PASSWORD_FILE"
export LF_CLICKHOUSE_ADMIN_PASSWORD

admin_client() {
    CLICKHOUSE_USER="$ADMIN_USER" CLICKHOUSE_PASSWORD="$LF_CLICKHOUSE_ADMIN_PASSWORD" \
        clickhouse-client --host 127.0.0.1 "$@"
}

CH_PID=
cleanup_temp() {
    if [ -n "${CH_PID:-}" ]; then
        kill -TERM "$CH_PID" 2>/dev/null || true
        wait "$CH_PID" 2>/dev/null || true
        CH_PID=
    fi
}
on_signal() {
    cleanup_temp
    exit "$1"
}
trap 'cleanup_temp' EXIT
trap 'on_signal 130' INT
trap 'on_signal 143' TERM
trap 'on_signal 129' HUP

# Run the idempotent initialization hook against a loopback-only temporary
# server before opening the final service, mirroring the official image's
# initdb ordering without leaking the admin password into argv.
clickhouse-server --config-file="$CLICKHOUSE_CONFIG" -- --listen_host=127.0.0.1 &
CH_PID=$!

ready=0
for _ in $(seq 1 120); do
    if admin_client --query "SELECT 1" >/dev/null 2>&1; then
        ready=1
        break
    fi
    if ! kill -0 "$CH_PID" 2>/dev/null; then
        echo "ClickHouse initialization server exited before becoming ready." >&2
        exit 1
    fi
    sleep 1
done
if [ "$ready" != 1 ]; then
    echo "ClickHouse initialization server did not become ready." >&2
    exit 1
fi

CLICKHOUSE_USER="$ADMIN_USER" CLICKHOUSE_PASSWORD="$LF_CLICKHOUSE_ADMIN_PASSWORD" \
    /bin/sh /docker-entrypoint-initdb.d/lf-clickhouse-init.sh

if ! kill -TERM "$CH_PID" 2>/dev/null; then
    echo "Could not stop the ClickHouse initialization server." >&2
    exit 1
fi
if ! wait "$CH_PID" 2>/dev/null; then
    # older servers may report a signal exit code even on a graceful stop
    :
fi
CH_PID=
trap - EXIT INT TERM HUP

exec clickhouse-server --config-file="$CLICKHOUSE_CONFIG" "$@"
