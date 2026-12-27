# LiteLLM 1.110.0 → 1.115.1 migration and rollback runbook

This DHI-specific runbook covers the PostgreSQL-backed LiteLLM gateway upgrade
from `dhi.io/litellm:1.110.0-debian13` to `dhi.io/litellm:1.115.1-debian13`.
The default deployment uses the official `docker.io/litellm/litellm:v1.115.1`
image; select DHI with `SOVEREIGNAI_IMAGES=dhi` when following these DHI steps.
It records the source check for the automatic destructive-migration switch,
the manual backup/migration/rollback procedure, the isolated rehearsal script,
and the 2026-12-26 rehearsal results.

## Scope and safety rules

- Every upgrade requires a verified logical backup before the gateway stops
  writing, and rollback **must restore that backup**. Never point the 1.110.0
  gateway at the already migrated 1.110.0 database/volume.
- Serving gateway containers set both `DISABLE_SCHEMA_UPDATE=true` and
  `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true` (the latter is added in
  `deploy/compose/compose.yaml` and asserted by `tests/test_llmops.py`).
  The one-shot `litellm-migrate` job keeps `DISABLE_SCHEMA_UPDATE=false` and
  runs the explicit Prisma migration before the new gateway starts.
- Keep `LITELLM_SALT_KEY` identical across backup, migration, and rollback.
  Changing it can make encrypted gateway data unreadable. Keep it with the
  backup credentials, never in the dump or logs.
- Use an isolated Compose project name, private environment file, loopback
  port, and project-owned volumes for rehearsals. Do not touch another
  installation's containers, volumes, network, or host port, do not run
  `docker system prune`, and remove only resources you created.
- Never print or commit credential values. Rehearsals use synthetic keys and
  users only. Do not change Docker registry logins as part of a rehearsal.

## Pinned images and prerequisites

