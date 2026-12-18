# Upgrade LiteLLM from PostgreSQL 18 to 19

New installations use PostgreSQL 19.0 with a fresh `postgres19-data` volume. The previous DHI 18 cluster remains in `postgres-data`. Never point the new image at the old data directory. This procedure migrates the bundled LiteLLM database and its application role. Inventory any custom roles, grants, extensions or other databases separately.

## Back up before updating the checkout

Use the old release, the existing Compose project name and the original private environment file. Substitute `enterprise` for `opc` throughout if appropriate. Stop all writers and keep the gateway offline until verification is complete. Record the old commit and protect the original credentials, including `LITELLM_SALT_KEY`.

```sh
git rev-parse HEAD
mkdir -p backups
./llmops/stack.sh opc stop litellm
./llmops/stack.sh opc up -d --wait postgres
./llmops/stack.sh opc backup backups/litellm-18.dump
./llmops/stack.sh opc stop postgres
```

If you already updated the checkout, return to the previously deployed release for this step. Keep an independent copy of the backup. Never use `down --volumes` during migration.

## Restore into a new volume

Update the checkout. Run `./llmops/stack.sh init-db` to add the Redis password. Keep the same environment file and remove any PostgreSQL 18 image override. Check that this project's `postgres19-data` volume does not already contain data. Run each command separately and stop on any failure. The one-off flag initializes the application role without enabling the gateway.

```sh
./llmops/stack.sh opc up -d --wait postgres
./llmops/stack.sh opc run --rm --no-deps -e POSTGRES19_READY=1 postgres-init
./llmops/stack.sh opc restore-check backups/litellm-18.dump
./llmops/stack.sh opc exec -T postgres pg_restore -U postgres --role=litellm \
  --no-owner --no-privileges --exit-on-error --single-transaction \
  -d litellm < backups/litellm-18.dump
./llmops/stack.sh opc exec -T postgres psql -U postgres -d litellm -c 'ANALYZE'
```

Compare schema, row counts and application records against the source. Only after successful verification add `POSTGRES19_READY=1` to the existing private environment file. Old environments without this marker block role initialization and dependent gateway startup. Fresh environments created by `init` include the marker. For a legacy installation that never had a database, run `init-db` and set the marker after confirming no existing data needs migration.

```sh
./llmops/stack.sh opc up -d --wait
./llmops/stack.sh opc smoke
./llmops/stack.sh opc backup backups/litellm-19.dump
./llmops/stack.sh opc restore-check backups/litellm-19.dump
```

Confirm existing virtual keys work before returning traffic. Keep the original volume until the recovery window closes.

## Rollback

Stop the new stack with `./llmops/stack.sh opc down`. Restore the previous checkout and private configuration, then run `./llmops/stack.sh opc up -d --wait` with the original project name. The old volume contains only pre-cutover data. If PostgreSQL 19 accepted new writes, reconcile them before returning to 18.

See the [PostgreSQL migration notes](https://www.postgresql.org/docs/19/release-19.html) and [image inventory](../deploy/compose/IMAGES.md).
