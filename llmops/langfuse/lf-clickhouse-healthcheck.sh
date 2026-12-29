#!/bin/sh
set -eu

: "${LF_CLICKHOUSE_APP_USER:=langfuse_app}"
: "${LF_CLICKHOUSE_APP_PASSWORD:?}"

# Use the restricted application account for the health check and pass the
# password through clickhouse-client's environment support, not argv.
export CLICKHOUSE_USER="$LF_CLICKHOUSE_APP_USER"
export CLICKHOUSE_PASSWORD="$LF_CLICKHOUSE_APP_PASSWORD"
exec clickhouse-client --host 127.0.0.1 --query "SELECT 1"
