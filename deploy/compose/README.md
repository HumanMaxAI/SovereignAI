# LLMOps with Docker Compose

Each project runs LiteLLM, PostgreSQL, Redis and one or more inference containers. Two one-shot jobs, `postgres-init` and `litellm-migrate`, prepare the application role and schema before the gateway starts. OPC uses Ollama. The enterprise override replaces Ollama with vLLM. Use the model ID returned by `GET /v1/models` in OpenAI-compatible requests.

## OPC startup menu

Run `./llmops/stack.sh` to choose Minimal (multi-model gateway, default), Standard
(Minimal plus MCP and the test Agent), or Advanced (Standard plus Langfuse).
For scripts use `./llmops/stack.sh opc minimal`, `opc standard` or `opc advanced`.
Append `ps`, `config --services` or `down` for the selected preset. The existing
`opc unified` command aliases Advanced. Switching from Advanced to Standard stops only
the Langfuse stack. Minimal also stops the local MCP tools and test Agent.
Volumes and database registrations persist. Presets share one project and
model storage. Models must be provisioned separately.

## Optional content guardrails

Run `./llmops/stack.sh guardrails-check` to verify the pinned LiteLLM proxy against a synthetic provider without starting the stack. Export `LLMOPS_GUARDRAILS=1` in the launching shell before deployment to enable [the shared rules](../../control-plane/guardrails/README.md) and disable response caching. The default is off. Keep the flag consistent across redeployments. For chat text the gateway blocks matching credentials on input and masks them on output. Customer fields are masked by default. Plaintext requires both a verified Agent ID in `CUSTOMER_PLAINTEXT_AGENTS` and a route confined to `CUSTOMER_INTERNAL_BASES` without fallback. Both lists default to empty. The check uses synthetic identities and loopback destinations.

## Compose files

All three OPC presets use [compose.yaml](compose.yaml). Minimal runs the base services.
The `standard` and `advanced` profiles add services to that base. Use `llmops/stack.sh`
to select a preset so the gateway receives the matching routes, networks, credentials
and callbacks. The launcher ignores inherited `COMPOSE_PROFILES` values.

| File | Purpose |
| --- | --- |
| compose.yaml | All OPC presets, shared gateway, storage, migrations and evaluation |
| compose.enterprise.yaml | vLLM backend |
| compose.lens.yaml | Optional connection to an existing Lens stack |

The catalogue renderer adds the temporary provisioning network only when
requested. No separate Compose project is needed for model downloads.

## Requirements

- Docker Engine/Desktop with a running daemon and Compose 2.24 or newer for OPC, 2.24.4 or newer for the enterprise `!override` tag.
- Network access to pull the locked images. The default set uses each project's official public images from Docker Hub and pulls anonymously; no registry login is required. Docker Hardened Images (DHI) are strongly recommended and require `docker login dhi.io`; see [Container images](#container-images).
- POSIX shell and OpenSSL for configuration initialization. Host Python 3.12+ renders the catalogue with the standard library; the runtime probe uses container Python.
- OPC: enough RAM for the selected model. The sample limits inference to 5500 MiB and the gateway to 2 GiB. This profile uses CPU inference, including on Apple Silicon through Linux containers; it does not accelerate inference on the Mac GPU.
- Enterprise: a Linux NVIDIA GPU host, a driver compatible with the selected image's CUDA 13.0 requirement, and NVIDIA Container Toolkit configured for Docker. The full sample reserves four GPUs. Each worker has a 16 GiB host RAM limit and 2 GiB private shared memory. VRAM requirements depend on the model. Adjust capacity for the target hardware.

Run these commands from the repository root. Profiles use separate project names and volumes but both bind host port 4000 by default. Stop one before starting the other, or configure separate environment files and ports.

**Upgrading from PostgreSQL 18?** Follow the [migration guide](../../docs/postgresql-19.md) before starting services. Keep your private environment and original volume.

## Initialize

```sh
./llmops/stack.sh init
./llmops/stack.sh opc config --quiet
```

Initialization creates `deploy/compose/.env` with mode 0600 and independent random gateway/vLLM keys, database administrator/application passwords, and a stable LiteLLM encryption salt. It refuses to overwrite an existing file. Edit that file for model choice, capacities, port, and an optional gated-model token. Set `LLMOPS_ENV_FILE=/absolute/path/to/.env` for another installation.

## Container images

Default installations use each project's official public images, pinned by version and multi-platform OCI index digest (`linux/amd64` and `linux/arm64`), so no registry login is needed. Docker Hardened Images (DHI) are **strongly recommended**, especially for production and internet-connected hosts: they provide minimal hardened builds and non-root defaults, with signed index digests available for several components. DHI requires an authenticated pull. To use it:

```sh
docker login dhi.io
export SOVEREIGNAI_IMAGES=dhi
./llmops/stack.sh opc config --quiet
```

