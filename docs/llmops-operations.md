# LLMOps operations

The existing Compose profiles now expose operator commands through `llmops/stack.sh`. PostgreSQL tools and the inference probe execute inside their existing containers. The backup orchestration helper requires host Python 3.12 or newer; it installs no packages and runs no host database service.

## Preflight and smoke checks

```sh
./llmops/stack.sh opc doctor
./llmops/stack.sh opc smoke
```

`doctor` validates the merged Compose configuration and checks that Docker responds, without rendering credentials, pulling images, or starting services. It does not prove registry access, model availability, capacity, GPU compatibility, or service readiness. `smoke` requires running services and all configured models provisioned; it checks authentication, actual inference, DB readiness, and a temporary virtual-key lifecycle. Replace `opc` with `enterprise` for the vLLM profile.

## Independent installations

The default projects remain `sovereignai-opc` and `sovereignai-enterprise`. Override the project name to isolate containers, networks, and volumes for a test or staging installation:

```sh
export LLMOPS_PROJECT_NAME=sovereignai-staging
export LLMOPS_ENV_FILE=/absolute/private/path/staging.env
export LITELLM_PORT=4100
./llmops/stack.sh init
./llmops/stack.sh opc doctor
```

Keep these variables consistent for every subsequent operation on that installation, including backup and shutdown. The environment file's parent directory must already exist. Names must start with a lowercase letter or digit and contain only lowercase letters, digits, underscores, and hyphens. A unique project does not reserve a unique host port or duplicate GPU capacity; choose those separately.

## Verified backups

With PostgreSQL running:

```sh
mkdir -p backups
./llmops/stack.sh opc backup backups/litellm-before-upgrade.dump
./llmops/stack.sh opc restore-check backups/litellm-before-upgrade.dump
```

`backup` runs the bundled `pg_dump -Fc`, checks the archive catalog with `pg_restore --list`, and publishes the completed archive with mode 0600. The destination's parent directory must exist. Existing destinations, including symlinks, are refused; publication is atomic and does not replace a destination created concurrently. An export or catalog-validation failure removes its temporary file instead of leaving a successful-looking backup. Publication requires filesystem hard-link support within the destination directory.

`restore-check` accepts a trusted custom-format backup, creates a new `llmops_restore_<random>` database owned by the application role, restores with `--exit-on-error`, and queries the expected LiteLLM/key and migration relations. It removes only its own new database, including after restore/query failure or a handled interruption. If creation fails, it never drops an existing database. It has no option to target the live `litellm` database. A hard process kill or unavailable database can prevent cleanup; inspect clearly named rehearsal databases before removing them manually.

This is a restore rehearsal, not a live recovery command. A valid archive/catalog and schema query do not establish application-level completeness, retention guarantees, or point-in-time recovery. `pg_dump` covers one database, not cluster-wide roles. Securely retain the private environment credentials and stable `LITELLM_SALT_KEY` separately from the dump. Dumps contain gateway state and must be protected. The repository ignores `backups/` and `*.dump`.

## Automated checks

The **LLMOps checks** workflow runs the complete unittest suite, real Compose configuration checks, Python compilation, and shell syntax checks on PRs and pushes to `main`, for Python 3.12 and 3.13. It needs no registry credentials, downloads no model, and starts no workload. Official checkout/setup actions are pinned by commit SHA and use read-only repository permissions.

The separate **LLMOps container acceptance** workflow is manual (`workflow_dispatch`). By default it runs the official public images on a fresh Ubuntu runner without registry credentials, generates isolated credentials and a unique project, provisions the OPC catalogue, removes inference download connectivity, runs the live smoke check, and rehearses backup/restore. Selecting the optional `images=dhi` input uses DHI instead; an operator must then configure repository secrets `DHI_USERNAME` and a read-only `DHI_TOKEN`. Cleanup removes that test project's volumes and temporary files. It does not deploy to an operator's existing installation.

Only this explicit manual workflow's DHI option receives DHI credentials. PR code never receives those secrets, and there is no `pull_request_target` workflow or production credential reuse. Required-merge-check branch rules and GPU acceptance remain outside this increment.

Run the local checks with:

```sh
python3 -m unittest discover -s tests -p 'test_llmops*.py' -v
sh -n llmops/stack.sh
sh -n llmops/routing/litellm/postgres-init.sh
```

Sources: [Compose project isolation](https://docs.docker.com/compose/how-tos/project-name/), [pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html), [pg_restore](https://www.postgresql.org/docs/18/app-pgrestore.html), and [GitHub Actions secure use](https://docs.github.com/en/actions/reference/security/secure-use).

Validation on 2026-12-14: 25 tests, shell syntax/compilation checks, and actionlint 1.7.12 passed. Docker Engine 29.10.1 / Compose 5.8.1 on linux/arm64 passed isolated role/schema initialization, private backup creation, and the restore helper with no remaining rehearsal databases. The credential-backed manual Actions workflow was validated statically; it is not a claim of GPU or production recovery acceptance.
