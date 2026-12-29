# SovereignAI 首周开发与自测报告（v0.2.0 隔离环境实跑）

> **历史记录。** 本报告描述改用 HAProxy 之前的版本。文中的 `L3_NAME`、`L3_NETWORK`、`port_forward.py`、`connection_guard.py`、`langfuse_proxy.py` 和前台运行方式已取消。现行用法见 [L3 说明](../control-plane/tasks/README.md)。

- 周期：12 月 27 日至 1 月 2 日；记录日期：2026-12-25。
- 基线版本：`v0.2.0`（`8b146276232faca3943b911cf5d717623f96f3a7`）。
- 说明：报告基于隔离环境中的真实 HTTP/MCP 与 Docker 实跑记录整理，仅保留可公开复现的技术结论、验收与步骤；不包含本机环境、镜像凭据、内部流程或账号信息。

## 1. 结论摘要

- 三条流程在隔离环境中全部实测通过：工单委托、模拟退款审批、审计。`l3-check` 通过；独立 `l3-serve` 上通过真实 HTTP/MCP 调用完成 24 个请求步骤、56 项断言，并保留 20 条审计决策记录；容器停止再启动后同一租户的 20 条审计记录逐字段一致。
- 隔离能力：`L3_VOLUME` 必填；独立模式创建 internal 网络（`L3_NETWORK` 必须已存在且 `Internal=true`，不能与注册库联动模式同时使用）；L3 服务容器不发布宿主端口，由仅做固定目标转发的 loopback 转发容器发布 `127.0.0.1:${L3_PORT}`；转发目标使用本次 L3 容器在该私有链路网络上的实际 IP（通过容器 ID 与标签核对，不依赖名称/别名解析），并监控 IP 变化失败关闭；`week1-isolated.sh` 创建 `--internal` 网络并校验资源归属。
- 连接与生命周期加固：L3 服务端进程内增加连接守护（总连接上限、按来源连接上限、活跃转发上限、首字节超时、空闲超时、连接超时），保证同网络上的空闲连接不能占满 L3 服务描述符并阻塞管理停用/用户撤销；转发器保持连接上限 1024、上游上限 768、首字节 2 秒、空闲 60 秒；`week1-isolated.sh` 的 `up` 超时会停止并清理本次启动的进程/容器且不留下后台就绪服务，启动进程被强杀后 `down`/`up` 可按标签/卷归属自愈清理，`docker ps`/`inspect` 失败不会被误报为“未运行/成功”，状态目录拒绝符号链接与不安全权限，同端口 `up` 幂等、换端口报错，前缀重叠或其他项目资源不会被停止或删除。
- 自测：当前分支全量单元测试通过（含新增服务端连接守护、转发目标、`week1-isolated.sh` 生命周期/归属和防回退测试）；`l3-check` 8 项 PASS、`kya-check` 23 项 PASS、`guardrails-check` 7 项 PASS；Shell 语法（`sh -n`/`dash -n`）、Python 编译检查与 `git diff --check` 通过。
- 隔离环境最终状态：自建容器按 ID 清理并移除，自有网络与卷按标签/记录名称清理，未发现自有残留；未触碰共享资源。

## 2. 功能与实现概览

### 2.1 工单委托、模拟退款审批、审计

| 流程 | 实现位置 | 已有验收 | 边界 |
| --- | --- | --- | --- |
| 工单委托 | `control-plane/tasks/server.py` 的 `/v1/issue`、`/v1/publish`、`/v1/ticket`、`/v1/delegate`；`control-plane/tasks/store.py` 的 `delegate` 与 SQLite 事务；`trust-engine/task_policy.py` 的 `validate`；`control-plane/tasks/run.sh`；`llmops/stack.sh l3-check`/`l3-serve`；`control-plane/tasks/README.md`；`control-plane/tasks/check_tasks.py`、`tests/test_l3_tasks.py` | `l3-check` 覆盖非所有者、超限、跨租户、只读任务、轮换、撤销、过期、策略换版、停用 | 无跨服务委托/企业 IdP；需要显式 `L3_VOLUME`；支持受校验的 `L3_NAME` 与 internal `L3_NETWORK`；宿主端口由 loopback 转发容器发布 |
| 模拟退款审批 | `server.py` 的 MCP 工具 `propose_refund`、`execute_refund` 与管理接口 `/v1/queue`、`/v1/review`；`store.py` 的 `propose`/`review`/`execute` 与 `actions` 表；`task_policy.validate_approval` | `l3-check` 覆盖审批拒绝、改参、并发重放、累计限额、审批超时（单测）、审批人停用与策略换版；`queue` 分页与租户过滤有回归测试 | 仅本地模拟账本，不接真实支付/下游幂等键；审批人由本地管理员分配；无 UI；重复执行在剩余任务额度不足时先命中累计额度校验（返回 `amount_denied`），仍拒绝扣款且余额不变 |
| 审计 | `store.py` 的 `events` 表与 `Store.run` 写入逻辑；`server.py` 的 `/v1/audit`（按 `seq` 升序，最多 500 条，`after` 分页）；README 边界说明 | `check_tasks.py` 校验已执行事件字段、租户隔离、事件中不含凭据；`tests/test_l3_tasks.py` 覆盖时间线与分页 | 本地 SQLite，无防篡改哈希链/远端归档/保留策略；`audit`/`queue`/`authenticate` 成功事件不入库，仅失败或业务决策入库；未验证大规模分页与备份恢复 |

