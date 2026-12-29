# LiteLLM 网关升级与回滚手册

> **尚未用真实数据演练过。在用真实数据的副本完成演练之前，不得用于真实数据的升级。**
>
> 目前只用合成数据验证过：自动化测试，加上独立项目里的真实容器演练。

`upgrade.sh` 把网关从固定的旧镜像升级到固定的新镜像，需要时再退回去。它先停旧网关并做加密备份，核对过备份才迁移；回滚时把备份恢复到一个新项目，原项目和原数据卷都保留。

## 前提

- 已有一个用固定旧镜像运行的项目。旧、新网关镜像和 PostgreSQL、Redis 镜像都已在本机，工具不拉取镜像；缺少任何一个都会在停网关之前拒绝。
- 项目使用 DHI 镜像：环境文件写着 `SOVEREIGNAI_IMAGES=dhi`，或是没有这一行的旧安装。升级和回滚全程保持 DHI，不改环境文件。选了 `official` 的安装会被拒绝：它从 1.115.1 起步，没有对应的旧镜像，工具也不会替你换镜像。镜像选择见 [IMAGES.md](../../../deploy/compose/IMAGES.md)。
- 有 Python 3.9 以上、`openssl` 和可用的 Docker。
- 环境文件（默认 `deploy/compose/.env`）归当前用户所有，权限 `0600`。
- `LLMOPS_AGENT` 和 `LLMOPS_LANGFUSE` 都是 `0`，否则会被拒绝；`LLMOPS_AGENT=1` 的升级路径尚未验证。`advanced`/`unified` 强制开启 `LLMOPS_AGENT=1`（连同 MCP 和 Langfuse），`standard` 选用工具时也会开启 `LLMOPS_AGENT=1`，因此不要用这些预设做本次升级；只有 `minimal`，或显式关闭 Agent 的 `custom` 调用保持 0。
  Note that `advanced`/`unified` force `LLMOPS_AGENT=1` (along with MCP and Langfuse), and `standard` also enables tools and sets `LLMOPS_AGENT=1`.
- `LLMOPS_MCP` 和 `LLMOPS_GUARDRAILS` 按项目原来的启动值导出。
- 预留停机时间：从 `backup` 开始到 `upgrade` 成功，网关不可用。

## 备份范围：不含 Langfuse

- 备份和回滚只覆盖网关的 PostgreSQL 数据库（`<项目>_postgres19-data`），**不含** Langfuse 的四个数据卷（`<项目>_lf-v4-pg19`、`<项目>_lf-v4-redis`、`<项目>_lf-v4-clickhouse`、`<项目>_lf-v4-minio`）和 Langfuse 环境文件。Langfuse 按 [Langfuse 加固与升级手册](../../../deploy/compose/LANGFUSE-HARDENING.md) 单独备份、升级和回滚；不要把网关备份当成 Langfuse 备份。
- 不要在回滚项目里启动 Langfuse，也不要对它使用 `unified` 或 `advanced`。新项目名会建出空的 `<回滚项目>_lf-v4-*` 卷，看起来像 Langfuse 数据丢失；原来的卷仍在原项目名下。
- 原项目还有 `lf-v4-*` 卷时，`cleanup` 会拒绝执行，不删除任何东西。请先单独备份并处理好 Langfuse。

## 保管口令和密钥

备份口令 `backup.pass` 和校验密钥 `hmac.key` 在首次备份时生成，默认放在 `<状态目录>/keys`。

- **丢失任意一个，备份就无法恢复，工具也找不回来。** 备份完成后，把两者分别抄存到两个安全的离线位置。
- 不要和备份放在同一个目录或同一个归档里。工具会拒绝同目录和互相嵌套的布局。
- 目录权限必须是 `0700`，文件必须是 `0600`，并且在仓库之外。

## 升级

