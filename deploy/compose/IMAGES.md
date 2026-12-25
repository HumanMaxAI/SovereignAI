# LLMOps image inventory

[images.lock.env](images.lock.env) is the authoritative image selection file. LiteLLM, Ollama, Redis and vLLM use DHI. The PostgreSQL 19.0 Debian 13 tags were unavailable in the DHI registry during this upgrade, so the database and role initializer share the [Docker Official Image](https://hub.docker.com/_/postgres). Its locked OCI index includes linux/amd64 and linux/arm64. Recheck DHI availability on updates and validate UID, volume ownership, initialization and backup behavior before switching.

All locked references are multi-platform OCI index digests, not single-platform manifest digests. Tags can move upstream even when the version in the tag is unchanged, so keep the digest pins and update them deliberately.

| Component | Selected tag | Runtime contract |
| --- | --- | --- |
| LiteLLM | `dhi.io/litellm:1.115.1-debian13` | Nonroot; port 4000; Python `/opt/litellm/bin/python` |
| Ollama | `dhi.io/ollama:0.40.13-debian13` | Nonroot; `/usr/bin/ollama`; CPU; persistent `/home/ollama` |
| vLLM | `dhi.io/vllm-openai:0.33.0-debian13` | Nonroot; `vllm serve`; NVIDIA/CUDA 13.0; Python `/opt/venv/bin/python`; cache `/home/nonroot/.cache` |
| Redis | `dhi.io/redis:8.10.5-debian13` | UID/GID 65532, internal port 6379, redis-server and redis-cli, ephemeral counters |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie` | UID/GID 999; internal port 5432; persistent `/var/lib/postgresql`; bundled `psql`, `pg_dump`, and `pg_isready` |

The optional Langfuse overlay shares the above Redis and PostgreSQL images.
Web and Worker use DHI 4.101.0-debian13, ClickHouse uses DHI 26.11.25-debian13.
Their index digests and the updated Redis digest come from the Docker Hub DHI
catalog. Runtime acceptance is pending. MinIO uses Chainguard outside DHI (ELS
required). Chainguard publishes only rolling `latest` and `latest-dev` tags for
MinIO, so `images.lock.env` pins its multi-platform index digest and `lf-minio`
uses `pull_policy: missing`.

Pinned index digests and their platform manifests for the updated images:

| Image | Index digest | linux/amd64 | linux/arm64 |
| --- | --- | --- | --- |
| LiteLLM 1.115.1-debian13 | `sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc` | `sha256:98473a45629dc5f2a3d02d046cdba6ae6d7f6ca0ec7ce8d3e4fa0cbe80a2c9f5` | `sha256:90fa333c5605fa1ed100dd28aee7df006e14f8cc6b298d4a012501bfb9cd9f81` |
| PostgreSQL 19.0-trixie | `sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8` | `sha256:d455254c50c665d80688ad9e17f061fcb1ce9c317a213ef8a3816022f10efd81` | `sha256:d6722b8662a98955c4eb365a393854d23568af3b2fc2d7ebfbbaaceddb013f12` |
| MinIO (Chainguard) | `sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7` | `sha256:5c811a8c8f15acb94880f795e5544b76ef25f83f091327d13be73709b016cf4f` | `sha256:57d7c649f5be16fb2d92662c03e1cb8143f12995cc33b78ef3e2361ed9b36f51` |

Historical verification: LiteLLM, Ollama, and PostgreSQL startup, CPU inference, database migrations, virtual keys, persistence across container recreation, and logical database backup/restore were verified on linux/arm64 through Docker Desktop on 2026-11-21. vLLM GPU execution remains unverified. Multi-platform image availability does not imply GPU acceleration on every host.

The 2026-12-26 image update (LiteLLM 1.115.1-debian13, the refreshed PostgreSQL 19.0-trixie digest, and the pinned Chainguard MinIO digest) was checked on linux/arm64 through Compose rendering, `guardrails-check`, `kya-check`, `l3-check`, and a temporary MinIO container health check; linux/amd64 runtime execution was not re-run in this workspace. The updated LiteLLM image still bundles orjson 3.13.0 and the PostgreSQL image still includes libxml2 without upstream fixes as of that date; keep the gateway and database on trusted, isolated networks and update the digests again when fixes are available.

For updates, inspect the image manifests/runtime definition, review SBOMs, signatures/attestations and scan results, update exact digests, and run configuration tests plus live inference checks. Internal mirrors must preserve artifact digests and runtime contracts. Credentials are required for DHI pulls; see [DHI usage](https://docs.docker.com/dhi/how-to/use/).

Official runtime definitions: [LiteLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/litellm/debian-13/1.yaml), [Ollama](https://github.com/docker-hardened-images/catalog/blob/main/image/ollama/debian-13/0.yaml), and [vLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/vllm-openai/debian-13/0.33.yaml).

## Optional Moonshot connector

The [evaluation image](../../evaluation/moonshot/Dockerfile) uses digest-pinned DHI Python 3.11 Debian 13 builder and runtime stages. Its build context excludes private deployment files. The image installs hashed binary dependencies and verifies the pinned upstream connector checksum. To update dependencies, regenerate the lock with the command recorded at the top of `requirements.txt`, review changes and build on target platforms. The one-shot service runs as 65532 on the internal evaluation network with a read-only root filesystem and temporary scratch space. See [usage](../../evaluation/moonshot/README.md).
