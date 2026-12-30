#!/bin/sh
set -eu

: "${PGHOST:?}" "${PGUSER:?}" "${PGPASSWORD:?}" "${PGDATABASE:?}" "${LF_DB_APP_PASSWORD:?}"
export PGPASSWORD
# Pin unqualified names to system schemas, disable any database/role default
# role, and ignore read-only defaults set by the database owner, so
# application-owned objects cannot hijack this privileged session and database
# defaults cannot make initialization fail.
export PGOPTIONS="-c role=none -c search_path=pg_catalog,pg_temp -c default_transaction_read_only=off -c log_min_error_statement=panic -c statement_timeout=0 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=0 -c idle_session_timeout=0"

# Connect to the maintenance database first: the application owns the langfuse
# database and could have set database defaults (including role, read-only,
# search_path or timeouts) that block or hijack a direct connection. Clear
# those defaults before connecting to langfuse, and stop the application role
# from connecting to the maintenance databases.
ERR_FILE=$(mktemp "${TMPDIR:-/tmp}/lf-db-init.XXXXXX")
trap 'rm -f -- "$ERR_FILE"' EXIT INT TERM HUP

# The application database owner can run ALTER DATABASE ... SET role while
# initialization runs; PostgreSQL may report "tuple concurrently updated" for
# our ALTER DATABASE/ALTER ROLE statements. Retry those catalog-update races;
# the statements are idempotent. Real errors are reported immediately.
attempts=0
while :; do
    attempts=$((attempts + 1))
    rc=0
    {
        psql -X -v ON_ERROR_STOP=1 -h "$PGHOST" -U "$PGUSER" -d postgres 2>"$ERR_FILE" <<'SQL'
-- Serialize concurrent lf-db-init runs; the session ends before the lock is
-- released below, and the main migration session takes the same lock.
DO $$ BEGIN PERFORM pg_catalog.pg_advisory_lock(721148041); END $$;
ALTER DATABASE langfuse RESET ALL;
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
REVOKE CONNECT ON DATABASE template1 FROM PUBLIC;
SQL
    } || rc=$?
    [ "$rc" -eq 0 ] && break
    if [ "$attempts" -lt 100 ]; then
        case "$(cat "$ERR_FILE")" in
            *"tuple concurrently updated"*|*"could not serialize access"*)
                sleep 0.1
                continue
                ;;
        esac
    fi
    case "$(cat "$ERR_FILE")" in
        *"lock timeout"*)
            echo "Timed out waiting for the PostgreSQL initialization lock (lock_timeout=10s); another session may hold advisory lock 721148041. Retry after the lock is released." >&2
            ;;
    esac
    cat "$ERR_FILE" >&2
    exit "$rc"
done