`SOVEREIGNAI_IMAGES` accepts `official` (default) or `dhi` and applies to every `stack.sh` entry: `l3-check`, `l3-serve`, `guardrails-check`, `kya-check`, all three OPC presets, and `enterprise`. `init` records the selected value in the private environment file; `SOVEREIGNAI_IMAGES` in the shell overrides the recorded value for that invocation. A DHI pull without a login stops early with a `docker login dhi.io` instruction. In default mode, startup prints one non-blocking line recommending DHI and showing how to switch.

DHI is recommended because its images are intentionally minimal and hardened, not because the official images are known to be unsafe or because DHI has no vulnerabilities — those claims cannot be made. The tradeoff is an extra registry login and DHI-specific runtime paths or UIDs. Both image sets keep the same non-root, capability-drop and network-isolation controls where the existing stack applied them; [IMAGES.md](IMAGES.md) records the exact runtime contracts, multi-platform digests, and known official-image differences.

Existing installations that already have an environment file without `SOVEREIGNAI_IMAGES` keep using DHI images rather than silently switching. The launcher prints how to record the choice or switch to official images. Existing data volumes are never removed or migrated automatically. Some volumes cannot be switched directly because the two image sets use different UIDs or cache paths; the compatibility table in [IMAGES.md](IMAGES.md) lists each case (notably vLLM caches and the Langfuse `lf-v4-redis` volume).

Keys are injected into container environments, accessible to Docker administrators. Use the gateway master key only for administration and generate model-scoped virtual keys for applications. PostgreSQL stores gateway users, teams, virtual keys, and usage records; models remain configured in YAML. Monetary cost estimates require appropriate pricing for your local models. Do not share plain `config` or `docker inspect` output: it can contain credentials. Use `config --quiet` for validation.

Existing environment files from the database-free version can be upgraded with `./llmops/stack.sh init-db`. This appends missing database secrets without rotating existing keys. Empty existing values must be filled explicitly. Keep the application password URL-safe, as generated. Passwords containing reserved URL characters require adapting connection-URL construction rather than pasting them into this template.

`allow_requests_on_db_unavailable` remains false. The probe now requires connected database readiness and rejects database failures rather than treating them as authentication results. Already cached virtual-key decisions may remain usable during a database outage until LiteLLM's authentication cache expires.

Image references come from [images.lock.env](images.lock.env): official public images, opt-in DHI images, the shared PostgreSQL image, and the digest-pinned Chainguard MinIO image. The Moonshot evaluation image builds from the selected locked Python image. An approved internal mirror can be configured through image-variable overrides in the private environment file; preserve the same digests and runtime contracts.

## Model catalogue

Use [models.json](models.json) to add or remove routes alongside the base chat model. Run commands through `llmops/stack.sh` so Compose receives the generated LiteLLM configuration and the matching workers.

| Request | OPC model ID | Enterprise model ID | Gateway endpoint |
|---|---|---|---|
| Chat | qwen3.5:2b | Qwen/Qwen3.5-9B | /v1/chat/completions |
| Alternate chat | gemma4:e2b-it-qat | — | /v1/chat/completions |
| Reasoning | qwen3:1.7b | Qwen/Qwen3.5-4B | /v1/chat/completions |
| Embeddings | qwen3-embedding:0.6b | Qwen/Qwen3-Embedding-0.6B | /v1/embeddings |
| Reranking | Unavailable on this Ollama profile | BAAI/bge-reranker-v2-m3 | /v1/rerank |

Clients select a model by ID. Reasoning uses the model's default thinking behavior. Assign unique public IDs and restrict application keys to the IDs they need. For example, an OPC retrieval client can send the following request with an embedding-enabled key.

```sh
curl http://127.0.0.1:4000/v1/embeddings \
  -H "Authorization: Bearer $APP_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"qwen3-embedding:0.6b","input":"Where is the invoice?"}'
```

For a private catalogue, copy the JSON file and export `LLMOPS_CATALOGUE=/absolute/path/models.json` for every stack command. For chat alone on one GPU, use `{"opc": {}, "enterprise": {}, "chat_gpus": ["0"]}`. Existing deployments also receive the new routes unless they select a smaller catalogue. Stop the previous stack before removing workers, retaining its volumes. Repeat provisioning after changes.

Each extra entry uses a lowercase alphanumeric name starting with a letter, a `type` from the table (`chat`, `reasoning`, `embedding`, or enterprise-only `rerank`), and a `model`. Enterprise entries require a distinct list of GPU indices as strings. For example, add `"search": {"type":"embedding","model":"BAAI/bge-m3","gpus":["4"]}` under `enterprise`. The wrapper creates `inference-search` with a private cache and sets tensor parallelism to the number of assigned GPUs. Override values in the private environment with `VLLM_SEARCH_MODEL`, `VLLM_SEARCH_REVISION`, `VLLM_SEARCH_MAX_MODEL_LEN` and `VLLM_SEARCH_GPU_UTILIZATION`. OPC model overrides follow the same naming pattern, such as `OLLAMA_EMBEDDING_MODEL`.

