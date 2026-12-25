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

The 2026-12-26 image update (LiteLLM 1.115.1-debian13, the refreshed PostgreSQL 19.0-trixie digest, and the pinned Chainguard MinIO digest) was checked on linux/arm64 through Compose rendering, `guardrails-check`, `kya-check`, `l3-check`, and a temporary MinIO container health check; linux/amd64 runtime execution was not re-run in this workspace. The updated LiteLLM image still bundles orjson 3.13.0 and the PostgreSQL image still includes libxml2 without upstream fixes as of that date; keep the gateway and database on trusted, isolated networks and update the digests again when fixes are available. See the audit summary below for the digest/severity comparison, unfixed findings, mitigations, and Trivy scanning caveats.

For updates, inspect the image manifests/runtime definition, review SBOMs, signatures/attestations and scan results, update exact digests, and run configuration tests plus live inference checks. Internal mirrors must preserve artifact digests and runtime contracts. Credentials are required for DHI pulls; see [DHI usage](https://docs.docker.com/dhi/how-to/use/).

Official runtime definitions: [LiteLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/litellm/debian-13/1.yaml), [Ollama](https://github.com/docker-hardened-images/catalog/blob/main/image/ollama/debian-13/0.yaml), and [vLLM](https://github.com/docker-hardened-images/catalog/blob/main/image/vllm-openai/debian-13/0.33.yaml).

## 2026-12-26 镜像更新与漏洞对比审计摘要

本节记录 2026-12-26 基于 `main` `8b146276` 的镜像更新与漏洞评估，作为仓库内可审计摘要保留。镜像引用与 digest 以 `images.lock.env` 为准；详细交付与独立复测记录见 2026-12-26 交付报告。

### 镜像更新对比

| 镜像 | 更新前 | 更新后 | digest 类型与多架构说明 |
| --- | --- | --- | --- |
| LiteLLM | `dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6` | `dhi.io/litellm:1.115.1-debian13@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc` | 多架构 OCI index；linux/amd64 manifest `sha256:98473a45629dc5f2a3d02d046cdba6ae6d7f6ca0ec7ce8d3e4fa0cbe80a2c9f5`，linux/arm64 manifest `sha256:90fa333c5605fa1ed100dd28aee7df006e14f8cc6b298d4a012501bfb9cd9f81`。旧 tag `1.110.0-debian13` 在 2026-12-26 检查时已漂移到另一个 index digest `sha256:da8331f26a1f7a5729e17738e4f38804fe99ac7980dfbd3a5fd2da2c7b38e6d5`；tag 可移动，部署必须使用 digest。 |
| PostgreSQL | `docker.io/library/postgres:19.0-trixie@sha256:ffa9a6909478743bc0d0ad74a0540bba05b2986730665aa4ad8b092ec0422553` | `docker.io/library/postgres:19.0-trixie@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8` | 多架构 OCI index；linux/amd64 manifest `sha256:d455254c50c665d80688ad9e17f061fcb1ce9c317a213ef8a3816022f10efd81`，linux/arm64 manifest `sha256:d6722b8662a98955c4eb365a393854d23568af3b2fc2d7ebfbbaaceddb013f12`（同一 tag 的新 rebuild）。DHI catalog 的 debian-13 postgres 当前仅有 15–18，无 19，因此继续使用 Docker Official Image。 |
| MinIO | `cgr.dev/chainguard/minio:latest` + `pull_policy: always`（此前缓存 latest 为 `sha256:d55f7d1f66811a6c43e045dcbda56809e1d7517af3e873db801970799a4a30b1`，`RELEASE.2026-12-14`） | `MINIO_IMAGE=cgr.dev/chainguard/minio@sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7` + `pull_policy: missing` | 多架构 OCI index；linux/amd64 manifest `sha256:5c811a8c8f15acb94880f795e5544b76ef25f83f091327d13be73709b016cf4f`，linux/arm64 manifest `sha256:57d7c649f5be16fb2d92662c03e1cb8143f12995cc33b78ef3e2361ed9b36f51`。Wolfi，`RELEASE.2026-12-21T00-09-29Z`，go1.27.5。Chainguard 仅发布 rolling `latest`/`latest-dev` 与签名 tag，无版本 tag，因此固定 index digest 并人工刷新。 |

### 漏洞对比（旧 → 新）

- 扫描日期：2026-12-26（本地时间）；环境：Docker 29.10.2，linux/arm64；工具：Trivy 0.69.3；漏洞库 Version 2，UpdatedAt `2026-12-25 13:08:08 UTC`（DownloadedAt `2026-12-25 20:32:54 UTC`）；Python 包另查 OSV API 与 PyPI。扫描命令见本节末尾“Trivy 扫描命令与新 LiteLLM 语言包补扫步骤”。
- 数据状态：旧镜像基线（旧 LiteLLM 398、旧 PostgreSQL 511）已独立复核；新镜像 231/507/0 计数与 MinIO 旧/新 0 计数目前只有开发自测数据，标注为**待独立复核**，复测时需按末尾步骤重新扫描并合并计数，不能据此写成已独立验证通过。

| 镜像 | 版本/digest（见上表完整值） | CRITICAL | HIGH | MEDIUM | LOW | UNKNOWN | 合计与构成 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| LiteLLM 旧（基线已独立复核） | 1.110.0-debian13（`sha256:8bdd...`） | 1 | 121 | 154 | 91 | 31 | 398 = Debian 334 + Node 27 + Python 37 |
| LiteLLM 新（开发自测，待独立复核） | 1.115.1-debian13（`sha256:6728...`） | 1 | 54 | 96 | 49 | 31 | 231 = Debian 200 + Node 26 + Python 5 |
| PostgreSQL 旧（基线已独立复核） | 19.0-trixie（`sha256:ffa9...`） | 2 | 116 | 194 | 157 | 42 | 511 = Debian 445 + gosu 66 |
| PostgreSQL 新（开发自测，待独立复核） | 19.0-trixie（`sha256:a3b4...`） | 2 | 114 | 194 | 155 | 42 | 507 = Debian 441 + gosu 66 |
| MinIO 旧（开发自测，待独立复核） | 缓存 latest（`sha256:d55f...`，RELEASE.2026-12-14） | 0 | 0 | 0 | 0 | 0 | 0（Wolfi 27 个包） |
| MinIO 新（开发自测，待独立复核） | 固定 digest（`sha256:c993...`，RELEASE.2026-12-21） | 0 | 0 | 0 | 0 | 0 | 0（image 模式 Wolfi 27 个包；另提取 `/usr/bin/minio` rootfs 解析 go1.27.5 为 0） |

关键修复：

- LiteLLM：openssl/libssl3t64 3.5.7-1~deb13u3 → 3.5.10-1~deb13u1；libc6 2.41-12+deb13u4 → u6；krb5 1.21.3-5+deb13u1 → u2；libzstd1 1.5.7+dfsg-1+deb13u0 → u1；pypdf 7.1.0 → 7.4.2（OSV 修复 7.2.0）；semver 3.1.2 → 3.2.2（OSV 修复 3.1.3）；filelock 4.2.12 → 4.7.0（OSV 修复 4.3.0）；minimatch 11.0.1 → 11.0.8（移除旧 HIGH/MEDIUM，新出现 LOW CVE-2026-141514，fixed 11.0.10）。
- PostgreSQL：passwd/login.defs 1:4.17.4-2 → 1:4.17.5-0+deb13u1，修复 HIGH CVE-2026-150246 与 LOW CVE-2026-135901；libxml2 CRITICAL CVE-2026-6653、gosu CRITICAL CVE-2025-68121 + 29 HIGH 仍在。
- MinIO：新旧均未发现漏洞（均为开发自测数据，待独立复核；Docker 恢复后补扫复核）；旧缓存 latest 为 RELEASE.2026-12-14，新固定 digest 为 RELEASE.2026-12-21。

### 无修复版/镜像内未修复 CRITICAL/HIGH 清单与缓解

以下依据 2026-12-26 的 Trivy 结果、OSV/PyPI 查询和安全评审第 2 节 M-2/L-7；完整清单可用下方 Trivy 命令重新生成。表中各项的“未验证”均指实际利用与项目内实际可达性未验证，不据此推断为安全。

无修复版（上游无已发布修复版）的 CRITICAL/HIGH 逐项如下：

| 编号（严重级别） | 所在组件（镜像） | 本项目可达性及依据 | 现有缓解措施 |
| --- | --- | --- | --- |
| CVE-2026-120506 CRITICAL；CVE-2026-111182、CVE-2026-111186 HIGH；另 MED CVE-2026-111189 | orjson 3.13.0（LiteLLM，Python 包） | 实际利用**未验证**，项目内实际可达性**未验证**；代码路径依据：安全评审 M-2 指出网关用 orjson 解析请求体，持网关密钥或触达相应序列化路径者可能触达 | compose 仅绑定 `127.0.0.1:4000`、只对可信调用方开放、使用受限虚拟密钥、限制请求大小与速率、保持网关网络隔离；监控 DHI catalog/PyPI/OSV，修复版发布后更新 `LITELLM_IMAGE` digest。1.115.1 尚未消除 M-2（OSV 影响 3.10.6–3.13.0，PyPI 最新仍为 3.13.0，仅有 git 修复提交） |
| CVE-2026-6653 CRITICAL；CVE-2026-74860、CVE-2026-86138、CVE-2026-86140、CVE-2026-86142、CVE-2026-86143、CVE-2026-86144 HIGH | libxml2 2.12.7+dfsg+really2.9.14-2.1+deb13u3（PostgreSQL） | 实际利用**未验证**，项目内是否使用 XML/XPATH 及实际可达性**未验证**；功能面依据：仅在使用 XML/XPATH 等 PostgreSQL XML 功能或可执行任意 SQL 时可达；当前 DB 仅在 internal `database` 网络、无宿主端口，LiteLLM 以非 superuser 的 `litellm` 角色连接 | 限制 DB 访问面与角色权限、不要把不可信 XML 送入 SQL、关注 Debian/libxml2 修复并随官方镜像 digest 更新；更强隔离需另行评估裁剪/禁用 XML 支持 |
| CVE-2026-119373、CVE-2026-119374、CVE-2026-119379、CVE-2026-119586、CVE-2026-154739、CVE-2026-154740 HIGH | libsqlite3-0 3.46.1-7+deb13u2（LiteLLM 3.46.1-7+deb13u2+dhi10、PostgreSQL 3.46.1-7+deb13u2） | **未验证**（未定位本项目请求路径直接使用该库，不据此推断安全） | 无针对性修复；依靠容器最小权限、`cap_drop: [ALL]`、无宿主端口与网络隔离，等待上游基础镜像更新 |
| CVE-2026-113351、CVE-2026-115506、CVE-2026-117610、CVE-2026-118370、CVE-2026-137992 HIGH | libexpat1 2.9.0-1~deb13u1+dhi6（LiteLLM） | **未验证**（基础 XML 解析库，未定位本项目直接调用路径，不据此推断安全） | 无针对性修复；依靠最小权限与网络隔离，随 DHI 镜像更新 |
| CVE-2026-76642、CVE-2026-78408、CVE-2026-78409、CVE-2026-78410 HIGH | libuuid1 2.41.5-0+deb13u1+dhi5（LiteLLM）；util-linux 组 1:2.41.5-0+deb13u1（PostgreSQL：bsdutils/libblkid1/liblastlog2-2/libmount1/libsmartcols1/libuuid1/login/mount/util-linux） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-137717、CVE-2026-144713、CVE-2026-144715 HIGH | krb5（LiteLLM libgssapi-krb5-2/libk5crypto3/libkrb5-3/libkrb5support0 1.21.3-5+deb13u2+dhi3；PostgreSQL 同版本组） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-54369 HIGH | libacl1（LiteLLM 2.3.2-2+deb13u0+dhi2；PostgreSQL 2.3.2-2+b1） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-146838 HIGH | libc6 组（LiteLLM 2.41-12+deb13u6+dhi3；PostgreSQL libc6/libc-bin/libc-l10n/locales 2.41-12+deb13u6） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2025-69720 HIGH | ncurses/tinfo（LiteLLM libncursesw6/libtinfo6 6.5+20250216-2+deb13u0+dhi6；PostgreSQL ncurses-base/ncurses-bin/libncursesw6/libtinfo6 6.5+20250216-2） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-16742 HIGH | systemd 组（LiteLLM libsystemd0 257.13-1~deb13u1+dhi3；PostgreSQL systemd/libsystemd0/libsystemd-shared/libudev1 257.13-1~deb13u1） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-24882 HIGH | gnupg 组（PostgreSQL dirmngr/gnupg/gnupg-l10n/gpg/gpg-agent/gpgconf/gpgsm 2.4.7-21+deb13u1+b5 等） | **未验证**（容器运行时未见调用 gpg 的部署配置，不据此推断安全） | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-91094 HIGH | dpkg 1.22.22（PostgreSQL） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-9538 HIGH | perl 组（PostgreSQL libperl5.40/perl/perl-base/perl-modules-5.40 5.40.1-6+deb13u1） | **未验证** | 无针对性修复；依靠最小权限与网络隔离，随上游镜像更新 |
| CVE-2026-127109 HIGH | promzard 3.0.1（LiteLLM，Node 包） | **未验证**；按部署配置属镜像内 npm/工具链，未见网关请求主路径直接调用，不据此推断安全 | 无针对性修复；保持运行时最小权限与网络隔离，随 DHI 镜像更新 |

镜像内未修复但上游已有修复版（仍按未验证可达性处理）：

- **PostgreSQL gosu 1.20（Go 1.24.6 stdlib）**：CVE-2025-68121 CRITICAL + 29 HIGH（Trivy 显示 Go 1.24.11–1.24.13、1.25.x、1.26.x 等有修复版本；29 HIGH 的完整 CVE 编号未验证，待按下方 Trivy 命令重扫确认），Docker Official Image 尚未重建 gosu（gosu 二进制版本为 1.20；Go 1.24.6 是 Trivy 报告 stdlib 的版本）。实际利用和项目内实际可达性**未验证**；部署依据：gosu 仅用于容器入口阶段降权。现有缓解：保持 `cap_drop: [ALL]`、`no-new-privileges` 与最小挂载，等待官方镜像重建后更新 `POSTGRES_IMAGE` digest。
- **LiteLLM Node/工具链**：tar 7.5.21（18 HIGH + 1 MED，记录中确认 CVE-2026-140118 等；完整 CVE 编号未验证，待按下方 Trivy 命令重扫确认；上游可修 7.5.24/8.0.x）、http-cache-semantics 4.2.0（HIGH CVE-2026-93750，上游修 4.3.0）、glob 14.0.2（2 MED：CVE-2026-137196、CVE-2026-144291）、postcss-selector-parser 7.1.6（MED：CVE-2026-144684）、semver 7.8.4（MED：CVE-2026-137201）、minimatch 11.0.8（LOW CVE-2026-141514，fixed 11.0.10）。实际利用和项目内实际可达性**未验证**；部署依据：属镜像内 npm/工具链，未见网关请求主路径直接调用，不据此推断为安全。现有缓解：保持最小权限与网络隔离，随 DHI 镜像更新处理。
- **另有 MED 无修复版项**：pillow 13.0.0 CVE-2026-137940（LiteLLM，OSV 无修复版）。当前 OPC/enterprise 路由配置未启用图片/PDF 处理（配置依据），但项目内实际可达性**未验证**，不推断为安全。修复前不要向网关开放不可信图片/多模态输入；随 DHI 镜像更新处理。

### Trivy 扫描命令与新 LiteLLM 语言包补扫步骤

先更新漏洞库，再按 digest 扫描（基线对比时对旧 lock digest 各扫一次；示例为三个更新后的镜像）：

```sh
trivy image --download-db-only
trivy image --scanners vuln --format json dhi.io/litellm@sha256:67285ff3ec4d05ea660ab1205ec3ac481e3f106999378d490988bb996b75a7bc > /tmp/litellm-image.json
trivy image --scanners vuln --format json docker.io/library/postgres@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8 > /tmp/postgres-image.json
trivy image --scanners vuln --format json cgr.dev/chainguard/minio@sha256:c993248207127cc1e7d551822093bfc1c23b11b23fa27dea9b97544de95571b7 > /tmp/minio-image.json
```

**注意点（新 LiteLLM 1.115.1 语言包漏扫）**：新镜像的 Python/Node 文件归属 Debian 包 `litellm=1.115.1-0`（`/var/lib/dpkg/info/litellm.list` 含 orjson、node_modules 等）。Trivy 0.69.3 的 `image` 模式会跳过被 OS 包拥有的语言文件，输出 `Number of language-specific files num=0`，只报告 Debian 200 项。必须额外提取 `/usr/lib/litellm/lib/python3.13/site-packages` 中的 `.dist-info/METADATA` 与 `node_modules/package.json`，运行 `trivy rootfs`：开发实测得到 Python 5（orjson 4 + pillow 1）与 Node 26，再与 Debian 200 合并为 231；该语言包漏扫结果与计数均为开发自测数据，待独立复核。仅运行 `trivy image` 会漏报新镜像的 orjson 严重漏洞。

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

合并计数前先确认 `trivy image` JSON 中没有 `python-pkg`/`node-pkg` target；若 Trivy 升级后已包含，应按包名+漏洞 ID 去重而不是直接相加。合并思路示例（开发自测应得到 LiteLLM 新镜像 231 项：CRITICAL 1 / HIGH 54 / MEDIUM 96 / LOW 49 / UNKNOWN 31；待独立复核）：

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

开发实测环境为 linux/arm64，未在 linux/amd64 运行；未重跑完整 OPC/enterprise 栈、真实推理、Langfuse/MCP/Moonshot/Lens 实测。Docker 依赖项的独立复测等待环境恢复后补跑；详细交付与独立复测记录见 2026-12-26 交付报告。

## Optional Moonshot connector

The [evaluation image](../../evaluation/moonshot/Dockerfile) uses digest-pinned DHI Python 3.11 Debian 13 builder and runtime stages. Its build context excludes private deployment files. The image installs hashed binary dependencies and verifies the pinned upstream connector checksum. To update dependencies, regenerate the lock with the command recorded at the top of `requirements.txt`, review changes and build on target platforms. The one-shot service runs as 65532 on the internal evaluation network with a read-only root filesystem and temporary scratch space. See [usage](../../evaluation/moonshot/README.md).