| Role | Pinned reference |
| --- | --- |
| Old gateway | `dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6` |
| New gateway | `dhi.io/litellm:1.115.1-debian13@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc` |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8` |

The `1.110.0-debian13` tag drifted after the baseline was recorded; always pull
the old index digest instead of the tag. The rehearsal needs Docker with the
Compose CLI, `curl`, `python3`, and `openssl`, plus enough disk space for both
LiteLLM images and several copies of the database (PostgreSQL dump work is
small; budget for image layers and the temporary volumes). DHI image pulls
require the operator's existing login; the rehearsal script does not pull or
change registry credentials and fails early if the pinned images are missing.
This repository still pins PostgreSQL 19.0-trixie; changing PostgreSQL major
version is a separate export/import procedure (`docs/postgresql-19.md`).

## Source verification for `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS`

The following was read directly from the pinned LiteLLM images (read-only
`/opt/litellm/bin/python` inside `docker run --rm --network none --read-only`):

- `litellm/proxy/db/destructive_migrations.py:45` defines
  `DEFAULT_QUIET_SECONDS = 3600`.
- `destructive_migrations.py:115-117`: `quiet_seconds()` reads
  `LITELLM_DESTRUCTIVE_MIGRATION_QUIET_SECONDS` (default 3600) and clamps it to
  at least `PROXY_WORKER_LIVENESS_WINDOW_SECONDS` (180 seconds, from
  `proxy_worker_heartbeat.py`).
- `destructive_migrations.py:120-121`:

  ```python
  def destructive_migrations_enabled() -> bool:
      return os.getenv("LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS", "").lower() not in ("1", "true")
  ```

  The default (unset or any other value) is enabled. `1` or `true` in any case
  disables it.
- `destructive_migrations.py:176-194`: `tick()` returns immediately when
  `destructive_migrations_enabled()` is false. Otherwise it waits for the
  quiet-window census, takes the advisory lock, applies each unapplied SQL file
  from `litellm_proxy_extras/destructive_migrations`, and records its name in
  `LiteLLM_DestructiveMigration`.
- `litellm/proxy/proxy_server.py:11708-11724`: on startup the proxy beats the
  worker heartbeat and calls `destructive_migration_runner.tick(prisma_client)`
  immediately, then registers `beat_then_migrate` on an interval of
  `PROXY_WORKER_HEARTBEAT_INTERVAL_SECONDS` (60 seconds), calling
  `tick(prisma_client)` on every beat.
- `DISABLE_SCHEMA_UPDATE` is only read by `should_update_prisma_schema()` in
  `prisma_client.py:1399-1423` to gate Prisma schema updates. It does not gate
  the destructive-migration runner; setting only `DISABLE_SCHEMA_UPDATE=true`
  still leaves the destructive-migration tick enabled after the quiet window.
- LiteLLM 1.115.1 ships one destructive SQL file,
  `litellm_proxy_extras/destructive_migrations/20261210013000_restore_daily_team_spend_key.sql`.
  If `LiteLLM_DailyTeamSpend_dimensions_key` exists it locks the table,
  deduplicates/splits rows, drops that index, and ensures the unique index
  `LiteLLM_DailyTeamSpend_team_id_date_api_key_model_custom_ll_key`. The
  1.110.0 image has neither `destructive_migrations.py` nor that environment
  variable. Prisma migration directories increase from 233 (1.110.0) to 286
  (1.115.1), plus the single destructive SQL file (287 migration names in
  total when counting `newest_migration.py`).
- Related variable: `LITELLM_DESTRUCTIVE_MIGRATION_QUIET_SECONDS` only shortens
  or lengthens the wait and cannot disable execution. Production leaves it at
  the default 3600 and relies on
  `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true`.

The Compose render test `test_database_is_private_and_migrations_gate_gateway_startup`
locks the gateway environment in both `opc` and `enterprise` profiles.

## Production upgrade procedure

1. Record the current commit, image digest, and database size. Announce a
   maintenance window; stop application traffic to the gateway. Do not use
   `down --volumes`.
2. Back up the database while PostgreSQL is running and the gateway is
   stopped. Using the existing project (`opc` or `enterprise`):

   ```sh
   mkdir -p backups
   ./llmops/stack.sh opc stop litellm
   ./llmops/stack.sh opc up -d --wait postgres
   ./llmops/stack.sh opc backup backups/litellm-before-1.115.1.dump
   ./llmops/stack.sh opc restore-check backups/litellm-before-1.115.1.dump
   ```

   Record the dump size, SHA-256, and successful archive catalog check. Store a
   copy off the host together with the private environment file and stable
   `LITELLM_SALT_KEY`. Never restore over a running live database.
3. Update `DHI_LITELLM_IMAGE` (and the official `OFFICIAL_LITELLM_IMAGE` when
   updating the default set) in `deploy/compose/images.lock.env` to the pinned new
   digest (already done by the image-update change) and ensure the Compose
   change from this task (`LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS: "true"` on
   the `litellm` service) is present. Confirm with `docker compose config` or
   the render test that the serving gateway has the flag and the migrate job
   has `DISABLE_SCHEMA_UPDATE=false`.
4. Run the explicit migration job with the new image:

   ```sh
   ./llmops/stack.sh opc run --rm litellm-migrate
   ```

   Stop on a non-zero exit or migration error. Do not start the serving gateway
   before the migration job exits successfully.
5. Start the new gateway and verify:

   ```sh
   ./llmops/stack.sh opc up -d --wait --wait-timeout 180
   ./llmops/stack.sh opc smoke
   ```

   Also probe `/health/readiness` without a key, authenticated admin endpoints
   with the master key, and an existing virtual key for `/v1/models` and a
   completion. Compare counts and rows for user, team, verification token,
   spend log, and daily spend tables against the pre-upgrade snapshot. Confirm
   `_prisma_migrations` increased as expected, `LiteLLM_DestructiveMigration`
   has zero rows, no existing table or key column disappeared, and gateway logs
   contain no destructive-migration application message. Keep the gateway on
   trusted networks and confirm the gateway environment contains
   `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true` before serving.

## Rollback procedure (restore the backup)

Rollback is a database restore, not an image swap against the migrated volume.

1. Stop the new gateway so no writer touches the migrated database:

   ```sh
   ./llmops/stack.sh opc stop litellm
   ```

   Preserve the migrated volume/database offline for investigation; do not let
   the old image open it.
2. Provision a **fresh** PostgreSQL 19 cluster/database owned by a newly
   created `litellm` role (same non-superuser attributes as
   `llmops/routing/litellm/postgres-init.sh`: `LOGIN NOSUPERUSER NOCREATEDB
   NOCREATEROLE`). `pg_dump` contains one database, not cluster-wide roles; the
   role must exist before restore.
3. Restore the verified archive into the fresh database:

   ```sh
   pg_restore --role=litellm --no-owner --no-privileges --exit-on-error \
     --single-transaction -d litellm < backups/litellm-before-1.115.1.dump
   ```

   Run `psql -c 'ANALYZE'`, then run the restore check and compare table list,
   core columns, migration count, user/team/key rows, and spend counts with the
   pre-upgrade snapshot. For a separate rehearsal project, use that project's
   isolated PostgreSQL container/volume and connection details instead of the
   production live database.
4. Start the old 1.110.0 gateway (pinned digest) against the restored database
   only, with `DISABLE_SCHEMA_UPDATE=true` and the original
   `LITELLM_MASTER_KEY`/`LITELLM_SALT_KEY`. Verify readiness, admin auth,
   existing virtual-key `/v1/models` auth, and one local completion. Keep the
   old gateway isolated and loopback-only; do not expose it publicly.
5. Remove the temporary rollback cluster and migrated copy only after the
   recovery window closes. Never prune unrelated Docker resources.

## Rehearsal script

`llmops/routing/litellm/migration-rehearsal.sh` automates the isolated
rehearsal end to end using a random suffix, self-owned network/volumes/
containers, synthetic credentials, a local OpenAI-compatible stub, and a
cleanup trap that removes only resources created by that run.

```sh
# Pre-pull the three pinned images first (DHI login may be needed; the script does not pull).
REHEARSAL_SUFFIX=$(openssl rand -hex 4) \
  sh llmops/routing/litellm/migration-rehearsal.sh