> **`LLMOPS_AGENT=1` 升级路径尚未验证，不要使用。** `advanced`/`unified` force `LLMOPS_AGENT=1` (along with MCP and Langfuse), and `standard` also enables tools and sets `LLMOPS_AGENT=1`; keep `LLMOPS_AGENT=0` for this upgrade.

`--project` 必填，没有默认值。每一步成功后会打印下一步的完整命令。

```sh
# 只读检查，不创建也不修改任何东西
sh llmops/routing/litellm/upgrade.sh check --project <项目> --model-volume <模型卷>
# 停旧网关，备份并核对
sh llmops/routing/litellm/upgrade.sh backup --project <项目> --model-volume <模型卷>
# 再次核对备份，迁移数据库，启动新网关
sh llmops/routing/litellm/upgrade.sh upgrade --project <项目>
# 核对迁移记录和新网关
sh llmops/routing/litellm/upgrade.sh verify --project <项目>
```

`check` 和 `backup` 的可选参数（`backup` 会记住它们，后面不用重复）：

| 参数 | 说明 |
| --- | --- |
| `--state-dir` | 状态目录，默认 `~/.local/state/sovereignai-l3-upgrade/<项目>`。不用默认值时，每一步都要带上 |
| `--env-file` | 环境文件 |
| `--backup-dir`、`--key-dir` | 备份目录和密钥目录，默认在状态目录下 |
| `--passphrase-file`、`--hmac-key-file` | 改用已有的口令或密钥文件 |
| `--model-volume` | 模型卷，默认取 `LLMOPS_MODEL_VOLUME`；工具不会删除它 |
| `--upgrade-cidr`、`--rollback-cidr` | 项目使用固定网段时必填，两个不重叠的私有 `/24` |
| `--rollback-port` | 回滚后旧网关的本机端口，默认自动选择，不能是 4000 |

所有命令都支持 `--json`。没有跳过检查的参数。

## 回滚

```sh
sh llmops/routing/litellm/upgrade.sh rollback --project <项目>
```

- **还没开始迁移：** 只重新启动旧网关，不恢复备份，不改数据库。
- **迁移已经开始（成功、失败或中断都算）：** 停止新网关，把备份恢复到新项目 `<项目>-rollback-<随机后缀>`，再启动旧网关。也可以用 `--rollback-project` 指定新项目名。

备份之后写入的数据不会带回来。工具会比较两边的密钥、团队、用户、终端用户、Agent、组织、项目、成员、预算和权限：

- 备份后被停用、删除、提前过期或改了别名的密钥，被停用或删除的团队、终端用户、项目和 Agent，回滚后会自动保持停用。
- 其他差异，以及备份后新建、回滚后会消失的条目，会列出来并停下（退出码 2）。**确认之前旧网关不会启动。**

核对清单后，用打印出的口令继续。**确认只表示接受这些差异，工具不会替你改数据**；需要保留的限制请在旧网关启动后立即重新设置。清单变化后，旧口令失效。

```sh
sh llmops/routing/litellm/upgrade.sh rollback --project <项目> --confirm-pending <口令>
```

工具只启动网关、数据库和 Redis（开启 MCP 时还有 `clock` 和 `weather`），不启动模型服务。需要时用相同的镜像、端口、网段、环境文件和模型卷启动：

```sh
SOVEREIGNAI_IMAGES=dhi LLMOPS_AGENT=0 LLMOPS_LANGFUSE=0 \
LLMOPS_PROJECT_NAME=<回滚项目> LITELLM_IMAGE=<旧镜像> LITELLM_PORT=<回滚端口> \
LLMOPS_ENV_FILE=<环境文件> LLMOPS_MODEL_VOLUME=<模型卷> LLMOPS_NETWORK_CIDR=<回滚网段，没有就去掉> \
sh llmops/stack.sh opc up -d --wait --no-deps inference
```

`LITELLM_IMAGE` 只在 DHI 模式下、且写成带 digest 的 `dhi.io/litellm` 镜像时生效，并会打印提示。只在这一条命令里设置，不要长期导出。对回滚项目不要执行缺少它的 `up`：那会用新镜像迁移已恢复的旧数据库。