### 2.2 凭据、接口与资源限制

- 凭据只通过环境变量/秘密管理工具注入，不写入日志、报告或命令行参数。MCP 工具当前为 `read_ticket`、`propose_refund`、`execute_refund`、`invoke_resource` 四个。
- 管理接口（`/v1/*`）请求体上限 64 KiB，`/mcp` 上限 1 MiB；超限返回 HTTP 413；畸形/超深嵌套 JSON 返回 HTTP 400 且不执行下游操作；未认证请求在读取/扫描请求体前拒绝。
- 凭据校验、撤销/停用与请求体扫描使用与 MCP 默认执行线程池隔离的有界线程池；撤销/停用共用 10 秒统一预算，不持有写锁等待注册库查询；取得写锁后按当前时间重新校验凭据与审批到期。
- 同一非管理员凭据默认最多 4 个并发普通操作，撤销使用独立每凭据并发名额（默认 2），超限返回 `agent_busy`（`/v1` 为 HTTP 403 且 `detail=agent_busy`，`/mcp` 入口可能为 HTTP 403 `denied`；通过入口鉴权后的工具结果以 `structuredContent.outcome`/`reason` 表达）。
- 容器资源限制：L3 服务 `--memory 512m --cpus 1 --pids-limit 256 --ulimit nofile=4096:4096`；回环转发 `128m / 0.5 CPU / 64 pids / nofile=4096:4096`；Langfuse 代理 `128m / 0.5 CPU / 64 pids / nofile=512:512`（并发上限 16）。全部容器只读根文件系统、`--cap-drop ALL`、`--security-opt no-new-privileges`。
- 镜像按 `deploy/compose/images.lock.env` 中的摘要引用运行；验证使用本地已存在且摘要匹配的镜像，不执行镜像拉取或凭据修改操作。

### 2.3 网络隔离与转发目标

- `l3-serve` 不把 L3 容器接入默认网桥或 Compose 出网网络：独立模式默认创建随机命名的 internal 网络；`L3_NETWORK` 必须已存在且 `Internal=true`，`host`/`bridge`/`container:*`/不存在或非 internal 网络会在创建任何 Docker 资源前被拒绝；联动模式只接入 `${L3_REGISTRY_PROJECT}_l3-link`（internal），且不能同时设置 `L3_NETWORK`。
- 无论哪种模式，本次启动都会创建仅含本次 L3 服务容器与 loopback 转发容器的临时 private internal 网络 `l3-internal-<suffix>`（默认独立模式下它就是唯一网络）。指定 `L3_NETWORK` 或联动模式下 L3 服务容器同时接入 private 网络与外部/联动网络；转发容器只接入 private 网络与 publish 网络，不接入共享的 `L3_NETWORK`/`l3-link`。因此共享网络上的同名别名容器无法截获经宿主端口的请求。
- 转发目标不是容器名或网络别名：`run.sh` 从本次 `--cidfile` 读取 L3 服务容器 ID，通过 `docker inspect` 核对容器名（等于本次 `L3_NAME`）、`sovereignai.l3.managed=true`、`sovereignai.l3.service=server`、`sovereignai.l3.instance`（等于本次实例标签）、`sovereignai.l3.volume`（等于本次 `L3_VOLUME`）以及该容器在 private 网络上的实际 IP，并通过 `L3_FORWARD_HOST` 把该实际 IP 传给转发容器；无法核对身份/IP 时拒绝启动转发容器并清理本次资源。运行期间定期核对 L3 容器与 IP，若容器重启、被移除、网络断开或 IP 变化则非零退出并清理转发容器（失败关闭）。
- 主机端口只绑定 `127.0.0.1`；L3 不能直接访问 Langfuse、数据库内网以外服务或外网；注册库与 LiteLLM 端点通过 internal 联动网络可达。启用可选的 Langfuse 上报时，L3 额外只接入一个仅含 L3 与 Langfuse 转发代理的临时 internal 网络，代理再经 `${L3_REGISTRY_PROJECT}_lf-link` 转发到真实 Langfuse。
- 容器名与清理：`L3_NAME` 可指定 L3 服务容器名（默认随机 `l3-serve-<suffix>`）。启动前通过 `docker ps`（默认 10 秒有界超时）检查同名/同卷冲突；同名容器（无论是否由本工具创建）或同数据卷容器均拒绝启动，逐个列出名称/ID/状态/卷/服务与原因，只提示确认与优雅停止，不打印删除运行中容器命令，也不复用/删除同名容器。所有容器启动均记录 `--cidfile`，清理、失败清理、代理重启与停止前核对标签/名称后只按记录 ID 执行 `docker rm -f <ID>`，不按名称删除；被篡改/为空/非法/符号链接的 cidfile 拒绝删除并告警。
- 本次启动的容器与自建网络带固定标签：`sovereignai.l3.managed=true`、`sovereignai.l3.instance=l3-<suffix>`、`sovereignai.l3.service=server|forwarder|langfuse-proxy`、`sovereignai.l3.volume=<卷名>`；临时网络另有 `sovereignai.l3.role=internal|publish|lf` 与卷标签。清理只删除本次自建并已核对归属的容器/网络，不删除外部 `L3_NETWORK`、`_l3-link`、`_lf-link` 或用户卷。

