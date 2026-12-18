#!/bin/sh
set -eu
if [ "${POSTGRES19_READY:-0}" != 1 ]; then
    echo "PostgreSQL 19 migration required. See docs/postgresql-19.md before enabling this database." >&2
    exit 1
fi
case "$(psql -XAt -v ON_ERROR_STOP=1 -c 'SHOW server_version_num')" in
    19[0-9][0-9][0-9][0-9]) ;;
    *) echo "Expected a PostgreSQL 19 server." >&2; exit 1 ;;
esac
: "${LITELLM_DB_PASSWORD:?Missing application database password}"
# psql quotes the value as an SQL literal; never interpolate it into SQL text.
psql --set=ON_ERROR_STOP=1 --set=app_password="$LITELLM_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE litellm LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', :'app_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'litellm')
\gexec
ALTER DATABASE litellm OWNER TO litellm;
SQL