```

Optional environment overrides: `REHEARSAL_PORT` (defaults to an unused
loopback port), `REHEARSAL_DESTRUCTIVE_QUIET_SECONDS` (default 180 for
observation), `REHEARSAL_DESTRUCTIVE_OBSERVE_SECONDS` (default 210; set 0 to
skip the wait), and the three image-reference variables. The script:

1. Starts PostgreSQL 19.0-trixie on an owned volume, creates the non-superuser
   `litellm` role and database owner, runs the 1.110.0 migration job, and
   starts the 1.110.0 gateway.
2. Creates a synthetic user, team, and virtual key through the LiteLLM admin
   API, then makes three completions through the local stub to create spend
   logs and daily team spend rows. Credential values never appear in output.
3. Writes a pre-upgrade snapshot, runs `pg_dump -Fc` to a private temporary
   file, records size/SHA-256/TOC entries, and stops the old gateway.
4. Runs the 1.115.1 migration job, compares the pre-upgrade and migrated
   snapshots (no removed tables/core columns, no changed user/team/key/spend
   data), starts 1.115.1 with
   `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true`, verifies admin/virtual-key
   auth and a completion, and observes the gateway past the shortened quiet
   window. It confirms `LiteLLM_DestructiveMigration` stays empty, logs have
   no destructive-migration application, and daily team spend indexes do not
   change.
5. Stops the new gateway, starts a second fresh PostgreSQL volume, restores
   the dump with `pg_restore --role=litellm --no-owner --no-privileges
   --exit-on-error --single-transaction`, verifies the restored snapshot
   equals the pre-upgrade snapshot, starts the old 1.110.0 gateway on the
   restored database, and rechecks admin and existing-virtual-key auth.

## Rollback risks and old-version advisories

- Staying on or rolling back to LiteLLM 1.110.0 reintroduces critical
  advisories fixed in 1.115.1, including `GHSA-pr9m-xfj5-j534` (unauthenticated
  administrator access) and `GHSA-6g5v-v6mm-qqfv` (any virtual key can read
  gateway credentials), plus high `GHSA-w3rf-r5cc-8jcg` (virtual key to admin
  and container command execution). Trivy image counts do not include these
  GitHub advisories. Use rollback only as a short-lived recovery step, keep the
  old gateway isolated, and plan a re-upgrade quickly.
- The old `1.110.0-debian13` tag has drifted; use only the recorded digest
  `sha256:8bdd746e…`.
- Restoring a backup discards all writes made after the backup. Archive and
  restore only the `litellm` database; cluster roles are not in the dump.
  A different `LITELLM_SALT_KEY` can make encrypted records unreadable.
- Do not point old binaries at the migrated schema; missing/extra tables and
  columns or newer migration records can break it. Do not reuse a migrated
  database volume for rollback.
- This runbook does not change the image vulnerability baselines; see
  `deploy/compose/IMAGES.md` for unfixed package findings and signature and
  provenance details.

## 2026-12-26 rehearsal results

**Environment and versions.** Rehearsal ran in an isolated `sai-mig-456d6765`
project/network/volume/container set on linux/arm64 with Docker 29.10.2 and
Compose v5.8.1, using synthetic credentials (not printed). Images were the
three pinned digests in the table above. Both old and new LiteLLM pulls were
already present and verified by digest; no Docker login was changed.

**Flow and measured results.**

- Old 1.110.0 PostgreSQL 19.0-trixie became ready in 3s; old
  migration job exited 0 in 16s (233 Prisma migration directories,
  `_prisma_migrations` rows 233 all finished); old 1.110.0 gateway became
  ready in 17s.
- Synthetic data created through the admin API: 1 user (`synthetic-user-456d6765`,
  `internal_user`), 1 team (`synthetic-team-456d6765`), 1 named virtual key
  (`synthetic-key-456d6765`; value suppressed), plus LiteLLM's default user/
  token rows. Three completions through the local stub succeeded with
  `synthetic-ok` and usage 11/7 tokens each; the DB contained 3 spend-log
  rows (prompt tokens 33, completion tokens 21, spend 0.000018), 1 daily team
  spend row (0.000018), and 1 daily user spend row.
- `pg_dump -Fc` backup: 305945 bytes, SHA-256
  `8b80522cec3c7ff2c3f523428d0ae10e9a8f4917b64e33a9924ea62cbb982fd8`,
  `pg_restore --list` TOC entries 572, mode 0600.
  Old gateway stopped.
- 1.115.1 migration job exited 0 in 24s. Pre/post snapshot diff:
  `_prisma_migrations` 233 → 286 (all finished), `LiteLLM_DestructiveMigration`
  created with 0 rows, schema tables added 23 and removed 0, core
  columns added 11 and removed 0, all user/team/key/spend data rows
  unchanged (spend logs 3|33|21|0.000018, daily team spend 1|0.000018, daily
  user spend 1, key row alias/user/team unchanged).
- 1.115.1 gateway ready in 14s with
  `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true` and
  `LITELLM_DESTRUCTIVE_MIGRATION_QUIET_SECONDS=180` (minimum allowed). Admin
  `/user/info` preserved the user email; the existing virtual key passed
  `/v1/models` and a completion; the new completion produced spend logs
  4|44|28|0.000023 (post-upgrade write, expected). In-process
  `destructive_migrations_enabled()` returned `False`.
- Observation for 210s past the 180s quiet window (the default production quiet
  window is 3600s): live heartbeat rows 1, newest migration
  `20261210090000_organization_budget_email`, `LiteLLM_DestructiveMigration`
  rows 0, destructive-migration log hits 0, and `LiteLLM_DailyTeamSpend`
  indexes unchanged.
- Rollback: new gateway stopped; fresh PostgreSQL 19.0-trixie volume restored
  from the backup in 3s; restored snapshot matched the
  pre-upgrade snapshot exactly (including 233 old Prisma migrations and 3
  spend logs). Old 1.110.0 gateway started on the restored database in
  13s; admin auth, existing virtual-key `/v1/models`, and a
  completion through the stub all succeeded. Total rehearsal time:
  331s.

**Observation on the shipped destructive SQL.** In the 1.110.0 database that
the rehearsal upgraded, `LiteLLM_DailyTeamSpend_dimensions_key` was absent and
`LiteLLM_DailyTeamSpend_team_id_date_api_key_model_custom_ll_key` already
existed (from earlier 1.110.0 migration `20260106155622_add_endpoint_to_daily_activity_tables`).
On this direct-upgrade path the destructive SQL's guarded `DO` block returns
and its `CREATE UNIQUE INDEX IF NOT EXISTS` is a no-op, so applying it would
have mainly recorded the migration in `LiteLLM_DestructiveMigration`. The
gateway flag is still required and verified disabled as defense in depth for
any future or altered destructive migration and to keep automatic schema
changes off entirely.

**Not verified / limits of this rehearsal.**

- The full default 3600s quiet window was not waited; the isolated rehearsal
  shortened `LITELLM_DESTRUCTIVE_MIGRATION_QUIET_SECONDS` to the 180s minimum
  and observed for 210s. We did not run an enabled-control destructive run to
  avoid unnecessary destructive execution; source inspection, the in-process
  flag result, the unchanged DB state after the shortened window, and the
  Compose render assertion support the disabled path.
- No real model provider or external paid inference was called; completions
  used a local stub. Redis, Langfuse, guardrails runtime, L3 task flows, and
  GPU/vLLM were out of scope. linux/amd64 was not run. DHI image signature
  verification is recorded in `deploy/compose/IMAGES.md`; this rehearsal did
  not repeat it.

**Cleanup.** The rehearsal trap removed only the `sai-mig-456d6765` containers,
volumes, network, and temporary directory; no prune was used and no other
project was touched.