### 2.4 L3 服务端连接守护与容量核算

L3 服务本身监听 `0.0.0.0:8000`：同一 internal 网络上的容器或联动网络上的容器可以直连 L3，因此连接限制必须位于 L3 服务进程内，而不能只依赖转发容器。`control-plane/tasks/connection_guard.py` 在进程内启动仅监听 `127.0.0.1` 的 ASGI HTTP 服务，并在 `0.0.0.0:8000` 前置连接守护；守护在读取首字节前做准入和超时控制，正常请求再转发到内部 HTTP 服务。

- **参数（默认值，测试可经环境变量覆盖）**：总连接上限 `MAX_CONNECTIONS=1024`；单来源 IP 上限 `MAX_CONNECTIONS_PER_SOURCE=128`；活跃转发上限 `MAX_ACTIVE=768`；首字节超时 `FIRST_BYTE_TIMEOUT=2s`；空闲超时 `IDLE_TIMEOUT=60s`；上游连接超时 `CONNECT_TIMEOUT=10s`。
- **按来源隔离与控制容量**：每个来源 IP 最多占 128 个连接；单个来源无法占满 1024 个总槽位，至少保留 896 个槽位给 loopback 转发器（不同来源 IP）及其他客户端，因此同网络容器打开 260/1100/2000 个空闲连接时，经宿主端口到达的管理停用与用户撤销仍能成功。总连接表满时新连接优先淘汰最旧的“等待首字节”连接；若全部为活跃连接则直接关闭新连接；活跃连接达到 768 时，新首字节请求返回 HTTP 503 并关闭，不建立内部上游连接。拒绝/超限连接快速关闭且释放全部跟踪状态与描述符。
- **首字节、1 字节停住与空闲超时**：从未发送字节的连接在 2 秒后关闭并释放槽位；已发首字节但停在请求行/请求头/请求体中间的连接（包括只发 1 个字节后停住）受 60 秒空闲超时约束，双向均无字节即关闭并释放客户端与内部上游描述符；首字节到达前不连接内部 HTTP 服务。
- **慢请求、慢响应与流式**：任一方向有字节转发即刷新活动时间；慢速分块上传请求体、慢响应等待（间隔小于 60 秒）与分块/SSE 流式响应均保持连接；正常 L3 操作预算远小于 60 秒，不会被误断。
- **FD 核算**：守护与内部 HTTP 服务在同一 L3 容器进程内共享 `nofile=4096:4096`。每条等待连接占 1 个 FD；每条活跃转发连接占 3 个 FD（守护客户端 + 守护到内部 HTTP 的上游 + 内部 HTTP 接受的连接）。最坏情况 ≤ 1024 + 2×768 = 2560（即使全部 1024 条活跃也 ≤ 3072），加基线/预留开销约 1024 不超过 4096。`L3_FORWARD_MAX_FORWARDED=768` 与服务端 `MAX_ACTIVE=768` 一致。
- 转发器保持独立容量核算：`MAX_CONNECTIONS=1024`（等待连接 1 FD、已转发连接 2 FD，`nofile=4096` ≥ 2×1024 + 余量）；`MAX_FORWARDED=768`；`FIRST_BYTE_TIMEOUT=2s`；`IDLE_TIMEOUT=60s`。验收场景包括：宿主端口下 260/1000 个空闲连接时管理停用/撤销成功；同网络容器直连 L3 的 260/1100/2000 空闲连接时管理员停用与用户撤销成功；空闲连接与只发 1 字节后停住的连接按超时释放；慢响应与流式响应完整返回。边界：仅向可信本机进程/可信 internal 网络开放端口；持续以首字节占满 768 个活跃长连接仍可能影响新请求（不属于空闲连接场景）。

