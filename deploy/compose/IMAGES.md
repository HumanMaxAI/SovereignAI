# LLMOps image inventory

[images.lock.env](images.lock.env) is the authoritative image selection file. It contains two locked sets: the default official public images from each project, and the opt-in Docker Hardened Images (DHI). The shared PostgreSQL, HAProxy and Chainguard MinIO images are the same in both sets. `llmops/stack.sh` asks `llmops/scripts/images.py` to resolve the selected set and its runtime paths/UIDs. The PostgreSQL 19.0 Debian 13 tags were unavailable in the DHI registry, so the database and role initializer use the [Docker Official Image](https://hub.docker.com/_/postgres) in both modes.

All locked references use version tags plus multi-platform OCI index digests, not single-platform manifest digests or `latest`. Tags can move upstream even when the version in the tag is unchanged, so keep the digest pins and update them deliberately. No third-party converted images are used. The only tagless entry is MinIO: Chainguard publishes only rolling tags for its Chainguard fork (upstream `minio/minio` is archived), so `MINIO_IMAGE` pins the multi-platform index digest directly and `lf-minio` uses `pull_policy: missing`; it remains an explicit exception in both modes.

## Selection and switching

- Default (no setting): official public images, pulled anonymously from Docker Hub; no registry login is required.
- Opt-in: `SOVEREIGNAI_IMAGES=dhi` after `docker login dhi.io`. The option applies to every `stack.sh` entry, the task and guardrail scripts, all OPC presets, and enterprise. `init` records the value in the private environment file; an exported `SOVEREIGNAI_IMAGES` overrides the recorded value for that run.
- DHI is strongly recommended, especially for production and internet-connected hosts: it provides hardened minimal images and non-root defaults, and Docker's public key verified the index signatures of the five locked DHI application digests on 2026-12-26. This is a recommendation, not a claim that official images are known-insecure or that DHI has zero vulnerabilities; the signature proves the publisher and integrity of the digest, not absence of bugs.
- Existing environment files without `SOVEREIGNAI_IMAGES` keep using DHI so upgrades never silently change images. The launcher prints how to record `SOVEREIGNAI_IMAGES=dhi` or switch to `SOVEREIGNAI_IMAGES=official`. It never deletes or rewrites existing data volumes. Review the compatibility table below before switching an existing installation.
- In default mode, startup prints one non-blocking line recommending DHI and showing the login and variable to use. In DHI mode, a missing image that cannot be inspected stops with an explicit `docker login dhi.io` instruction.

### Official public image set (default)

| Component | Locked tag | Runtime contract | Data / compatibility notes |
| --- | --- | --- | --- |
| LiteLLM | `docker.io/litellm/litellm:v1.115.1` | Nonroot UID/GID 65532; port 4000; Python `/app/.venv/bin/python`; entrypoint `/app/docker-entrypoint.sh` | 1.115.1 is the same fixed version as the DHI image (including `GHSA-pr9m-xfj5-j534`); no local persistent volume |
| Ollama | `docker.io/ollama/ollama:0.40.13` | Official image defaults to root; Compose runs it as 65532:65532; binary `/usr/bin/ollama`; CPU profile; persistent `/home/ollama` | `/home/ollama` is absent from the official image; the launcher creates the named volume and assigns it to 65532 with a one-shot chown helper before the non-root container starts. `/models` and `/home/ollama` paths and 65532 ownership match DHI |
| vLLM | `docker.io/vllm/vllm-openai:v0.33.0` | Image ships non-root user `vllm` UID 2000 GID 0; Compose uses `2000:0`; Python `/usr/bin/python3`; cache `/home/vllm/.cache`; NVIDIA/CUDA 13.0 | Cache path and UID differ from DHI; existing vLLM cache volumes cannot be reused directly across sets |
| Redis | `docker.io/library/redis:8.10.5` | Compose uses UID/GID 999; port 6379; `redis-server` and `redis-cli`; core Redis is ephemeral | Core Redis has no volume; Langfuse `lf-v4-redis` uses `/data` owned by 999, which differs from DHI 65532 |
| Langfuse | `docker.io/langfuse/langfuse:4.101.0` | Image default non-root UID 1001; port 3000 | No local persistent volume; state lives in PostgreSQL, ClickHouse, Redis and MinIO |
| Langfuse Worker | `docker.io/langfuse/langfuse-worker:4.101.0` | Image default non-root UID 1001 | Keep Web and Worker versions aligned |
| ClickHouse | `docker.io/clickhouse/clickhouse-server:26.11.25` | Official image defaults to a root entrypoint that drops privileges; Compose runs it as UID/GID 1001 to remain non-root | Same path `/var/lib/clickhouse` and UID 1001 as DHI, same version; `lf-v4-clickhouse` is intended to be switchable |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie` | UID/GID 999; port 5432; persistent `/var/lib/postgresql`; bundled `psql`, `pg_dump`, `pg_isready` | Same image/digest and UID in both sets |
| MinIO | `cgr.dev/chainguard/minio` (digest only) | Non-root Chainguard image; `pull_policy: missing` | Same image/digest in both sets; rolling upstream tags, archived upstream, Chainguard fork, AGPL-3.0 (confirm compliance before external service or distribution) |
| HAProxy (L3 entry and Langfuse write proxy) | `docker.io/library/haproxy:3.4-alpine` | Compose runs it as 99:99 with a read-only root and no capabilities | Same image/digest in both sets; no volume; see [HAProxy 镜像](#haproxy-镜像) |
| Moonshot base | `docker.io/library/python:3.11-slim-trixie` | Multi-stage build and runtime base, non-root UID 65532 in Dockerfile | No persistent volume; build args follow `SOVEREIGNAI_IMAGES` |

### DHI set (opt-in, `SOVEREIGNAI_IMAGES=dhi`)

| Component | Locked tag | Runtime contract |
| --- | --- | --- |
| LiteLLM | `dhi.io/litellm:1.115.1-debian13` | Nonroot UID 65532; port 4000; Python `/opt/litellm/bin/python`; entrypoint `/app/docker/prod_entrypoint.sh` |
| Ollama | `dhi.io/ollama:0.40.13-debian13` | Nonroot 65532; `/usr/bin/ollama`; CPU profile; persistent `/home/ollama` (created with 65532 ownership in image) |
| vLLM | `dhi.io/vllm-openai:0.33.0-debian13` | Nonroot UID/GID 65532; `vllm serve`; NVIDIA/CUDA 13.0; Python `/opt/venv/bin/python`; cache `/home/nonroot/.cache` |
| Redis | `dhi.io/redis:8.10.5-debian13` | UID/GID 65532; port 6379; `redis-server` and `redis-cli`; core Redis is ephemeral |
| Langfuse | `dhi.io/langfuse:4.101.0-debian13` | Nonroot UID 65532; port 3000 |
| Langfuse Worker | `dhi.io/langfuse-worker:4.101.0-debian13` | Nonroot UID 65532 |
| ClickHouse | `dhi.io/clickhouse-server:26.11.25-debian13` | Nonroot UID 1001; `/var/lib/clickhouse` |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie` | Shared with the official set |
| MinIO | `cgr.dev/chainguard/minio` (digest only) | Shared with the official set |
| HAProxy | `docker.io/library/haproxy:3.4-alpine` | Shared with the official set |
| Moonshot base | `dhi.io/python:3.11-debian13-dev` / `dhi.io/python:3.11-debian13` | DHI build and runtime stages selected by build args |

The optional Langfuse overlay shares the selected Redis and PostgreSQL images.
In the DHI set, Web and Worker use 4.101.0-debian13 and ClickHouse uses
26.11.25-debian13; their index digests and the Redis digest come from the
Docker Hub DHI catalog. On linux/arm64 with the DHI set, Langfuse runtime
acceptance covers hardened startup
of the six services and two initialization jobs, restricted PostgreSQL/MinIO
accounts, the dedicated ClickHouse account, old-volume upgrade, backup/restore
rollback and web/API data verification (details and dates in
[LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md)); linux/amd64 runtime and
external-provider/full-UI acceptance remain unverified. MinIO uses Chainguard outside
DHI (ELS required). MinIO community upstream (`minio/minio` and `minio/mc`) is
archived; this image is built from the Chainguard fork, so future fixes depend
on Chainguard, and it is licensed under AGPL-3.0 (confirm compliance before
external service or distribution). Chainguard publishes only rolling `latest`
and `latest-dev` tags for MinIO, so `images.lock.env` pins its multi-platform
index digest and `lf-minio` uses `pull_policy: missing`.

### Volume compatibility when switching an existing installation

Do not switch image sets on an installation with existing volumes unless the row says compatible. Mode selection never deletes, recreates or migrates volumes.

| Volume / data | DHI | Official public | Direct switch |
| --- | --- | --- | --- |
| `postgres19-data`, `lf-v4-pg19` | PostgreSQL 19, UID 999 | Same image, UID 999 | Compatible |
| `ollama-models` (shared or dedicated), `ollama-home` | Ollama 0.40.13, UID 65532, `/home/ollama` and `/models` | Ollama 0.40.13, UID 65532, same paths; launcher ensures `/home/ollama` ownership | Compatible; model store format and UID match |
| `vllm-cache`, `vllm-*-cache` | UID 65532, `/home/nonroot/.cache` | UID 2000:0, `/home/vllm/.cache` | **Not compatible directly**; use a fresh cache volume and reprovision weights, or migrate ownership/content while stopped |
| `sovereignai-l3` (`l3-serve`) | LiteLLM 65532, `/home/nonroot` | LiteLLM 65532, `/home/nonroot` | Compatible (both LiteLLM images use 65532) |
| `lf-v4-redis` | Redis 65532, `/data` | Redis 999, `/data` | **Not compatible directly**; back up or recreate the volume (Redis holds transient coordination/queue data) |
| `lf-v4-clickhouse` | ClickHouse 26.11.25, UID 1001, `/var/lib/clickhouse` | Same version, Compose UID 1001, same path | Compatible |
| `lf-v4-minio` | Chainguard MinIO, same digest | Same image | Compatible |
| Langfuse Web/Worker local state | No named local volume | No named local volume | Not applicable; durable state is in PostgreSQL, ClickHouse, Redis and MinIO |

### Official-image runtime adjustments and limits

Both sets keep the existing non-root, capability-drop, no-new-privileges, read-only (where already configured) and isolated-network controls. Where the official image differs, the stack adapts explicitly instead of relaxing those controls: the official Ollama image is started as 65532 after assigning `/home/ollama`; official ClickHouse is pinned to non-root UID 1001; official Redis is pinned to non-root UID 999; official vLLM uses its shipped non-root `2000:0` user; and every script takes Python and binary paths from the resolved image contract instead of hardcoding DHI paths. Official vLLM GPU execution, Langfuse runtime flows and the Moonshot image build have not been validated on this host; linux/amd64 was not run.

Pinned official default index digests and their linux/amd64 and linux/arm64 platform manifests (checked anonymously against Docker Hub on 2026-12-27):

| Image | Index digest | linux/amd64 | linux/arm64 |
| --- | --- | --- | --- |
| LiteLLM v1.115.1 | `sha256:77a5829661ef3bcf03ba661ce9e59668ceaab6e1d1dc6dc52b14811209c43110` | `sha256:be859705e1b49f799f86802aa8a0408cbe1c559b9d6c91dc2ddcf48a93ba0cc9` | `sha256:3b1cc78f5ddb949f25690ee0144ce07edf17505e285604890f288139c9e722e3` |
| Ollama 0.40.13 | `sha256:b2f0122c476bc9fe7ce679d8bb4bd555351e25e2554eefb156f61cb0a89cf429` | `sha256:93c1376d651a9f1579ee40cc5763852f08b204466371e4bb64bca2a1d8d08e2d` | `sha256:44236782466e814af687b3adc04b1b3e4b4288459fc9272e66e8671d11968f82` |
| vLLM v0.33.0 | `sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e` | `sha256:91ee972ab751fb7180bc71c175865e36b091686600dca783d52b2511399810b3` | `sha256:e3481489818d3e563cae517b84ab959cc8b69f85a9fbb771c189140131ffc65c` |
| Redis 8.10.5 | `sha256:256d9cfd93d2dd3a200fce6c2b71937d7024548aae5902bf8a6d9c543f70e2a1` | `sha256:6e5e4298228a2a7a29f580de655dd5bc5c39d81303fcc13b2d20d66cd82b4fd1` | `sha256:6bbeb245fe71d7d75f4282b7f5c30de68c3d9961cc9655e734e6fb65b2911b97` |
| Langfuse 4.101.0 | `sha256:4992628a2ba61e49224819c66a7de2aac7a0c7255ee51e1023ee492480ca0a47` | `sha256:2ef659faba46c8ed4c1851ccd492ecc50023a75c6dafbc0de7445735422a403a` | `sha256:51ca552addf619a44f6fbf315b9e36eec2c3c3d9a2b605b394fa65f8b91d457b` |
| Langfuse Worker 4.101.0 | `sha256:870d9eda1a14f7667a13c2078a966a5968e932ac156f23651737d488a7729a85` | `sha256:b41f4057dcb135b8bacfe71991d8a8ccbb92641e018c1f7d17f494c4effafc98` | `sha256:6a00656c40edc48b425a4f17f9265e0f5ae27f794b3994b4e4658bf8276b7b8e` |
| ClickHouse 26.11.25 | `sha256:4f474ff215a7c996cc6d780ec13d371fac5ebbd72a3109c20a355256cb685699` | `sha256:be390017488ced75c01a727ddc621d304340943b1887159933b1e01479110059` | `sha256:fc226b89666609cd349092e4d5f2026a32021557a86fc98d720bfcc632ea7ed5` |
| Python 3.11-slim-trixie | `sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d` | `sha256:0601b079dbe4641570f9a6f8094aa12f927dca72f81bf7419fb32fd40184dbcb` | `sha256:9c504e2d8eba50b78e60b845f7d93fd7dc10017060e6a462ee09c020cf506876` |
| PostgreSQL 19.0-trixie (shared) | `sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8` | `sha256:d455254c50c665d80688ad9e17f061fcb1ce9c317a213ef8a3816022f10efd81` | `sha256:d6722b8662a98955c4eb365a393854d23568af3b2fc2d7ebfbbaaceddb013f12` |
| MinIO (Chainguard, shared) | `sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7` | `sha256:5c811a8c8f15acb94880f795e5544b76ef25f83f091327d13be73709b016cf4f` | `sha256:57d7c649f5be16fb2d92662c03e1cb8143f12995cc33b78ef3e2361ed9b36f51` |

DHI index digests are listed in `images.lock.env`; the five application digests and LiteLLM platform manifests are also recorded in the 2026-12-26 audit below. Every locked image in both sets provides linux/amd64 and linux/arm64 manifests; the sole tag-level exception is MinIO's digest-only Chainguard roll described above.

Historical verification (DHI-only selection before the login-free default): LiteLLM, Ollama, and PostgreSQL startup, CPU inference, database migrations, virtual keys, persistence across container recreation, and logical database backup/restore were verified on linux/arm64 through Docker Desktop on 2026-11-21. vLLM GPU execution remains unverified. Multi-platform image availability does not imply GPU acceleration on every host.

The 2026-12-26 DHI image update (LiteLLM 1.115.1-debian13, the refreshed PostgreSQL 19.0-trixie digest, and the pinned Chainguard MinIO digest) was independently checked on linux/arm64 through Compose rendering, `guardrails-check`, `kya-check`, `l3-check`, the full Python unit suite, and Trivy rescans; linux/amd64 was not scanned or run. The detailed audit below is retained as historical DHI verification and audit context; the current default is the official public set described above. On 2026-12-26, Docker's official public key verified the index signatures of the five locked DHI application digests (LiteLLM, Langfuse, Langfuse Worker, Redis, ClickHouse) by locked index digest; the signature proves Docker published the image and it was not modified, not that it has no vulnerabilities, and each digest change requires re-verification. PostgreSQL has SBOM/SLSA provenance but no signature was found (no cryptographic verification); see 镜像签名与来源证明 below. See the audit summary below and the [LiteLLM migration and rollback runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md).

For updates, inspect the image manifests/runtime definition, review SBOMs, signatures/attestations and scan results, update exact digests, and run configuration tests plus live inference checks. Internal mirrors must preserve artifact digests and runtime contracts. DHI pulls require credentials; official public images pull anonymously. See [DHI usage](https://docs.docker.com/dhi/how-to/use/).

Official runtime definitions: [LiteLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/litellm/debian-13/1.yaml), [Ollama](https://github.com/docker-hardened-images/catalog/blob/main/image/ollama/debian-13/0.yaml), and [vLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/vllm-openai/debian-13/0.33.yaml) (DHI). Official upstream sources: [LiteLLM](https://hub.docker.com/r/litellm/litellm), [Ollama](https://hub.docker.com/r/ollama/ollama), [vLLM](https://hub.docker.com/r/vllm/vllm-openai), [Redis](https://hub.docker.com/_/redis), [Langfuse](https://hub.docker.com/r/langfuse/langfuse), [ClickHouse](https://hub.docker.com/r/clickhouse/clickhouse-server).

Historical verification: LiteLLM, Ollama, and PostgreSQL startup, CPU inference, database migrations, virtual keys, persistence across container recreation, and logical database backup/restore were verified on linux/arm64 through Docker Desktop on 2026-11-21. vLLM GPU execution remains unverified. Multi-platform image availability does not imply GPU acceleration on every host.

The 2026-12-26 image update (LiteLLM 1.115.1-debian13, the refreshed PostgreSQL 19.0-trixie digest, and the pinned Chainguard MinIO digest) was independently checked on linux/arm64 through Compose rendering, `guardrails-check`, `kya-check`, `l3-check`, the full Python unit suite, and Trivy rescans; linux/amd64 was not scanned or run. The updated LiteLLM image still bundles residual orjson 3.13.0 and FastAPI loads it at startup, but LiteLLM 1.115.1 uses meteorjson 3.13.0 for request parsing and we found no image or repository code using `ORJSONResponse`; reachability is **speculated unreachable and not verified with real requests**. meteorjson 3.13.0 has 3 medium advisories without a fix. The PostgreSQL image still includes libxml2 with no fix available in Debian 13 (upstream 2.11.0 and later are not affected), and any account that can execute SQL can call XML functions. MinIO's Trivy 0 does not cover its `mc` binary, which has 5 separately scanned findings. On 2026-12-26, Docker's official public key verified the index signatures of the five locked DHI digests (LiteLLM, Langfuse, Langfuse Worker, Redis, ClickHouse) by locked index digest; the signature proves Docker published the image and it was not modified, not that it has no vulnerabilities, and each digest change requires re-verification. PostgreSQL has SBOM/SLSA provenance but no signature was found (no cryptographic verification); see 镜像签名与来源证明 below. See the audit summary below and the [LiteLLM migration and rollback runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md).

For updates, inspect the image manifests/runtime definition, review SBOMs, signatures/attestations and scan results, update exact digests, and run configuration tests plus live inference checks. Internal mirrors must preserve artifact digests and runtime contracts. Credentials are required for DHI pulls; see [DHI usage](https://docs.docker.com/dhi/how-to/use/).

Official runtime definitions: [LiteLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/litellm/debian-13/1.yaml), [Ollama](https://github.com/docker-hardened-images/catalog/blob/main/image/ollama/debian-13/0.yaml), and [vLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/vllm-openai/debian-13/0.33.yaml).

## HAProxy 镜像

L3 的入口代理和 Langfuse 写入代理使用同一个镜像，两套镜像选择都用它。

- **来源**：Docker 官方镜像 `docker.io/library/haproxy:3.4-alpine@sha256:eb760ad68bff4bef110822057c299adf13919dcf21bcd4883e16516e8c7f9388`，匿名拉取。平台清单：linux/amd64 `sha256:94fbbf729827d25c58a88939fdf2175a8ec9d856c28b6c62c4fd80d79d6cec53`，linux/arm64 `sha256:16406351e124239da5a408e126d049a8f81ae10b50920065812cec6f986cabe6`。未核验签名。
- **扫描**：2026-12-28，Trivy 0.69.3，两个平台分别扫描，结果相同：严重 0，高危 1 个，中危 2 个，低危 1 个，都在 Alpine 3.25.1 的 BusyBox 1.38.0-r9 中，HAProxy 本身没有发现。
- **高危 CVE-2026-124747**（涉及 `busybox`、`busybox-binsh`、`ssl_client` 三个包，r12 修复）：BusyBox `wget` 续传 FTP 下载时堆溢出。这里不可触达：两个容器只运行 `haproxy`，从不运行 `wget`；并且非 root、根文件系统只读、没有任何 capability。
- **中低危**：CVE-2026-38753（`awk`）、CVE-2026-38755（`evalcommand`）、CVE-2025-60876。容器不运行 BusyBox 的 shell 或工具。
- **负责人**：部署方的镜像维护人。具体人选由项目负责人指定，目前未指定。
- **检查周期**：每月一次；HAProxy 或 Alpine 发布安全公告时立即检查。
- **更新方法**：在 `images.lock.env` 更新标签和 digest，两个平台重新扫描并更新本节，然后运行 `test_l3_stack.py`、`test_l3_slow_connections.py` 和 `test_l3_floods.py`。

## 2026-12-26 镜像更新与漏洞对比审计摘要

本节记录 2026-12-26 基于 `main` `8b146276` 的镜像更新与漏洞评估，作为仓库内可审计摘要保留。镜像引用与 digest 以 `images.lock.env` 为准；依据直接写在本节内。迁移与回滚步骤和限制见 [LiteLLM 迁移与回滚 runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md)。

### 镜像更新对比

| 镜像 | 更新前 | 更新后 | digest 类型与多架构说明 |
| --- | --- | --- | --- |
| LiteLLM | `dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6` | `dhi.io/litellm:1.115.1-debian13@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc` | 多架构 OCI index；linux/amd64 manifest `sha256:98473a45629dc5f2a3d02d046cdba6ae6d7f6ca0ec7ce8d3e4fa0cbe80a2c9f5`，linux/arm64 manifest `sha256:90fa333c5605fa1ed100dd28aee7df006e14f8cc6b298d4a012501bfb9cd9f81`。旧 tag `1.110.0-debian13` 在 2026-12-26 检查时已漂移到另一个 index digest `sha256:da8331f26a1f7a5729e17738e4f38804fe99ac7980dfbd3a5fd2da2c7b38e6d5`；tag 可移动，部署必须使用 digest。 |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie@sha256:ffa9a6909478743bc0d0ad74a0540bba05b2986730665aa4ad8b092ec0422553` | `docker.io/library/postgres:19.0-trixie@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8` | 多架构 OCI index；linux/amd64 manifest `sha256:d455254c50c665d80688ad9e17f061fcb1ce9c317a213ef8a3816022f10efd81`，linux/arm64 manifest `sha256:d6722b8662a98955c4eb365a393854d23568af3b2fc2d7ebfbbaaceddb013f12`（同一 tag 的新 rebuild）。DHI catalog 的 debian-13 postgres 当前仅有 15–18，无 19，因此继续使用 Docker Official Image。 |
| MinIO | `cgr.dev/chainguard/minio:latest` + `pull_policy: always`（此前缓存 latest 为 `sha256:d55f7d1f66811a6c43e045dcbda56809e1d7517af3e873db801970799a4a30b1`，`RELEASE.2026-12-14`） | `MINIO_IMAGE=cgr.dev/chainguard/minio@sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7` + `pull_policy: missing` | 多架构 OCI index；linux/amd64 manifest `sha256:5c811a8c8f15acb94880f795e5544b76ef25f83f091327d13be73709b016cf4f`，linux/arm64 manifest `sha256:57d7c649f5be16fb2d92662c03e1cb8143f12995cc33b78ef3e2361ed9b36f51`。Wolfi，`RELEASE.2026-12-21T00-09-29Z`，go1.27.5。Chainguard 仅发布 rolling `latest`/`latest-dev` 与签名 tag，无版本 tag，因此固定 index digest 并人工刷新。 |

MinIO 说明：社区上游 `minio/minio` 和 `minio/mc` 均已归档（`archived`），README 写明不再维护；实际镜像由活跃的 Chainguard 分支 `chainguard-forks/minio` 构建，后续安全修复依赖 Chainguard。许可证为 AGPL-3.0，对外提供服务或分发前由部署方确认合规。镜像内的 `mc` 版本为 `0.20250813.083541`（2025-08-13 旧源码，Go 1.27.5 编译），单独扫描有 5 项发现（见下文）。

### 镜像签名与来源证明（2026-12-26）

- 2026-12-26 用 Docker 官方公钥验证了 `images.lock.env` 中五个 `dhi.io` 锁定 digest 的索引签名（全部按锁定 index digest 验证，不按 tag）：LiteLLM `67285ff3…`、Langfuse `a1de48f9…`、Langfuse Worker `6d9b6789…`、Redis `d58a7f19…`、ClickHouse `53db7bb7…`，五个均通过且签名里的 digest 与锁定值一致。`linux/arm64` 与 `linux/amd64` 子清单由已签名的索引保护（子清单本身没有直接签名，由已签名的索引 digest 和挂在子清单上的证明保护）；**限制**：150 份证明中只有 30 份按内容核对到子清单，其余 120 份仅依据仓库返回的证明列表，未逐份内容核对。
- **边界**：该签名只证明镜像由 Docker 发布且没有被改动，**不代表镜像没有漏洞**。每次更换 digest 都要重新验证。
- **PostgreSQL**：`docker.io/library/postgres:19.0-trixie@sha256:a3b48114…` 有 SBOM 和 SLSA 来源证明（内容对应 arm64 digest），但没有找到签名，不能做密码学验证。
- **限制**：子清单本身没有直接签名（cosign 对子清单报 `no signatures found`），由已签名索引的 digest 和挂在子清单上的证明保护；但 150 份证明中只有 30 份内容核对到子清单，其余 120 份依据仓库返回列表、未逐份内容核对，不能写成全部内容已核对；Docker 的 `definitions` 仓库无法公开访问，构建记录无法独立核对；每个平台各 3 份漏洞类证明未写入公开透明日志，只能用官方公钥验证签名（Docker 文档说明部分证明可能不写入公开日志以保护客户信息）；SLSA 验证摘要由 Docker 签名，不是独立审核结论。
- **可重复验证命令**：Docker 官方 DHI 验证文档见 <https://docs.docker.com/dhi/how-to/verify/>；公钥来自 <https://registry.scout.docker.com/keyring/dhi/latest.pub>，公钥 DER 的 SHA-256 指纹为 `118ba556dd52f4aec67018efd316c285c783cd3e54cc0f4527605715c643887c`（与 Docker GitHub keyring 的 `dhi-latest.pub`、`dhi-2.pub` 一致），可用 `openssl pkey -pubin -in dhi-latest.pub -outform DER | sha256sum`（macOS 用 `shasum -a 256`）核对。本次使用 cosign v3.1.7（2026-12-17 发布）；执行前按官方发布校验和核对二进制。cosign v3.1.7 需要 `--experimental-oci11` 才能检查该签名格式，该参数已被 cosign 标为将来弃用，升级 cosign 后按官方文档核对参数：

  ```sh
  cosign version
  curl -fsSL https://registry.scout.docker.com/keyring/dhi/latest.pub -o dhi-latest.pub
  for ref in \
    dhi.io/litellm@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc \
    dhi.io/langfuse@sha256:a1de48f94d06ccddbffae9eee7c56e270d1a809b73aca077941ad6bf76a791f2 \
    dhi.io/langfuse-worker@sha256:6d9b6789b537d743aedcc6ad0cb87e139e8a85016a2488201bf46dd0e31fdb9b \
    dhi.io/redis@sha256:d58a7f191f272f9414fbc98ea5a24469159cffe8dd1582c59c3c509ae3270360 \
    dhi.io/clickhouse-server@sha256:53db7bb73c653e6c9e927a8f150562750c05d97e738255908eca870f2f459b64; do
    cosign verify --experimental-oci11 --key dhi-latest.pub "$ref" || exit 1
  done
  ```

### 漏洞对比（旧 → 新）

- 扫描环境与工具：2026-12-26，Docker 29.10.2，linux/arm64；Trivy 0.69.3；新漏洞库 Version 2，UpdatedAt `2026-12-26 01:21:17 UTC`；旧漏洞库 UpdatedAt `2026-12-25 13:08:08 UTC`。Python 包另查 OSV API 与 PyPI。扫描命令见本节末尾“Trivy 扫描命令与语言包/rootfs 补扫步骤”。
- 数据状态：旧镜像基线（旧 LiteLLM 398、旧 PostgreSQL 511）已复核；2026-12-26 独立复测在 linux/arm64 上，用旧库得到 231/507/0，改用 2026-12-26 01:21:17 UTC 新库后为 **231/508/0**（LiteLLM 231 = 1/54/105/49/22，PostgreSQL 508 = 2/114/204/155/33，MinIO 系统包和 `minio` = 0，`mc` 另计 5 项；旧库为 LiteLLM 1/54/96/49/31、PostgreSQL 2/114/194/155/42）。严重和高危数量不变，仅 9 个 SQLite 漏洞由未知定为中危、PostgreSQL 新增 ICU 中危 CVE-2026-137326。MinIO 的 0 不含 `mc`（`mc` 另计 5 项）。linux/amd64 未扫描。DHI 五个锁定索引的签名已于 2026-12-26 验证通过，PostgreSQL 只有来源证明、未找到签名（详见上文“镜像签名与来源证明”）；上线前检查项 L-6 已完成。

| 镜像 | 版本/digest（见上表完整值） | CRITICAL | HIGH | MEDIUM | LOW | UNKNOWN | 合计与构成 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| LiteLLM 旧（基线已复核） | 1.110.0-debian13（`sha256:8bdd...`） | 1 | 121 | 154 | 91 | 31 | 398 = Debian 334 + Node 27 + Python 37 |
| LiteLLM 新（2026-12-26 新库独立复测） | 1.115.1-debian13（`sha256:6728...`） | 1 | 54 | 105 | 49 | 22 | 231 = Debian 200 + Node 26 + Python 5 |
| PostgreSQL 旧（基线已复核） | 19.0-trixie（`sha256:ffa9...`） | 2 | 116 | 194 | 157 | 42 | 511 = Debian 445 + gosu 66 |
| PostgreSQL 新（2026-12-26 新库独立复测） | 19.0-trixie（`sha256:a3b4...`） | 2 | 114 | 204 | 155 | 33 | 508 = Debian 442 + gosu 66 |
| MinIO 旧（独立复测，不含 `mc`） | 缓存 latest（`sha256:d55f...`，RELEASE.2026-12-14） | 0 | 0 | 0 | 0 | 0 | 0（Wolfi 27 个包） |
| MinIO 新（独立复测，不含 `mc`） | 固定 digest（`sha256:c993...`，RELEASE.2026-12-21） | 0 | 0 | 0 | 0 | 0 | 0（image 模式 Wolfi 27 个包；另提取 `/usr/bin/minio` rootfs 解析 go1.27.5 为 0） |
| MinIO `mc`（单独扫描） | `0.20250813.083541`，Go 1.27.5 | 0 | 2 | 2 | 0 | 1 | 5（见下文 `mc` 表） |

旧库（2026-12-25 13:08:08 UTC）独立复测结果：LiteLLM 231 = 1/54/96/49/31，PostgreSQL 507 = 2/114/194/155/42，MinIO 0；严重/高危数量与编号均不变。PostgreSQL 新增的 ICU 中危 CVE-2026-137326 需要少见的 `x11-compound-text` 字符转换器，推测本项目碰不到。

关键修复：

- LiteLLM：openssl/libssl3t64 3.5.7-1~deb13u3 → 3.5.10-1~deb13u1；libc6 2.41-12+deb13u4 → u6；krb5 1.21.3-5+deb13u1 → u2；libzstd1 1.5.7+dfsg-1+deb13u0 → u1；pypdf 7.1.0 → 7.4.2（OSV 修复 7.2.0）；semver 3.1.2 → 3.2.2（OSV 修复 3.1.3）；filelock 4.2.12 → 4.7.0（OSV 修复 4.3.0）；minimatch 11.0.1 → 11.0.8（移除旧 HIGH/MEDIUM，新出现 LOW CVE-2026-141514，fixed 11.0.10）。
- PostgreSQL：passwd/login.defs 1:4.17.4-2 → 1:4.17.5-0+deb13u1，修复 HIGH CVE-2026-150246 与 LOW CVE-2026-135901；新增中危 ICU CVE-2026-137326；libxml2 CRITICAL CVE-2026-6653、gosu CRITICAL CVE-2025-68121 + 29 HIGH 仍在。
- MinIO：系统包和 `minio` 新旧均未匹配到已知漏洞（新镜像的 0 不含 `mc`；`mc` 单独扫描 5 项，见下文）；旧缓存 latest 为 RELEASE.2026-12-14，新固定 digest 为 RELEASE.2026-12-21。上游与许可证说明见上文。

### LiteLLM 1.110.0 旧版公告与迁移/回滚风险

- 1.110.0 命中 31 条 LiteLLM 官方公告（2 条严重、13 条高危），包括 `GHSA-pr9m-xfj5-j534`（严重，不登录就能取得管理员权限）、`GHSA-6g5v-v6mm-qqfv`（严重，任意虚拟密钥可读到网关凭据）和 `GHSA-w3rf-r5cc-8jcg`（高危，任意虚拟密钥可变为管理员并执行容器命令）；1.115.1 已修复这些公告。1.115.1 唯一匹配的 `GHSA-mpqq-3cc5-fgh2` 是公告范围写法造成的误匹配，实际修复于 1.86.3。本项目启用数据库且未关闭花费日志，符合第一条和第三条的前提（可触达性为推测，未做攻击验证）。Trivy 镜像计数不含这些官方公告。升级是安全收益，不要回滚到 1.110.0 对外服务；必须回滚时先恢复升级前备份并隔离网关，步骤与风险见 [LiteLLM 迁移与回滚 runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md)。
- 迁移与破坏性自动迁移：1.115.1 网关进程在稳定约一小时后会自动执行破坏性迁移，`DISABLE_SCHEMA_UPDATE=true` 只管 Prisma schema update，管不到它；`deploy/compose/compose.yaml` 已为网关设置 `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true`（见 `tests/test_llmops.py` 渲染断言），`litellm-migrate` 仅执行显式迁移。Prisma 迁移目录从 233 个增至 286 个，另有 1 个破坏性 SQL（共 287 个迁移名）。2026-12-26 已在隔离环境按 runbook 完成“备份 → 停旧网关 → 迁移 → 新网关验证 → 恢复备份到全新 PostgreSQL 卷 → 旧版验证”演练：合成数据/虚拟密钥/用量记录完整，迁移后无现有表或核心列丢失，恢复后的数据与升级前快照一致；为观察自动迁移把 quiet window 缩短到最小 180s 并观察 210s，未执行破坏性迁移且 `LiteLLM_DestructiveMigration` 保持 0 行。演练未等满默认 3600s、未做开启开关的对照、未调用外部真实模型（仅本地 stub）、未验证 Redis/Langfuse/L3/GPU/amd64；并发现 1.110.0 升级后的旧库已存在 `LiteLLM_DailyTeamSpend_team_id_date_api_key_model_custom_ll_key` 索引且无 `dimensions_key`，在该直接升级路径上该破坏性 SQL 主要只会登记迁移记录，开关仍作为纵深防御保留。详见 runbook。

### 未修复/无修复版 CRITICAL/HIGH 及重点 MED 清单与缓解

以下依据 2026-12-26 Trivy 新库结果、DHI 官方 `docker-hardened-images/advisories` 厂商声明（对应镜像内的确切包版本，未逐二进制比对）、OSV/PyPI 查询与源码检查整理；完整清单可用下方 Trivy 命令重新生成。表中“未验证”均指实际利用和项目内实际可达性未验证，不据此推断安全。

**LiteLLM 镜像（DHI 厂商声明）**：LiteLLM 镜像中的 22 个 Debian 包高危 CVE，DHI 官方声明 **18 个已修、2 个不受影响，仅 `CVE-2026-54369` 和 `CVE-2026-16742` 仍受影响**。这是厂商声明（对应镜像内确切包版本），未逐二进制比对。PostgreSQL 镜像的 Debian 包没有这些 DHI 补丁，仍是 Trivy 报告状态，见下表。

| 编号（严重级别） | 所在组件（镜像） | 本项目可达性及依据 | 现有缓解措施 |
| --- | --- | --- | --- |
| CVE-2026-120506 CRITICAL；CVE-2026-111182、CVE-2026-111186 HIGH；另 MED CVE-2026-111189 | orjson 3.13.0（LiteLLM，Python 包） | **推测不可触达，未用真实请求验证**。1.115.1 依赖声明为 `meteorjson>=3.13.0`，源码请求解析使用 meteorjson（`http_parsing_utils.py:10`），源码 0 处导入 orjson；但 FastAPI 启动时会加载 orjson（独立实测导入 `litellm.proxy.proxy_server` 后 orjson 与 meteorjson 均已加载，来源 `fastapi/responses.py:34`）。只有 `ORJSONResponse.render()` 会调用 orjson；镜像内 100 条顶层路由及本仓库均未发现使用 `ORJSONResponse` 的代码（本仓库新增守护测试禁止 `ORJSONResponse`/直接 `orjson` 引用）。实际利用未验证；未发现已安装包声明依赖 orjson，但有 57 个包元数据为空或未查到 | 网关只绑定 `127.0.0.1:4000`、只对可信调用方开放、使用受限虚拟密钥并保持网关网络隔离；默认不设全局请求配额或请求大小限制，速率需逐密钥配置。监控 DHI catalog/PyPI/OSV，修复版发布后更新 `LITELLM_IMAGE` digest；不要在仓库或镜像配置中使用 `ORJSONResponse` 或 orjson |
| GHSA-qqhf-38q8-r27p、GHSA-qrww-563p-hxwh、GHSA-42ff-wvjr-wm4m（均为 MED） | meteorjson 3.13.0（LiteLLM，Python 包） | 三条中危公告尚无修复版。需要特殊 Python 对象，普通 JSON 请求不能直接构造（推测）；实际利用未验证。它是 Trail of Bits 的临时替代项目，维护承诺至 2027-05-31；持续监控 | 保持网关 loopback/可信调用方/网络隔离；监控 PyPI/OSV/DHI，修复版发布后更新 `LITELLM_IMAGE` digest |
| CVE-2026-6653 CRITICAL；CVE-2026-74860、CVE-2026-86138、CVE-2026-86140、CVE-2026-86142、CVE-2026-86143、CVE-2026-86144 HIGH | libxml2 2.12.7+dfsg+really2.9.14-2.1+deb13u3（PostgreSQL） | **有条件可触达**；漏洞本身未做触发测试。任何能执行 SQL 的账号都可能触发，普通非超级用户实测可调用 `xmlparse`、`xpath` 等 XML 函数，**非超级用户不能阻止**；86142 需要 XPointer，86144 需 XInclude、74860 需 Python 绑定（推测不可触达）。主库只在 internal `database` 网络、无宿主端口，应用账号非超级用户，触达条件较高但不能算不可触达；Langfuse Web/Worker 使用非超级用户 `langfuse_app`，数据库引导超级用户 `langfuse` 仅用于 `lf-db` 初始化和 `lf-db-init` 升级，且 `lf-db` 已降权为非 root、无 capability、禁止提权，但 libxml2 漏洞本身仍可由任何能执行 SQL 的角色触发 | 限制 DB 访问面、不要将不可信 XML 送入 SQL；关注 Debian/libxml2 修复并随官方镜像 digest 更新，更强隔离需另行评估裁剪/禁用 XML 支持；Langfuse 后端配置与验证见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md) |
| CVE-2026-119373、CVE-2026-119374、CVE-2026-119379、CVE-2026-119586、CVE-2026-154739、CVE-2026-154740 HIGH | libsqlite3-0 / sqlite3 3.46.1-7+deb13u2（LiteLLM 3.46.1-7+deb13u2+dhi10、PostgreSQL 3.46.1-7+deb13u2） | LiteLLM 镜像：DHI 声明 5 个已修（119373、119374、119379、154739、154740）、1 个不受影响（119586）。L3 任务服务使用 SQLite（`control-plane/tasks/store.py` 直接使用 `sqlite3`），但只执行固定的参数化语句，不使用 FTS5、session 或 `.recover`；相关 DHI 声明已修或不受影响。PostgreSQL 镜像的 Debian 包未打补丁，但 PostgreSQL 不用 SQLite 存数据（不可触达，推测）；实际利用未验证 | LiteLLM 侧随 DHI 镜像更新；PostgreSQL 侧保持最小权限与网络隔离（主库与 Langfuse 后端均已配置 `cap_drop`/`no-new-privileges` 和非 root，Langfuse 账号设计见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md)），等待上游镜像更新 |
| CVE-2026-113351、CVE-2026-115506、CVE-2026-117610、CVE-2026-118370、CVE-2026-137992 HIGH | libexpat1 2.9.0-1~deb13u1+dhi6（LiteLLM） | LiteLLM 有少量 XML 解析；DHI 声明 5 个 expat 高危均已修复（厂商声明，未逐二进制比对） | 随 DHI 镜像更新并保持网络隔离 |
| CVE-2026-76642、CVE-2026-78408、CVE-2026-78409、CVE-2026-78410 HIGH | libuuid1 2.41.5-0+deb13u1+dhi5（LiteLLM）；util-linux 组（PostgreSQL） | LiteLLM 镜像只有 `libuuid1`，不含挂载工具；DHI 声明 76642、78408、78410 已修，78409 不受影响。PostgreSQL 镜像未打补丁；主库与 Langfuse `lf-db` 均已非 root、`cap_drop`/`no-new-privileges` 生效，推测不可触达 | DHI 侧已修；PostgreSQL 随官方镜像重建更新，主库与 Langfuse 后端保持容器限制（配置见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md)） |
| CVE-2026-137717、CVE-2026-144713、CVE-2026-144715 HIGH | krb5 组（LiteLLM DHI +dhi3；PostgreSQL 同版本组） | LiteLLM：DHI 声明均已修。PostgreSQL：未打补丁，但使用密码认证（`compose.yaml` 中只有主库 `postgres` 显式设置 `POSTGRES_HOST_AUTH_METHOD=scram-sha-256` 与 `POSTGRES_INITDB_ARGS`；Langfuse `lf-db` 未设置该变量，沿用镜像默认的网络 SCRAM 认证，容器内本机 127.0.0.1/::1/本地 socket 为 trust），不运行 KDC/kadmind，不可触达 | 随上游镜像更新，保持网络隔离 |
| CVE-2026-146838 HIGH | libc6 组（LiteLLM 2.41-12+deb13u6+dhi3；PostgreSQL 同版本组） | LiteLLM：DHI 声明已修。PostgreSQL：未打补丁，需要少见字符集转换，且 PostgreSQL 有自己的编码转换表，推测不可触达 | 随上游镜像更新，保持网络隔离 |
| CVE-2025-69720 HIGH | ncurses/tinfo（LiteLLM +dhi6；PostgreSQL 同版本组） | LiteLLM：DHI 声明已修。PostgreSQL：未打补丁，只涉及 `infocmp` 工具，不可触达 | 随上游镜像更新，保持网络隔离 |
| CVE-2026-54369 HIGH | libacl1（LiteLLM 2.3.2-2+deb13u0+dhi2；PostgreSQL 2.3.2-2+b1） | LiteLLM：DHI 声明仍受影响；需要高权限程序处理攻击者路径，网关非 root 且禁止提权，推测不可触达。PostgreSQL 未打补丁；主库与 Langfuse `lf-db` 均已非 root、无 capabilities、禁止提权，推测不可触达 | 等待 DHI 与官方镜像更新；主库与 Langfuse 后端保持容器限制（见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md)） |
| CVE-2026-16742 HIGH | systemd/libsystemd0 组（LiteLLM +dhi3；PostgreSQL 同版本组） | LiteLLM：DHI 声明仍受影响；需要运行 `systemd-homed`，不可触达。PostgreSQL 未打补丁，同样不运行对应服务 | 等待 DHI 与官方镜像更新，保持网络隔离 |
| tar 7.5.21（18 HIGH，另 1 MED）及 promzard、http-cache-semantics | LiteLLM，Node/npm 工具链 | 这些包位于 `nodejs_wheel/lib/node_modules/npm/` 自带目录，网关源码没有调用 npm；禁止在运行容器内执行 npm。tar：`CVE-2026-140118` 等 18 个 HIGH（140118 在 DHI 仍受影响；140239 已有内置防护；其余 16 个未逐一查 DHI 状态）；promzard 3.0.1（`CVE-2026-127109`，仍受影响）；http-cache-semantics 4.2.0（`CVE-2026-93750`，仍受影响）。实际利用未验证 | 不要在该容器里运行 npm，保持最小权限与网络隔离，随 DHI 镜像更新（tar 上游修复 8.0.2、http-cache-semantics 4.3.0，promzard 暂无修复版） |
| CVE-2026-24882、CVE-2026-91094、CVE-2026-9538 HIGH | gnupg 组、dpkg 1.22.22、perl 组（PostgreSQL） | 不可触达：需要运行 `tpm2daemon` 或在容器里解开恶意源码包/tar 包 | 随官方镜像更新，保持最小权限与网络隔离 |
| CVE-2026-137940 MED | Pillow 13.0.0（LiteLLM，OSV 无修复版） | 该漏洞仅涉及 `ImageMath`，LiteLLM 未使用；但 Ollama 图片请求会调用 Pillow 的其他功能（`llms/ollama/common_utils.py:100`），所以“未启用图片处理”不能当作防护。项目内实际可达性未验证 | 修复前不要向网关开放不可信图片/多模态输入；随 DHI 镜像更新 |

上述依赖容器最小权限、`cap_drop: [ALL]` 与 `no-new-privileges` 的缓解适用于网关、主库和 Langfuse 后端：六个 Langfuse 服务及两个初始化任务均已非 root、丢弃全部 capability、禁止提权并设置资源限制；Langfuse Web/Worker 使用受限 PostgreSQL、MinIO 和 ClickHouse 账号（`default` ClickHouse 用户仅本机）。配置、账号设计和验证记录集中见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md)，这里不再引用会漂移的 `compose.yaml` 行号；PostgreSQL libxml2 等镜像包风险仍按上表保留。

#### PostgreSQL gosu 1.20（Go 1.24.6 stdlib）

`CVE-2025-68121` CRITICAL + 29 个 HIGH（CVE-2025-61726、CVE-2025-61729；CVE-2026-25679、27145、32280、32281、32283、33811、33814、33818、39820、39821、39822、39836、42499、42504、56853、56858、56859、56860、56862、78667、78669、97031、97044、97048、97049、97053、111943）。Trivy 显示 Go 1.24.11–1.24.13、1.25.x、1.26.x 等有修复版本；Docker Official Image 尚未重建 gosu（gosu 二进制版本 1.20；Go 1.24.6 是 Trivy 报告 stdlib 的版本）。实际利用未验证：gosu 只切换用户并执行程序，不使用受影响的网络和 TLS 功能，**不可触达**。主库与 Langfuse `lf-db` 均以 `user: "999:999"` 直接启动，**不执行 gosu**；`lf-db` 的 1 号进程 CapEff/CapBnd 为 0、NoNewPrivs=1，`docker exec` 默认进入非 root；Langfuse Web/Worker 使用非超级用户 `langfuse_app`，数据库引导超级用户 `langfuse` 仅用于初始化和升级。现有缓解：主库与 `lf-db` 均启用 `cap_drop: [ALL]`、`no-new-privileges` 与最小挂载（详见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md)）。等待官方镜像重建后更新 `POSTGRES_IMAGE` digest。

### MinIO 与 `mc`

- MinIO 社区上游 `minio/minio` 与 `minio/mc` 已归档，不再维护；当前镜像来自 Chainguard 分支 `chainguard-forks/minio`，后续修复依赖 Chainguard；许可证为 AGPL-3.0，对外提供服务或分发前由部署方确认合规。
- Trivy 对 MinIO 镜像（系统包和提取的 `/usr/bin/minio`，Go 1.27.5）未匹配到已知漏洞，计数为 0；扫描器可能匹配不到 MinIO 原项目的公告，不能据此认为没有漏洞。
- 镜像内 `/usr/bin/mc` 版本 `0.20250813.083541`（源码提交 `7394ce0dd2a8…`，提交时间 2025-08-13，Go 1.27.5 编译；构建信息标有 `vcs.modified=true`），原扫描漏掉了该文件；单独扫描得到 5 项（2 高、2 中、1 未知），旧漏洞库结果相同：

| 编号 | 级别 | 依赖 | 修复版本 | 本项目触达 |
| --- | --- | --- | --- | --- |
| CVE-2026-78661 | 高 | `golang.org/x/net` 0.60.0 | 0.62.0 | 不可触达（推测）：要解析恶意 HTML |
| CVE-2026-97044 | 高 | `golang.org/x/net` 0.60.0 | 0.64.0 | 不可触达（推测）：要处理恶意长域名，健康检查只连本机 |
| CVE-2026-97045 | 中 | `golang.org/x/net` 0.60.0 | 0.62.0 | 不可触达（推测）：HTML 处理 |
| CVE-2026-97047 | 中 | `golang.org/x/net` 0.60.0 | 0.64.0 | 需要连接恶意服务端 |
| GO-2026-5932 | 未知 | `golang.org/x/crypto` 0.57.0 | 0.58.1 开发版 | 未确认 `mc` 是否调用这个旧 OpenPGP 包 |

本仓库只在 `lf-minio` 的健康检查中使用 `mc ready local`（本机检查），`mc` 不在网关请求路径中；**不要用 `mc` 连接不可信地址**。

### Trivy 扫描命令与语言包/rootfs 补扫步骤

先更新漏洞库，再按 digest 扫描（基线对比时对旧 lock digest 各扫一次；示例为三个更新后的镜像）：

```sh
trivy image --download-db-only
trivy image --scanners vuln --format json dhi.io/litellm@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc > /tmp/litellm-image.json
trivy image --scanners vuln --format json docker.io/library/postgres@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8 > /tmp/postgres-image.json
trivy image --scanners vuln --format json cgr.dev/chainguard/minio@sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7 > /tmp/minio-image.json
```

**注意点（LiteLLM 1.115.1 语言包漏扫）**：新镜像的 Python/Node 文件归属 Debian 包 `litellm=1.115.1-0`（`/var/lib/dpkg/info/litellm.list` 含 orjson、node_modules 等）。Trivy 0.69.3 的 `image` 模式会跳过被 OS 包拥有的语言文件，输出 `Number of language-specific files num=0`，只报告 Debian 200 项。必须额外提取 `/usr/lib/litellm/lib/python3.13/site-packages` 中的 `.dist-info/METADATA` 与 `node_modules/package.json`，运行 `trivy rootfs`：独立复测得到 Python 5（orjson 4 + pillow 1）与 Node 26，再与 Debian 200 合并为 231（新库 `2026-12-26 01:21:17 UTC` 下严重级别为 1/54/105/49/22；旧库为 1/54/96/49/31）。仅运行 `trivy image` 会漏报新镜像的 orjson 严重漏洞。

重新验证步骤（最小复核命令示意；使用临时目录并在结束后清理）：

```sh
mkdir -p /tmp/litellm-lang
docker run --rm --network none --read-only --entrypoint /opt/litellm/bin/python \
  dhi.io/litellm@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc -c '
import os, sys, tarfile
base = "/usr/lib/litellm/lib/python3.13/site-packages"
out = tarfile.open(fileobj=sys.stdout.buffer, mode="w|")
for root, dirs, files in os.walk(base):
    if root.endswith(".dist-info") and "METADATA" in files:
        path = os.path.join(root, "METADATA")
        out.add(path, arcname=os.path.relpath(path, base))
    if "node_modules" in root.split(os.sep):
        for name in files:
            if name == "package.json":
                path = os.path.join(root, name)
                out.add(path, arcname=os.path.relpath(path, base))
out.close()
' | tar -xf - -C /tmp/litellm-lang
trivy rootfs --scanners vuln --format json /tmp/litellm-lang > /tmp/litellm-lang.json
```

合并计数前先确认 `trivy image` JSON 中没有 `python-pkg`/`node-pkg` target；若 Trivy 升级后已包含，应按包名+漏洞 ID 去重而不是直接相加。合并思路示例（新库独立复测得到 LiteLLM 新镜像 231 项：CRITICAL 1 / HIGH 54 / MEDIUM 105 / LOW 49 / UNKNOWN 22；旧库为 96/31 的中危/未知分布）：

```sh
python3 - <<'PY'
import json
from collections import Counter
counts = Counter()
for path in ("/tmp/litellm-image.json", "/tmp/litellm-lang.json"):
    report = json.load(open(path))
    for result in report.get("Results", []):
        for vuln in result.get("Vulnerabilities") or []:
            counts[vuln["Severity"]] += 1
print({k: counts.get(k, 0) for k in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")})
PY
```

MinIO 除 `trivy image` 外，也可将 `/usr/bin/minio` 提取到临时目录后运行 `trivy rootfs --scanners vuln --format json`，核对 Go buildinfo（go1.27.5）结果：

```sh
mkdir -p /tmp/minio-bin/usr/bin
docker run --rm --network none --read-only --entrypoint /bin/sh \
  cgr.dev/chainguard/minio@sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7 \
  -c 'cat /usr/bin/minio' > /tmp/minio-bin/usr/bin/minio
trivy rootfs --scanners vuln --format json /tmp/minio-bin
```

`mc` 不在 `trivy image` 的结果中，单独按下面步骤提取扫描（不运行 `mc`，结束后清理临时目录和容器）：

```sh
mkdir -p /tmp/minio-mc/usr/bin
mc_container=$(docker create cgr.dev/chainguard/minio@sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7)
docker cp "$mc_container:/usr/bin/mc" /tmp/minio-mc/usr/bin/mc
docker rm "$mc_container" >/dev/null
trivy rootfs --scanners vuln --format json /tmp/minio-mc
go version -m /tmp/minio-mc/usr/bin/mc
```

2026-12-26 独立复测在 linux/arm64 完成：Compose 渲染（含 MinIO 服务）、`guardrails-check`、`kya-check`、`l3-check` 与全量 Python 单测通过；新库 Trivy 重扫为 231/508/0（不含 `mc`，`mc` 另计 5 项），旧库为 231/507/0，严重/高危数量不变。DHI 五个锁定索引的签名已于 2026-12-26 按锁定 digest 验证通过，arm64/amd64 子清单由已签名索引保护（子清单本身无直接签名）；该签名只证明镜像由 Docker 发布且未被改动，不代表没有漏洞；PostgreSQL 有 SBOM/SLSA 来源证明但未找到签名，不能做密码学验证；每次更换 digest 都要重新验证（命令见上文“镜像签名与来源证明”，L-6 已完成）。仍待验证：linux/amd64 未扫描或运行；鉴权/缓存/限流；真实推理、MCP/Moonshot、LiteLLM 网关到 Langfuse 的 `langfuse-smoke`/完整 OPC 栈（含 Ollama）；候选镜像对比。Langfuse 完整六服务栈的隔离演练（旧卷升级、备份回滚、账号加固、网页登录与数据核对）已于 2026-12-26 在 arm64 完成，见 [LANGFUSE-HARDENING.md](LANGFUSE-HARDENING.md) 5.1/5.2 节。1.110.0 数据迁移和回滚已按 [迁移与回滚 runbook](../../llmops/routing/litellm/MIGRATION-ROLLBACK.md) 在隔离环境演练（缩短 quiet window 到 180s 观察 210s，未等满默认 3600s，合成数据/本地 stub，未做开启开关的对照）；相关验证记录见 `deploy/compose/README.md` 的 Recorded validation。该演练早于现在的 `upgrade.sh` 工具，工具的限制见 runbook。

## Optional Moonshot connector

The [evaluation image](../../evaluation/moonshot/Dockerfile) uses digest-pinned Python 3.11 builder and runtime stages selected by build args: official `docker.io/library/python:3.11-slim-trixie` by default, or the DHI Python 3.11 Debian 13 images when `SOVEREIGNAI_IMAGES=dhi`. Its build context excludes private deployment files. The image installs a slim hashed lock with `pip install --no-deps --require-hashes`, omits unused Moonshot dataset/web/CLI packages, verifies all locked imports during the build, and verifies the pinned upstream connector checksum. To update dependencies, regenerate the lock with the command recorded at the top of `requirements.txt` (documented in [usage](../../evaluation/moonshot/README.md)), review changes and build on target platforms. The one-shot service runs as 65532 on the internal evaluation network with a read-only root filesystem and temporary scratch space.
