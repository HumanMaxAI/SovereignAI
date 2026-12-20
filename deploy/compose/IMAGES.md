# LLMOps image inventory

[images.lock.env](images.lock.env) is the authoritative image selection file. LiteLLM, Ollama, Redis and vLLM use DHI. The PostgreSQL 19.0 Debian 13 tags were unavailable in the DHI registry during this upgrade, so the database and role initializer share the [Docker Official Image](https://hub.docker.com/_/postgres). Its locked OCI index includes linux/amd64 and linux/arm64. Recheck DHI availability on updates and validate UID, volume ownership, initialization and backup behavior before switching.

| Component | Selected tag | Runtime contract |
| --- | --- | --- |
| LiteLLM | `dhi.io/litellm:1.110.0-debian13` | Nonroot; port 4000; Python `/opt/litellm/bin/python` |
| Ollama | `dhi.io/ollama:0.40.13-debian13` | Nonroot; `/usr/bin/ollama`; CPU; persistent `/home/ollama` |
| vLLM | `dhi.io/vllm-openai:0.33.0-debian13` | Nonroot; `vllm serve`; NVIDIA/CUDA 13.0; Python `/opt/venv/bin/python`; cache `/home/nonroot/.cache` |
| Redis | `dhi.io/redis:8.10.5-debian13` | UID/GID 65532, internal port 6379, redis-server and redis-cli, ephemeral counters |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie` | UID/GID 999; internal port 5432; persistent `/var/lib/postgresql`; bundled `psql`, `pg_dump`, and `pg_isready` |

The optional Langfuse overlay shares the above Redis and PostgreSQL images.
Web and Worker use DHI 4.101.0-debian13, ClickHouse uses DHI 26.11.25-debian13.
Their index digests and the updated Redis digest come from the Docker Hub DHI
catalog. Runtime acceptance is pending. MinIO uses Chainguard outside DHI (ELS required).

Historical verification: LiteLLM, Ollama, and PostgreSQL startup, CPU inference, database migrations, virtual keys, persistence across container recreation, and logical database backup/restore were verified on linux/arm64 through Docker Desktop on 2026-11-21. vLLM GPU execution remains unverified. Multi-platform image availability does not imply GPU acceleration on every host.

For updates, inspect the image manifests/runtime definition, review SBOMs, signatures/attestations and scan results, update exact digests, and run configuration tests plus live inference checks. Internal mirrors must preserve artifact digests and runtime contracts. Credentials are required for DHI pulls; see [DHI usage](https://docs.docker.com/dhi/how-to/use/).

Official runtime definitions: [LiteLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/litellm/debian-13/1.yaml), [Ollama](https://github.com/docker-hardened-images/catalog/blob/main/image/ollama/debian-13/0.yaml), and [vLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/vllm-openai/debian-13/0.33.yaml).

## Optional Moonshot connector

The [evaluation image](../../evaluation/moonshot/Dockerfile) uses digest-pinned DHI Python 3.11 Debian 13 builder and runtime stages. Its build context excludes private deployment files. The image installs hashed binary dependencies and verifies the pinned upstream connector checksum. To update dependencies, regenerate the lock with the command recorded at the top of `requirements.txt`, review changes and build on target platforms. The one-shot service runs as 65532 on the internal evaluation network with a read-only root filesystem and temporary scratch space. See [usage](../../evaluation/moonshot/README.md).