# Create or update the least-privilege application role and transfer ownership
# of existing Langfuse objects in the public schema from the bootstrap
# administrator. The bootstrap role also owns system template databases, so a
# blanket ownership reassignment cannot be used. The password is read by psql from the
# environment and is never echoed.
attempts=0
while :; do
    attempts=$((attempts + 1))
    rc=0
    {
        psql -X -v ON_ERROR_STOP=1 -h "$PGHOST" -U "$PGUSER" -d "$PGDATABASE" 2>"$ERR_FILE" <<'SQL'
\getenv app_pw LF_DB_APP_PASSWORD
DO $$ BEGIN PERFORM pg_catalog.pg_advisory_lock(721148041); END $$;
ALTER DATABASE langfuse RESET ALL;
SELECT format('CREATE ROLE langfuse_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'app_pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'langfuse_app')
\gexec
ALTER ROLE langfuse_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'app_pw';
ALTER ROLE langfuse_app RESET ALL;
ALTER ROLE langfuse_app IN DATABASE langfuse RESET ALL;
ALTER DATABASE langfuse OWNER TO langfuse_app;
GRANT CONNECT, TEMPORARY ON DATABASE langfuse TO langfuse_app;
GRANT USAGE, CREATE ON SCHEMA public TO langfuse_app;
DO $clear_memberships$
DECLARE
  r record;
BEGIN
  FOR r IN
    SELECT pr.rolname,
           am.grantor::regrole::text AS grantor_display,
           pg_catalog.pg_get_userbyid(am.grantor) AS grantor_name
    FROM pg_catalog.pg_auth_members am
    JOIN pg_catalog.pg_roles pr ON pr.oid = am.roleid
    WHERE am.member = 'langfuse_app'::regrole
  LOOP
    -- A non-superuser grantor (for example a role that received ADMIN OPTION)
    -- can grant the same role separately; REVOKE without GRANTED BY only
    -- removes memberships granted by the bootstrap administrator.
    EXECUTE format('REVOKE %I FROM langfuse_app GRANTED BY %I', r.rolname, r.grantor_name);
  END LOOP;
  IF (SELECT count(*) FROM pg_catalog.pg_auth_members
      WHERE member = 'langfuse_app'::regrole) <> 0 THEN
    RAISE EXCEPTION 'langfuse_app still has role memberships after cleanup';
  END IF;
END;
$clear_memberships$;
DO $migrate$
DECLARE
  r record;
  admin_oid oid;
BEGIN
  SELECT oid INTO admin_oid FROM pg_roles WHERE rolname = 'langfuse';
  FOR r IN
    SELECT c.relname, c.relkind
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relowner = admin_oid
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
      AND NOT EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
      )
  LOOP
    IF r.relkind = 'S' THEN
      EXECUTE format('ALTER SEQUENCE public.%I OWNER TO langfuse_app', r.relname);
    ELSIF r.relkind = 'v' THEN
      EXECUTE format('ALTER VIEW public.%I OWNER TO langfuse_app', r.relname);
    ELSIF r.relkind = 'm' THEN
      EXECUTE format('ALTER MATERIALIZED VIEW public.%I OWNER TO langfuse_app', r.relname);
    ELSIF r.relkind = 'f' THEN
      EXECUTE format('ALTER FOREIGN TABLE public.%I OWNER TO langfuse_app', r.relname);
    ELSE
      EXECUTE format('ALTER TABLE public.%I OWNER TO langfuse_app', r.relname);
    END IF;
  END LOOP;
  FOR r IN
    SELECT p.proname, p.prokind, pg_get_function_identity_arguments(p.oid) AS args
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public' AND p.proowner = admin_oid
      AND NOT EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
      )
  LOOP
    IF r.prokind = 'p' THEN
      EXECUTE format('ALTER PROCEDURE public.%I(%s) OWNER TO langfuse_app', r.proname, r.args);
    ELSIF r.prokind = 'a' THEN
      EXECUTE format('ALTER AGGREGATE public.%I(%s) OWNER TO langfuse_app', r.proname, r.args);
    ELSE
      EXECUTE format('ALTER FUNCTION public.%I(%s) OWNER TO langfuse_app', r.proname, r.args);
    END IF;
  END LOOP;
  FOR r IN
    SELECT t.typname, t.typtype
    FROM pg_type t
    JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname = 'public' AND t.typowner = admin_oid
      AND t.typrelid = 0 AND t.typtype IN ('e', 'd', 'r', 'm')
      AND NOT EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_type'::regclass AND d.objid = t.oid AND d.deptype = 'e'
      )
  LOOP
    IF r.typtype = 'd' THEN
      EXECUTE format('ALTER DOMAIN public.%I OWNER TO langfuse_app', r.typname);
    ELSE
      EXECUTE format('ALTER TYPE public.%I OWNER TO langfuse_app', r.typname);
    END IF;
  END LOOP;
END;
$migrate$;
SQL
    } || rc=$?
    [ "$rc" -eq 0 ] && break
    if [ "$attempts" -lt 100 ]; then
        case "$(cat "$ERR_FILE")" in
            *"tuple concurrently updated"*|*"could not serialize access"*)
                sleep 0.1
                continue
                ;;
        esac
    fi
    case "$(cat "$ERR_FILE")" in
        *"lock timeout"*)
            echo "Timed out waiting for the PostgreSQL initialization lock (lock_timeout=10s); another session may hold advisory lock 721148041. Retry after the lock is released." >&2
            ;;
    esac
    cat "$ERR_FILE" >&2
    exit "$rc"
done