## 3. 首周三条流程验证

### 3.1 环境与步骤

使用自有的随机命名隔离项目、端口、卷与 internal 网络，凭据为运行期随机生成、仅通过环境变量注入的合成值：

1. `l3-check` 验证工单委托核心规则；
2. `week1-isolated.sh preflight` 检查 Docker 引擎、锁定镜像摘要、端口可用性、网络与命名隔离；
3. `up` 启动 L3 与会话转发，等待未认证 `POST /v1/policies` 返回 401；
4. `flow` 通过真实 HTTP/MCP 执行 24 步、56 项断言，覆盖签发、策略、工单、委托、退款提案、审批、执行、重复执行拒绝、撤销、停用、跨租户/越权拒绝与审计查询；输出脱敏证据与审计记录；
5. `down` 同步等待后台 `run.sh` 退出与自有转发容器/publish 网络清理完成，保留数据卷与项目网络供复测。

### 3.2 结果

- 三条流程全部通过：24 个请求步骤、56 项断言；首次运行约 0.47 秒，重启后约 0.46 秒；两次运行各产生 20 条审计事件。
- 重启持久化：`down` → `up`（容器 ID 变化、卷与 internal 网络保留）后，同一租户的 20 条审计记录逐字段一致。
- 凭据未出现在状态目录文件、容器环境输出或日志中；证据与审计文件仅由 `flow` 写入本地状态目录，不提交到仓库。
- 行为观察（非阻塞）：重复执行同一已批准动作时，若任务累计额度剩余小于动作金额，校验先返回 `amount_denied`（而非 `approval_inactive`）；两种结果均为 denied、未重复扣款、余额不变。审计 `seq` 连续递增，跨运行共享隔离卷时全局 `seq` 不从 1 开始，租户过滤与分页正确。

## 4. 验收结果汇总

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| L3 验收 | `sh llmops/stack.sh l3-check` | PASS，8 项 PASS，exit 0；使用 `--network none`，无外网 |
| KYA 验收 | `sh llmops/stack.sh kya-check` | PASS，23 项 PASS，exit 0 |
| 护栏验收 | `sh llmops/stack.sh guardrails-check` | PASS，7 项 PASS，exit 0 |
| 全量单元测试 | `python3 -m unittest discover -s tests -p 'test_*.py'` | 全部通过（含 L3 连接守护、转发目标、`week1-isolated.sh` 生命周期/归属与既有 LLMOps 契约测试） |
| 隔离预检与流程 | `week1-isolated.sh preflight/up/status/preflight/flow/down` | exit 0；运行中预检识别自有转发容器端口；`flow` 56 项断言 PASS；`down` 返回时自有容器/pid 文件已清理、端口关闭 |
| Shell 语法 | `sh -n`、`dash -n` 检查 `control-plane/tasks/run.sh`、`scripts/week1/week1-isolated.sh`、`llmops/stack.sh` 等 | 全部通过 |
| Python 编译 | `python3 -m compileall -q llmops/scripts tests scripts/week1 control-plane/tasks` | 通过 |
| 格式检查 | `git diff --check` | 无输出 |
| 安全边界 | 检查容器挂载/网络/权限 | 只读根文件系统、`--cap-drop ALL`、`no-new-privileges`、代码只读绑定挂载、L3 仅加入 internal/private 网络、宿主端口仅绑定 `127.0.0.1` 且由转发容器发布 |

## 5. 复测步骤

所有资源使用独立随机后缀、独立卷、独立 internal 网络与空闲回环端口；不要使用共享资源或个人目录中的生产凭据。

