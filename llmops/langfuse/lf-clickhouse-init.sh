#!/bin/sh
set -eu

: "${LF_CLICKHOUSE_APP_PASSWORD:?}"
APP_USER=${LF_CLICKHOUSE_APP_USER:-langfuse_app}
APP_PW=$LF_CLICKHOUSE_APP_PASSWORD

case "$APP_USER" in
    ''|[!A-Za-z_]*|*[!A-Za-z0-9_]*) echo "Invalid ClickHouse application user name." >&2; exit 1 ;;
esac
case "$APP_PW" in
    ''|*[!A-Za-z0-9._~-]*)
        echo "LF_CLICKHOUSE_APP_PASSWORD must use URL-safe characters (letters, digits, . _ ~ -)." >&2
        exit 1
        ;;
esac

# Run by lf-clickhouse-entrypoint.sh on every ClickHouse start (fresh and
# upgraded volumes) with CLICKHOUSE_USER/CLICKHOUSE_PASSWORD set in the
# environment for the loopback-only, password-protected langfuse_admin
# management account. It creates or updates the restricted Langfuse account
# without dropping the account: dropping a user fails with
# HAVE_DEPENDENT_OBJECTS once the account owns a view created with
# DEFINER = CURRENT_USER, which would prevent both restarts and emergency
# password rotation. CREATE USER IF NOT EXISTS
# keeps existing objects intact, ALTER USER rotates the password, and
# REVOKE ALL ON *.* followed by the least-privilege GRANT resets any extra
# privileges left on the account. The password is sent over stdin in SQL,
# never in argv, and ClickHouse redacts passwords from query_log.
clickhouse-client --multiquery <<SQL
CREATE USER IF NOT EXISTS ${APP_USER} IDENTIFIED WITH sha256_password BY '${APP_PW}';
ALTER USER ${APP_USER} IDENTIFIED WITH sha256_password BY '${APP_PW}';
REVOKE ALL ON *.* FROM ${APP_USER};
GRANT SELECT, INSERT, ALTER TABLE, CREATE TABLE, CREATE VIEW, DROP TABLE, DROP VIEW ON default.* TO ${APP_USER};
GRANT SELECT ON system.parts TO ${APP_USER};
SQL