## OPC: Ollama + LiteLLM

New installations use [Qwen3.5 2B](https://ollama.com/library/qwen3.5:2b) for OPC and [Qwen3.5 9B](https://huggingface.co/Qwen/Qwen3.5-9B) for enterprise. LiteLLM exposes `OLLAMA_MODEL` or `VLLM_MODEL` directly. Remove obsolete `VLLM_SERVED_MODEL_NAME` settings and update clients and model-scoped virtual keys that used the previous alias. To migrate, edit only the relevant entries in your private `.env`, then repeat provisioning. Keep the database credentials and salt unchanged.

- OPC uses `OLLAMA_MODEL=qwen3.5:2b` and `OLLAMA_MEMORY=5500m`.
- Enterprise uses `VLLM_MODEL=Qwen/Qwen3.5-9B`. Update any pinned revision to match the new model and check available VRAM before startup.

The four OPC downloads total about 9 GB with the tested tags. Ollama keeps one model loaded at a time by default. Switching models can add cold-start latency. Set `OLLAMA_GEMMA_MODEL` to override the alternate chat model. Existing `.env` overrides take precedence over [models.json](models.json).

The OPC smoke test sends `think: false` and a 32-token limit on chat requests, including the reasoning route. This checks that the gateway returns final text on CPU. It leaves application requests unchanged and does not evaluate reasoning quality.

Provision all configured models with explicit inference egress:

```sh
LLMOPS_ONLINE=1 ./llmops/stack.sh opc pull
LLMOPS_ONLINE=1 ./llmops/stack.sh opc up -d --wait --wait-timeout 120
LLMOPS_ONLINE=1 ./llmops/stack.sh opc pull-models
```

The gateway pulls each configured model into the shared Ollama cache. The default `OLLAMA_MAX_LOADED_MODELS=1` permits switching models on a small host. Raise it and `OLLAMA_MEMORY` for concurrent residency if RAM permits.

Remove provisioning connectivity and start from cached artifacts:

```sh
LLMOPS_ONLINE=1 ./llmops/stack.sh opc down
./llmops/stack.sh opc up -d --wait --wait-timeout 120
./llmops/stack.sh opc smoke
```

OPC startup checks the shared `sovereignai-ollama-models` volume and legacy
Ollama homes for complete model manifests and matching blob sizes. It chooses
one store, prioritizing the configured chat model and then catalogue coverage.
Legacy stores are mounted directly at the `.ollama/models` subpath, with no
model copies. Do not delete the selected volume. New project homes have their
own registry keys. Run `./llmops/stack.sh opc up -d --wait` to apply selection.
Startup does not download models. Explicit pulls write to the selected store.
Models split across other volumes are not merged. Set `LLMOPS_MODEL_VOLUME` to
a dedicated models-only volume to bypass legacy detection. Hosted runners use
their own Docker engine. This Compose profile uses CPU inference. GPU acceleration requires a separately verified image/device overlay.

## Enterprise host: vLLM + LiteLLM

Choose an approved model and set `VLLM_MODEL_REVISION` to its Hugging Face commit SHA for reproducible downloads. The 9B example uses `main` for initial evaluation. Replace legacy `VLLM_GPU_COUNT` with `chat_gpus` in the catalogue and match `VLLM_TENSOR_PARALLEL_SIZE` to its length. Pin revisions for each additional worker separately.

```sh
./llmops/stack.sh enterprise config --quiet
LLMOPS_ONLINE=1 ./llmops/stack.sh enterprise pull
LLMOPS_ONLINE=1 ./llmops/stack.sh enterprise up -d --wait --wait-timeout 900
LLMOPS_ONLINE=1 ./llmops/stack.sh enterprise smoke
LLMOPS_ONLINE=1 ./llmops/stack.sh enterprise down
./llmops/stack.sh enterprise up -d --wait --wait-timeout 900
./llmops/stack.sh enterprise smoke
```

Initial startup downloads chat weights into `vllm-cache` and additional weights into per-worker cache volumes. Offline starts enable Hugging Face/Transformers offline mode and reuse that volume. Changing the model/revision requires provisioning again. Private shared memory is used instead of host IPC.

vLLM health uses `/health`; LiteLLM waits for the inference service to become healthy and then checks its own readiness. The gateway supplies an internal vLLM key. That key does not protect every vLLM endpoint; the server remains unpublished.

This is an enterprise-host LLMOps baseline. Multi-host HA, TLS ingress, tenant isolation, operator identity, credential rotation, and deployment-specific egress enforcement require further implementation before broader enterprise exposure. Kubernetes packaging remains future work.

## Redis coordination

For an existing private environment run `./llmops/stack.sh init-db` before starting the updated stack. This adds a random `REDIS_PASSWORD` without rotating existing secrets. For a custom environment export `LLMOPS_ENV_FILE` first. Keep the generated 64-character hexadecimal format. Rendered Compose configuration and the Redis configuration file contain this password.

Both profiles start a single authenticated Redis instance on the private coordination network. LiteLLM waits for authenticated PING and uses `general_settings.coordination_redis` for shared usage counters and rate limits. Configure limits per key, for example `"rpm_limit": 60` in a key generation request. No global quota is imposed. Redis authentication caching remains disabled.

## Response cache and benchmarks

Set `OPC_RESPONSE_CACHE=true` or `ENTERPRISE_RESPONSE_CACHE=false` in the private environment file (shown defaults). Non-streaming text chat defaults to `CHAT_CACHE_TTL=3600` seconds and embeddings to `EMBEDDING_CACHE_TTL=86400`. Set either TTL to 0 to bypass that type. Recreate LiteLLM after changes. Existing entries retain their original expiry. Use a distinct model ID when changing weights.

The gateway scopes entries by credential, team and user. Use separate keys for unrelated callers. Tool calls, tool history and streams bypass the response cache. Mark sensitive requests with `Cache-Control: no-store` or `metadata.sensitive=true`. Content is not automatically classified. Redis memory is shared with rate limiting. Monitor capacity before enabling enterprise caching.

Run `./llmops/stack.sh opc benchmark` for the full suite. Single and concurrent requests bypass caching. The repeat scenario reuses the same input. See the [benchmark guide](../../docs/llmops-benchmark.md).

Redis defaults to a 256 MiB container limit and 160 MB of Redis maxmemory. Tune `REDIS_MEMORY` and `REDIS_MAXMEMORY` together. The noeviction policy rejects writes under memory pressure. AOF and snapshots are disabled, so restarting Redis clears transient counters. PostgreSQL remains the durable store. Monitor rejected writes and verify outage behavior before relying on limits for enforcement. The enterprise Compose example does not provide Redis failover or TLS.

Check connectivity with `./llmops/stack.sh opc exec -T redis redis-cli -e ping`. The gateway smoke test also checks authenticated connectivity. Replace `opc` with `enterprise` as needed.

## Network and data boundaries

```text
127.0.0.1:4000 → LiteLLM → internal inference network → Ollama or vLLM
                      ├→ internal database network → PostgreSQL
                      └→ internal coordination network → Redis
```

Only LiteLLM publishes a loopback port. Inference has no host ports and uses an internal Docker network. `LLMOPS_ONLINE=1` adds a provisioning bridge to inference for downloads; remove it afterward. LiteLLM's gateway bridge also permits outbound traffic, so Compose networks are not a complete enterprise egress firewall. Container peers on a network and host administrators remain trusted.

LiteLLM, Ollama, Langfuse Web/Worker and MinIO run as UID/GID 65532 in both image sets; both Redis services run as 999 (official) or 65532 (DHI); vLLM runs as the official image's non-root `2000:0` user or 65532 (DHI); ClickHouse runs as UID/GID 1001; PostgreSQL, its initialization job, and the Langfuse PostgreSQL service and initialization job run as UID/GID 999. All workloads drop Linux capabilities and prohibit new privileges. Langfuse Web/Worker connect with a non-superuser PostgreSQL role (`langfuse_app`), a restricted MinIO account (`langfuse-app`) limited to the `langfuse` bucket, and a dedicated least-privilege ClickHouse account (`langfuse_app`, limited to table operations on the `default` database; ClickHouse `default` is restricted to loopback); bootstrap/admin credentials remain only with `lf-db`, `lf-minio` and their initialization jobs, and ClickHouse initialization runs inside `lf-clickhouse` on start. See [Langfuse hardening and upgrade](LANGFUSE-HARDENING.md) for the configuration table, account design and volume upgrade procedure. Model/cache data uses named volumes. Telemetry is disabled through component settings; network isolation remains the stronger inference control. There is no required external model provider or cloud fallback.

PostgreSQL is required and runs locally; no telemetry collector is required. Future required upper-layer services must also run as containers in the OPC profile. Stop workloads before consistent volume backups and protect Ollama's registry key material. Do not use `down --volumes` unless intentionally deleting models/data. A single machine remains one failure domain.

For air-gapped deployment, transfer pinned images and provisioned model volumes through an approved artifact process. A first offline start with empty volumes will not work. Ollama tags can change: record and approve the model digest from its API when preparing a bundle.

## Operations and verification

Use `./llmops/stack.sh opc doctor` for a read-only preflight and `./llmops/stack.sh opc smoke` for the existing in-container acceptance probe. Python 3.12+ is required on the operator host for the new backup/restore orchestration commands. See [operator commands and CI](../../docs/llmops-operations.md) for isolated installations, verified backups, restore rehearsals, and automated checks.

### Database operation

This example uses the OPC default. For enterprise, substitute `Qwen/Qwen3.5-9B` or your configured model ID. Generate an application key using the master key locally; keep the returned key private and use it for model calls instead of the administrator key. Load `MASTER_KEY` from the private mode-0600 env file or a secret manager (for example in the shell environment) rather than typing the literal key into the command, so it stays out of shell history and process arguments:

```sh
curl http://127.0.0.1:4000/key/generate \
  -H "Authorization: Bearer $MASTER_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"models":["qwen3.5:2b"],"duration":"30d","key_alias":"my-app"}'
```

`postgres19-data` persists under the selected Compose project. PostgreSQL listens only on the internal `database` network; inference is not attached to it. The `postgres` administrator initializes a dedicated `litellm` role with no superuser, create-role, or create-database privilege. That role owns only the application database and can migrate its schema. The connection uses SCRAM password authentication over the isolated Docker bridge; enterprise installations needing transport encryption must add PostgreSQL TLS or use an approved TLS database endpoint.

Startup order is PostgreSQL healthy → role initialization succeeds → LiteLLM migration succeeds → gateway starts. The role job explicitly connects using the bundled `psql`. Role initialization is idempotent and does not silently rotate existing passwords. The migration job uses the pinned gateway image with `--skip_server_startup`; serving instances set `DISABLE_SCHEMA_UPDATE=true` and `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true`. `DISABLE_SCHEMA_UPDATE` only disables Prisma schema updates; LiteLLM 1.115.1 gateways can still automatically run destructive migrations after their quiet window unless `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true` is set (already applied in `compose.yaml` and locked by `tests/test_llmops.py`). After changing the LiteLLM image, explicitly rerun migrations before starting the new gateway:

```sh
./llmops/stack.sh opc stop litellm
./llmops/stack.sh opc run --rm litellm-migrate
./llmops/stack.sh opc up -d --wait --wait-timeout 180
```

Back up the database before migrations and verify version compatibility before rollback. Rollback must restore the pre-upgrade backup into a fresh/clone database or volume; never point the 1.110.0 gateway at the migrated database. The gateway logical backup and rollback do **not** include the four Langfuse volumes (`lf-v4-pg19`, `lf-v4-redis`, `lf-v4-clickhouse`, `lf-v4-minio`) or the Langfuse environment file; back up and roll back Langfuse separately with [Langfuse hardening and upgrade](LANGFUSE-HARDENING.md), and set `LLMOPS_LANGFUSE=0` during gateway rollback (do not use `unified`/`advanced`) so the new rollback project does not create empty `lf-v4-*` volumes that look like Langfuse data loss. LiteLLM 1.110.0 is affected by critical advisories fixed in 1.115.1 (including `GHSA-pr9m-xfj5-j534` and `GHSA-6g5v-v6mm-qqfv`; Trivy image counts do not include these official advisories), so do not roll back to 1.110.0 for external service; if rollback is required, isolate the old gateway. See the [LiteLLM migration and rollback runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md) for the upgrade tool (DHI installations only), backup/rollback steps, and limitations. Changing a PostgreSQL image major version is not an in-place data migration. Changing `.env` passwords does not update initialized PostgreSQL roles; rotate the role password and connection configuration together. Back up the stable `LITELLM_SALT_KEY` securely with credentials: changing it can make encrypted gateway data unreadable. Prompt/response storage in spend logs is explicitly disabled; usage metadata still needs an installation-specific retention policy.

Create a private logical backup without publishing a database port:

```sh
umask 077
./llmops/stack.sh opc exec -T postgres pg_dump -U postgres -d litellm -Fc > litellm.dump
```

Use a fresh database to rehearse `pg_restore`, restoring ownership to the application role, before trusting a backup procedure. Do not restore over a running installation. Keep normal `down` operations volume-preserving; `down --volumes` now deletes the gateway database as well as model caches.

```sh
./llmops/stack.sh opc ps
./llmops/stack.sh opc logs --tail 100
./llmops/stack.sh opc down
python3 -m unittest discover -s tests -p 'test_llmops*.py' -v
```

Replace `opc` with `enterprise` as needed. The smoke probe checks missing/invalid key rejection, model discovery, real completions, connected DB readiness, and virtual-key creation/use/deletion without printing credentials or generated text. Structural tests use the real Compose CLI without its daemon. Local HTTP fixtures verify the probe's failure behavior. These tests do not establish container startup, GPU compatibility, or live inference; use the container smoke command on target hardware for those checks.

If startup fails, check daemon availability, registry login, free RAM/VRAM, GPU toolkit/driver compatibility, and provisioned model artifacts. Use `config --quiet`, `ps`, and bounded logs before changing configuration.

## Recorded validation

### 2026-12-27 login-free default image validation

On linux/arm64, the default public image set (LiteLLM 1.115.1, Ollama 0.40.13,
vLLM 0.33.0, Redis 8.10.5, Langfuse/Langfuse Worker 4.101.0, ClickHouse 26.11.25,
PostgreSQL 19.0, and the Moonshot Python 3.11 base) was pinned to version tags
and multi-platform OCI index digests. Registry manifests were checked with
anonymous Docker Hub tokens and confirmed linux/amd64 and linux/arm64 manifests
without using or changing local Docker credentials. In default mode,
`guardrails-check`, `l3-check`, and `kya-check` passed with the same read-only or
isolated-network, capability-drop, no-new-privileges and non-root settings used
before; the DHI mode of the same three checks also passed. An isolated OPC
minimal project started to healthy with its own project name, port and model
volume, without downloading model weights, and its containers, network and
volumes were removed afterward. The full Python unit suite passed, including
mode resolution, legacy-environment handling and entry-script path checks.
linux/amd64 was not run; GPU vLLM serving, Langfuse runtime flows, Moonshot
image build and live model inference were not exercised in this validation.

### 2026-12-26 image update validation

On linux/arm64 the 2026-12-26 digest update (LiteLLM 1.115.1-debian13,
PostgreSQL 19.0-trixie, and pinned Chainguard MinIO) passed Compose rendering
including the MinIO service, `guardrails-check`, `kya-check`, `l3-check`, and
the full Python unit suite; response caching was disabled for the runtime
checks. A temporary MinIO container with a fresh isolated volume passed its
`mc ready local` health check. The 2026-12-26 Trivy rescans on linux/arm64 gave
231/508/0 with the 2026-12-26 01:21:17 UTC vulnerability database (231/507/0
with the 2026-12-25 database; severity/high counts unchanged; MinIO's 0 excludes
`mc`, which has 5 separately scanned findings). A synthetic backup, migration
from 1.110.0, and restore-to-fresh-PostgreSQL rollback rehearsal was executed
with synthetic data, before the current tool in the
[LiteLLM migration and rollback runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md);
the destructive-migration switch was observed with the quiet window shortened
to its 180s minimum and a 210s observation (not the default 3600s), using a
local stub rather than external model inference. linux/amd64 was not scanned
or run. On 2026-12-26 Docker's official public key verified the index
signatures of the five locked DHI digests (LiteLLM, Langfuse, Langfuse Worker,
Redis, ClickHouse) by locked index digest; the signature proves Docker
published the image and it was not modified, not that it has no
vulnerabilities, and each digest change requires re-verification. PostgreSQL
has SBOM/SLSA provenance but no signature was found, so it cannot be
cryptographically verified. DHI signature verification (L-6) is complete;
the full isolated Langfuse rehearsal (backup → old-volume upgrade → rollback
→ verification, restricted PostgreSQL/MinIO/ClickHouse accounts, web login and
F-1..F-10 checks) passed on linux/arm64 as recorded in
[Langfuse hardening and upgrade](LANGFUSE-HARDENING.md); it did not start the
LiteLLM/Ollama stack or run the gateway-to-Langfuse `langfuse-smoke` path.
Remaining unverified items include linux/amd64 scan/run,
authentication/cache/rate limiting, live inference/cache isolation, MCP,
Moonshot, LiteLLM-to-Langfuse gateway smoke/full OPC stack, evaluation live flows, and candidate image
comparison. See the
[2026-12-26 image update and vulnerability audit summary](IMAGES.md#2026-12-26-镜像更新与漏洞对比审计摘要)
in IMAGES.md for the full digest/severity comparison, unfixed-finding mitigations,
signature and provenance details, DHI vendor-statement caveats, Trivy commands,
and the language-package and `mc` scanning caveats.

### Initial inference-only baseline

On 2026-11-21, Docker Engine 29.9.3 / Compose 5.7.0 on linux/arm64 (Docker Desktop, approximately 8 GiB VM memory) passed:

- Ten automated deployment/probe tests and shell syntax checks.
- Digest-pinned DHI Ollama and LiteLLM startup with healthy status.
- Gateway rejection of missing/invalid keys, discovery of the previous alias, and an actual CPU text completion.
- Shutdown, removal of inference provisioning connectivity, restart from the persistent model volume, and the same live probe again.
- Inspection confirmed inference was attached only to its internal network; the loopback host API rejected a request without credentials with HTTP 401.

Both November runs used a previous model with digest `a8b0c51577010a279d933d14c2a8ab4b268079d44c5c8830c0a93900f1827c67`. Those runs do not validate the current reference models. NVIDIA vLLM execution, load testing, HA, and complete enterprise isolation have not been validated.

### Database-enabled profile validation

On 2026-11-21, the same linux/arm64 environment passed 14 automated checks plus live PostgreSQL acceptance:

- DHI PostgreSQL startup, non-superuser application-role initialization, complete LiteLLM schema migrations, and connected gateway readiness.
- Virtual-key creation, authenticated model discovery and actual CPU inference, followed by key deletion.
- Persistent spend-log rows with nonzero token counts; prompt storage remains disabled.
- Full container removal/recreation with volumes retained and inference download connectivity removed. A previously created virtual key still authenticated, demonstrating database persistence rather than an in-process cache.
- Logical `pg_dump` backup restored successfully into a fresh temporary database under the application role.
- PostgreSQL was attached only to the internal database network; inference was attached only to the separate internal inference network.

Temporary acceptance containers, test volumes, keys, and private backups were removed after validation. This validates the local OPC database assembly; NVIDIA execution, enterprise HA/TLS, and tenant isolation still require their own acceptance work.

## Official references

- [Compose merge/path rules](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/) and [GPU reservations](https://docs.docker.com/compose/how-tos/gpu-support/)
- [LiteLLM official image](https://hub.docker.com/r/litellm/litellm), [Ollama official image](https://hub.docker.com/r/ollama/ollama), [vLLM official image](https://hub.docker.com/r/vllm/vllm-openai), [Redis official image](https://hub.docker.com/_/redis), [Langfuse image](https://hub.docker.com/r/langfuse/langfuse), [ClickHouse official image](https://hub.docker.com/r/clickhouse/clickhouse-server), and [Python official image](https://hub.docker.com/_/python)
- [DHI LiteLLM](https://hub.docker.com/hardened-images/catalog/dhi/litellm/guides), [DHI Ollama](https://hub.docker.com/hardened-images/catalog/dhi/ollama/guides), and [DHI vLLM](https://hub.docker.com/hardened-images/catalog/dhi/vllm-openai/guides) runtime contracts
- [LiteLLM configuration](https://docs.litellm.ai/docs/proxy/configs), [Ollama provider](https://docs.litellm.ai/docs/providers/ollama), and [health endpoints](https://docs.litellm.ai/docs/proxy/health)
- [PostgreSQL Docker Official Image](https://hub.docker.com/_/postgres), [LiteLLM database migrations](https://docs.litellm.ai/docs/proxy/database_migrations), and [virtual keys](https://docs.litellm.ai/docs/proxy/virtual_keys)

### Unified OPC with MCP, test Agent and Langfuse

Run `./llmops/stack.sh opc unified` for the combined stack. Keep the same
project, environment file and network CIDR across invocations. Use
`./llmops/stack.sh opc unified ps`, then `opc unified mcp-smoke` and
`opc unified langfuse-smoke` with the same script. See the
[Agent guide](../../apps/mcp-check/README.md) for registration and key renewal.
The test calls external weather and Context7 endpoints. Plain OPC remains opt-in
via LLMOPS_MCP, LLMOPS_AGENT (implies MCP) and LLMOPS_LANGFUSE.

The gateway keeps Agent registrations in an in-memory registry when
`store_model_in_db` is not enabled. Run setup again after every gateway restart
(the `up` workflow does this automatically): until setup runs, `GET /v1/agents`
is empty and the trace-ID requirement for existing Agent keys can be skipped.
Disabling an Agent alone does not stop its calls; also delete or block its bound
virtual key (`/key/delete` or `/key/block`) and verify the old key is rejected.
Tool permission limits remain enforced, but they do not replace key revocation.

### Optional local Langfuse v4

From the repository root, initialize the environment and start OPC:

```sh
./llmops/stack.sh init-langfuse
export LLMOPS_LANGFUSE=1
# First run only, when local models are missing:
LLMOPS_ONLINE=1 ./llmops/stack.sh opc up -d --wait
LLMOPS_ONLINE=1 ./llmops/stack.sh opc pull-models
./llmops/stack.sh opc up -d --wait
./llmops/stack.sh opc langfuse-smoke
```

Replace `opc` with `enterprise` for GPU serving. Keep the flag set for subsequent
Compose commands. The first command creates the stack environment and its private Langfuse sibling
(default `deploy/compose/.env.langfuse`) if missing. Existing files are preserved; running
`init-langfuse` against an older 10-key file only appends the missing application
credentials `LF_DB_APP` and `LF_S3_APP` without rotating existing values, fixes a
missing final newline, and sets mode 600; any other missing key fails without
modifying the file.
Preserve this file with the volumes. Sign in at http://localhost:3000 as
`admin@example.org` with LF_PASSWORD from that file. Override LF_PORT if needed.
Avoid sharing rendered Compose output because it includes credentials.

The smoke check sends one unique request through LiteLLM and polls the local
Langfuse API for the corresponding generation, model and token count. The
callback sends timing, status, opaque IDs, model name and token counts only.
Errors omit exception details. Delivery is best effort without retry or durable
buffering. Repeated provider response IDs share a trace. The callback uses OTLP/HTTP JSON and verifies results via Observations v2.
All Langfuse services run as non-root with `cap_drop: [ALL]`,
`no-new-privileges`, resource limits and account separation: the idempotent
`lf-db-init` and `lf-minio-init` jobs create the restricted PostgreSQL and
MinIO accounts before Web/Worker start, and `lf-clickhouse` initializes a
dedicated least-privilege ClickHouse account on start while keeping
ClickHouse `default` loopback-only.
The default public Langfuse images need no registry login; DHI is strongly
recommended via `SOVEREIGNAI_IMAGES=dhi` after `docker login dhi.io`. The
Langfuse profile uses the same selected Redis and PostgreSQL images as the
gateway, with dedicated storage. `lf-v4-redis` volumes cannot be switched
directly between image sets because the Redis UID differs (65532 for DHI, 999
for official); back up or recreate that volume instead. The PostgreSQL 19 volume is separate from previous PostgreSQL 18
data. Migrate existing data via dump/restore before switching if needed.
Existing Langfuse v4 volumes are upgraded in place: the idempotent
`lf-db-init` and `lf-minio-init` jobs create the non-superuser database role
and restricted MinIO account before Web/Worker start, and `lf-clickhouse`
creates the dedicated ClickHouse user and grants. See
[Langfuse hardening and upgrade](LANGFUSE-HARDENING.md) for the hardening
details, account ownership, backup/upgrade/rollback steps and validation results.
Update Web and Worker together in images.lock.env. MinIO uses Chainguard outside
DHI (ELS required); because Chainguard publishes only rolling tags, its
multi-platform index digest is pinned in images.lock.env and `lf-minio` pulls it
only when missing. Update that digest deliberately as a separate change.
Registry access is required for whichever image set is selected; official public
images pull anonymously, while DHI needs a login. Back up before updates and check database major
versions for migration requirements. Fresh lf-v4 volumes keep previous v3
storage separate. Old traces are not migrated. The UI binds to loopback. It does not
provide agent spans, audit retention or backups.
Depending on the gateway/L3 deployment profile, LiteLLM may also join the internal
`${project}_lf-link` network when Langfuse is enabled (members are not limited to
Langfuse). Containers on `lf-link` are trusted peers and can reach the L3 Langfuse
proxy on port 3000; the proxy still accepts only the exact OTLP POST trace path and
requires valid project keys, so keep `lf-link` free of untrusted workloads.

To disable without deleting storage, run these commands with the same project:

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh init-langfuse
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc stop langfuse lf-worker lf-db lf-db-init lf-redis lf-minio lf-minio-init lf-clickhouse
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps
unset LLMOPS_LANGFUSE
./llmops/stack.sh opc up -d --no-deps --wait litellm
```

Before upgrading existing Langfuse volumes, back up the private environment
file first, run `init-langfuse` (which only appends missing application
credentials for an older 10-key file), then stop all Langfuse containers and
confirm that none of the six long-running services is still running before
backing up the four volumes with `./llmops/langfuse/lf-backup.sh <new-backup-dir>`
(new 700 directory outside the repository, `tar tzf` verification, sha256,
no overwrite). New `stop`/`down`/`ps` commands also accept the older 10-key
environment file, but the backup-before-stop order ensures no container
writes during the volume backup. See
[Langfuse hardening and upgrade](LANGFUSE-HARDENING.md) for the full backup,
upgrade and rollback commands.

For a disposable live check, select **langfuse** in the manual **LLMOps
container acceptance** workflow. It runs the OPC model locally on the runner,
checks trace readback, then removes the test volumes. The default workflow
leaves Langfuse disabled and uses the public images without registry login.

After migration, `./llmops/stack.sh opc langfuse-cleanup` permanently removes
unreferenced v3 Langfuse volumes and the retired v4 PostgreSQL 18 volume for
that project. This does not check their contents. Run only after any needed
backups. Even stopped containers protect their referenced volumes.

### Docker automatic address pools exhausted

Export `LLMOPS_NETWORK_CIDR=10.239.240.0/24` in the shell before running
stack.sh to assign fixed /28 subnets to the base, provisioning and Langfuse
networks. Replace the example with a private /24 unused by Docker, LAN and VPN.
Use a different block per project and keep it set across invocations. When
switching an existing stack, run `./llmops/stack.sh opc down` with its original
settings first to recreate networks without deleting volumes. This stops that
project's containers. Without the variable Docker allocates subnets as usual.