```sh
cd "$(git rev-parse --show-toplevel)"
export WEEK1_PROJECT="sovereignai-week1-$(python3 -c 'import secrets; print(secrets.token_hex(3))')"
export WEEK1_PORT=<空闲回环端口>
export WEEK1_STATE_DIR="${TMPDIR:-/tmp}/sovereignai-week1-state-${WEEK1_PROJECT}"
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

sh scripts/week1/week1-isolated.sh preflight
sh scripts/week1/week1-isolated.sh up
sh scripts/week1/week1-isolated.sh flow
sh scripts/week1/week1-isolated.sh status
sh scripts/week1/week1-isolated.sh down
sh scripts/week1/week1-isolated.sh down   # 幂等
```

从完全空白卷重新验证（每次使用新的随机后缀与空闲端口，避免与旧资源混用）：

```sh
cd "$(git rev-parse --show-toplevel)"
export WEEK1_PROJECT="sovereignai-week1-$(python3 -c 'import secrets; print(secrets.token_hex(3))')"
export WEEK1_PORT=<空闲回环端口>
export WEEK1_STATE_DIR="${TMPDIR:-/tmp}/sovereignai-week1-state-${WEEK1_PROJECT}"
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

sh scripts/week1/week1-isolated.sh preflight
sh scripts/week1/week1-isolated.sh up
sh scripts/week1/week1-isolated.sh flow
sh scripts/week1/week1-isolated.sh status
sh scripts/week1/week1-isolated.sh down
```

仓库验收与单元测试：

```sh
sh llmops/stack.sh l3-check
sh llmops/stack.sh kya-check
sh llmops/stack.sh guardrails-check
python3 -m unittest discover -s tests -p 'test_*.py'
sh -n control-plane/tasks/run.sh
sh -n scripts/week1/week1-isolated.sh
dash -n control-plane/tasks/run.sh
dash -n scripts/week1/week1-isolated.sh
python3 -m compileall -q llmops/scripts tests scripts/week1 control-plane/tasks
git diff --check
```

查看本地生成的脱敏证据与审计记录（未提交到仓库）：

```sh
python3 -m json.tool "$WEEK1_STATE_DIR/audit.json"
python3 -m json.tool "$WEEK1_STATE_DIR/flow-evidence.json" | head -40
```

`week1-isolated.sh` 的状态目录必须是当前用户拥有的真实目录（拒绝符号链接、组/其他可写目录与符号链接状态文件）；`up` 超时会停止并清理本次启动的进程/资源后返回非 0；启动进程被强杀后可直接执行 `down` 或 `up` 自愈清理；已运行时使用同一端口 `up` 幂等返回 0，换端口返回非 0 并提示先 `down`。

## 6. 未验证项与剩余风险

- **真实 Langfuse**、`l3-langfuse-check` 与完整 Compose 栈：未在真实 Langfuse 服务上端到端验证；本次未启动完整 OPC/企业版 Compose 栈。
- **跨平台/跨运行时**：验证在本地隔离 Docker 环境完成，未在 Linux 宿主或 amd64 上复测；镜像拉取与签名验证不在本次范围内。
- **网络出口隔离**：已验证 L3 服务容器只加入 internal/private 网络、宿主端口由 loopback 转发容器发布；Linux 其他 Docker 引擎上的 `--internal` 与转发拓扑未复测。
- **可达性前提**：L3 服务端连接守护限制空闲连接对描述符的占用；若攻击者持续占满 768 个活跃长连接，仍可能影响新请求（超出空闲连接威胁模型）。宿主端口只应开放给可信本机进程，`L3_NETWORK` 只应给 L3 实例及允许的直连客户端使用。
- **凭据/密钥**：管理员/Agent/审批人凭据与上游密钥由操作者注入与轮换；本次未验证企业 IdP、跨服务委托、真实退款支付、下游幂等与对账。
- **审计与备份**：本地 SQLite 审计尚无防篡改哈希链、远端归档与保留策略；未验证大规模分页与备份恢复演练。
- **升级/旧实例**：升级前应确认并停止旧实例，避免新旧版本同时使用同一数据卷；移除连接配置不会自动撤销已签发凭据，应逐个实例处理并轮换相关密钥。

## 7. 清理与合规边界

- 所有验证仅使用自有随机命名项目、端口、卷、网络与合成凭据；清理仅按记录的进程 PID、`--cidfile` 容器 ID、容器/网络/卷标签与自有名称执行；未按名称删除他人容器，未执行 prune，未修改其他项目或共享资源。
- 未修改镜像凭据、主机全局 Docker 配置或个人凭据；验证结束后自有容器/网络/卷残留为 0，临时状态目录与凭据已清理。
- 仓库工作树保持干净；报告、证据与本地状态文件不包含真实密钥、个人账号或本机路径。