旧镜像有已知安全漏洞。回滚后只在本机使用，断开外部代理，并尽快再次升级。

### 再次升级

把回滚项目当作 `--project`，从 `check` 重新开始。它会使用自己的状态目录，网关端口改回环境文件里的 `LITELLM_PORT`。如果项目有固定网段，`--upgrade-cidr` 填它现在的网段，`--rollback-cidr` 另选一个。

## 清理旧项目

`cleanup` 会永久删除原项目的容器、网络和数据卷，只在回滚完成后可用，工具不会自动执行。它要求当前项目的网关健康、数据库非空，并且给出当前项目的一份新备份；工具会实际解密核对。

对回滚项目执行 `backup`，再执行 `upgrade` 和 `verify`（或用 `rollback` 只重启网关），然后：

```sh
sh llmops/routing/litellm/upgrade.sh cleanup --project <原项目> --current-project <当前项目> \
  --backup-enc <备份>.dump.enc --backup-sha-file <备份>.sha256 --manifest <备份>.manifest.json \
  --backup-pass-file <口令文件> --hmac-key-file <密钥文件>
```

备份文件、模型卷和其他项目的资源不会被删除。

## 出错怎么办

先运行 `check`。它会显示当前阶段和下一步命令，不改动任何东西。

| 情况 | 处理 |
| --- | --- |
| `backup` 失败或中断 | 旧网关已停，数据库没有变化。重跑 `backup` |
| 提示备份后数据有变化，或旧网关重新启动过 | 重跑 `backup` |
| 提示还有其他数据库连接 | 断开该连接后重试 |
| 迁移失败、中断，或工具被强制结束 | 运行 `rollback`。它会先停掉遗留的迁移容器 |
| `verify` 失败 | 运行 `rollback` |
| `rollback` 失败或中断 | 解决提示的问题后重跑，会从断点继续 |
| 恢复目标不可用 | 加 `--rollback-project <另一个新名字>` 重跑 |
| 备份、口令或密钥校验失败 | 放回正确的文件和权限。不要修改状态文件 |
| 提示网关可能仍在运行 | 先手动停止提示中的项目网关，再重跑 |
| `cleanup` 有残留 | 只处理列出的项目，然后重跑。不要使用 prune |

被强制结束时，`<状态目录>/tmp` 里可能留下未加密的临时文件（权限 `0600`）；下一次执行 `backup`、`upgrade`、`verify`、`rollback` 或 `cleanup` 会先删除它。

迁移日志在 `<状态目录>/logs`。已知密钥会被替换为 `[hidden]`，但日志仍可能含内部信息，不要外传。

## 已知限制

- 没有用真实数据、真实数据量和旧的加密字段验证过。
- 只在 macOS arm64 上验证过，Linux 和 amd64 没有验证；也没有验证外部模型、GPU 和 enterprise 模式。
- 只备份网关的 PostgreSQL 数据库，不含 Redis 缓存、模型文件和 Langfuse 数据。
- `verify` 核对镜像、开关、健康状态、管理员登录和表结构，不发送真实模型请求。升级后请自己用一把现有密钥试一次调用。
- 新网关带 `LITELLM_DISABLE_DESTRUCTIVE_MIGRATIONS=true`，工具会核对运行中的容器。合成数据演练只在缩短到 180 秒的等待窗口下观察了 210 秒，没有等满默认的 3600 秒。
- MCP 服务器、模型、护栏和全局配置的改动不会在回滚时比较，会回到备份时的状态。
- 升级或回滚期间不要绕过工具直接用 `stack.sh` 启动网关，否则可能触发迁移或写入数据。
- 开启 MCP 时，`stack.sh up` 的 `-d -y`、`-dV`、`-dw`、`--no-deps=f` 写法会跳过自动注册；`up --help`、`--dry-run`、`--no-start` 可能先实际启动网关。
