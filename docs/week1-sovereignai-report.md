# SovereignAI 首周开发与自测报告（v0.2.0 隔离环境实跑）

- 首周周期：12 月 27 日至 1 月 2 日；实际执行记录日期：2026-12-25（UTC 14:54–15:03，北京时间 22:54–23:03）。
- 工作区：仓库根目录（可用 `$(git rev-parse --show-toplevel)` 取得；以下命令均从仓库根执行）
- 分支：`week1/sovereignai-l3-isolation`（基于 `origin/main`）
- 基线版本：`v0.2.0`
- 基线 commit：`8b146276232faca3943b911cf5d717623f96f3a7`（标签 `v0.2.0` 的标签对象为 `85f499ed9f460bb968d53f483a15deb0b8a48fee`）
- 远端刷新：`git fetch origin` 成功（exit 0）；`origin/main` 仍为 `8b146276232faca3943b911cf5d717623f96f3a7`

## 1. 结论摘要

- 三条流程在本次新建的隔离环境中全部实测通过：工单委托、模拟退款审批、审计。`l3-check` 通过，独立 `l3-serve` 上通过真实 HTTP/MCP 调用完成 24 个请求步骤、56 项断言，并保留 20 条审计决策记录；容器停止再启动后同一租户的 20 条审计记录逐字段一致。
- 首次部署阻塞已定位并最小化处理：
  1. 会话开始时 Docker Desktop 守护进程未运行（socket 不存在）；执行 `docker desktop start` 后恢复，未改动任何登录或现有资源。
  2. 仓库默认的 `l3-serve` 使用共享端口 `8093`、共享卷 `sovereignai-l3` 与默认 `bridge` 网络；会话期间宿主上确有其他既有 `l3-serve` 容器占用 `127.0.0.1:8093` 与 `sovereignai-l3` 卷（未触碰）。已新增可选 `L3_NAME`/`L3_NETWORK` 支持、隔离预检与一键复验脚本，使用独立端口 `18093`、独立卷 `sovereignai-week1-5c4f96-l3`、独立网络 `sovereignai-week1-5c4f96-net`。
  3. 镜像前提存在风险：本地有锁定摘要的 LiteLLM 镜像（仅摘要引用可用，标签引用缺失），实跑无需拉取；但远端同名标签已漂移到新摘要，且对 `tag@锁定摘要` 执行 `docker manifest inspect` 校验失败。未改动镜像锁文件与登录状态，列入第二周风险。
- 自测：全量 79 个单元测试通过（其中 L3 6 个，含新增 2 个；LLMOps 73 个），Shell 语法与 Python 编译检查通过。
- 隔离环境最终状态：本 Worker 的 `l3-serve` 容器已停止并因 `--rm` 移除；卷 `sovereignai-week1-5c4f96-l3` 与网络 `sovereignai-week1-5c4f96-net` 保留供复测；端口 `18093` 已释放；未触碰共享资源。

## 2. 基线核实与已有实现盘点

### 2.1 基线一致性

| 检查项 | 结果 |
| --- | --- |
| `git rev-parse HEAD` | `8b146276232faca3943b911cf5d717623f96f3a7` |
| `git rev-parse v0.2.0^{commit}` | `8b146276232faca3943b911cf5d717623f96f3a7` |
| `git diff v0.2.0 HEAD` | 空（完全一致） |
| 版本号文件 | 仓库无 `VERSION`/`package.json`/`pyproject.toml`；版本由 git 标签 `v0.2.0`（及 `v0.1.0`）标识 |
| 依赖/镜像锁清单 | `deploy/compose/images.lock.env`，SHA-256 `f295e6304ca7a15674575e97fc402c655713223f01192184bb65c9aadd873896`，与基线一致 |
| 远端刷新 | `git fetch origin` 成功；`origin/main` = 基线提交 |
| 工作树 | 开始及结束均未把 `codex/l3-revocation` 或其他主检出目录作为工作区；未读取其未提交内容 |

### 2.2 工单委托、模拟退款审批、审计的现有实现与缺口

| 流程 | 基线已有代码/脚本/文档 | 已有验收 | 缺口/边界 |
| --- | --- | --- | --- |
| 工单委托 | `control-plane/tasks/server.py` 的 `/v1/issue`、`/v1/publish`、`/v1/ticket`、`/v1/delegate`；`control-plane/tasks/store.py` 的 `delegate` 与 SQLite 事务；`trust-engine/task_policy.py` 的 `validate`；`control-plane/tasks/run.sh`；`llmops/stack.sh l3-check`/`l3-serve`；`control-plane/tasks/README.md`；测试 `control-plane/tasks/check_tasks.py`、`tests/test_l3_tasks.py` | `l3-check` 覆盖非所有者、超限、跨租户、只读任务、轮换、撤销、过期、策略换版、停用 | 无跨服务委托/企业 IdP；`l3-serve` 只有端口/卷参数，缺少网络/容器名隔离参数；默认端口 `8093` 与卷 `sovereignai-l3` 是共享名称；缺少宿主侧只读预检与可复验报告脚本 |
| 模拟退款审批 | `server.py` 暴露 MCP 工具 `propose_refund`、`execute_refund` 与管理接口 `/v1/queue`、`/v1/review`；`store.py` 的 `propose`/`review`/`execute` 与 `actions` 表；`task_policy.validate_approval`；README 最小调用顺序 | `l3-check` 覆盖审批拒绝、改参、并发重放、累计限额、审批超时（单测）、审批人停用与策略换版 | 仅本地模拟账本，不接真实支付/下游幂等键；审批人由本地管理员分配；无 UI；重复执行在剩余任务额度不足时先命中累计额度校验（返回 `amount_denied`），仍拒绝扣款且余额不变 |
| 审计 | `store.py` 的 `events` 表与 `Store.run` 写入逻辑；`server.py` 的 `/v1/audit`（按 `seq` 升序，最多 500 条，`after` 分页）；README 边界说明 | `check_tasks.py` 校验已执行事件字段、租户隔离、事件中不含凭据；`tests/test_l3_tasks.py` 不直接覆盖审计分页 | 本地 SQLite，无防篡改哈希链/远端归档/保留策略；`audit`/`queue`/`authenticate` 成功事件不入库，仅失败或业务决策入库；未验证大规模分页与备份恢复 |

## 3. 前提盘点

### 3.1 操作系统与运行时

| 项目 | 实测值 | 说明 |
| --- | --- | --- |
| 操作系统 | macOS 27.2.1（Darwin 27.2.0，arm64） | Apple Silicon |
| 宿主内存/卷 | 16.0 GB；磁盘可用约 145 GiB | Docker Desktop VM 约 8.21 GB 内存、12 vCPU |
| Docker | 29.10.2，build 57d3ebd；Server `overlay2`，aarch64 | 会话开始时守护进程未运行，已执行 `docker desktop start` |
| Docker Compose | v5.8.1 | 仅检查版本；三条流程未使用 Compose 栈 |
| Python（宿主） | 3.13.5（`python3`，宿主 PATH 下） | 脚本只用标准库；满足 README 的 3.12+ |
| Node/npm | v26.12.1 / 12.2.2 | 宿主存在；仓库与本次流程不依赖 Node，无 `package.json` |
| OpenSSL | 3.0.17 | 仅 `stack.sh init` 等 Compose 流程需要；本次未使用 |
| Git | 2.54.0 | 本地提交使用 |
| 容器运行时依赖 | DHI LiteLLM 镜像内 `/opt/litellm/bin/python`（已含 FastAPI、MCP SDK、httpx、uvicorn） | 无需在宿主 `pip install`；测试依赖为 Python 标准库 |

依赖安装方式：未执行任何宿主 `pip`/`npm`/`brew` 安装；未拉取镜像或构建镜像（见第 4 节）；未修改仓库依赖清单。

### 3.2 网络与镜像仓库前提

- 三条流程本地运行不需要访问外网：`l3-check` 使用 `docker run --network none`；`l3-serve` 只发布 `127.0.0.1:18093`，容器使用独立的 bridge 网络（注意：独立 bridge 只做资源隔离，并未做出口防火墙）。
- `deploy/compose/images.lock.env` 中锁定镜像：
  - `dhi.io/litellm:1.110.0-debian13@sha256:8bdd746eecced28bdda7147c577ec3219e45747ec373572cea4a5ed2178142a6`（L3 三条流程所需）：本地 Docker 内容存储存在，镜像 ID `sha256:7b7307ef0fe272d67a00513255294b133b380565ae617c57e676267f113d4aae`，arm64/linux，created `2026-11-18T14:45:11Z`，RepoDigest 与锁定摘要一致。
  - 本地用完整摘要引用 `docker image inspect dhi.io/litellm:1.110.0-debian13@sha256:8bdd…` 成功；但标签引用 `dhi.io/litellm:1.110.0-debian13` 单独查询返回 `No such image`，`docker images -a` 显示为 `<none>` 悬空镜像。`run.sh` 使用带摘要引用，因此可直接运行，无需拉取。
  - 远端只读检查（未拉取）：`docker buildx imagetools inspect dhi.io/litellm:1.110.0-debian13` 显示当前远端标签 index 摘要已变为 `sha256:da8331f26a1f7a5729e17738e4f38804fe99ac7980dfbd3a5fd2da2c7b38e6d5`（amd64 `87b784c6…`、arm64 `a9382354…`）；锁定摘要 `8bdd…` 仍可通过 `docker buildx imagetools inspect <tag>@sha256:8bdd…` 解析。但 `docker manifest inspect dhi.io/litellm:1.110.0-debian13@sha256:8bdd…` 返回 `manifest verification failed for digest sha256:8bdd…`（exit 1），`docker manifest inspect dhi.io/redis:…@sha256:d58a…` 也类似失败。说明锁定摘要与当前标签存在漂移，真·空主机拉取需第二周核实。
  - 其他镜像（`docker.io/library/postgres:19.0-trixie`、`dhi.io/redis`、`dhi.io/langfuse`、`dhi.io/clickhouse-server` 等）不在本次范围，未拉取、未验证；本地 `docker images` 中未见这些标签。
- 镜像登录状态（只读检查，未执行 `docker login`/`logout`，未读取或输出密钥）：
  - `~/.docker/config.json` 的 `credsStore` 为 `desktop`；存在已保存的公共镜像仓库/私有 registry 凭据条目（仅做脱敏描述，不记录私有账号 ID、端点、token 或密钥）；其中 `dhi.io` 已登录（凭据存于桌面凭据存储，本次未修改）。
  - DHI 属于需登录访问的私有镜像 registry；本次因本地已有锁定摘要镜像，未实际执行 `docker pull`，因此未验证从零拉取时的登录有效性，仅确认凭据条目存在及远端标签/锁定摘要只读可解析。
  - 未创建、修改或删除任何镜像凭据、keychain 条目或仓库登录。
- 环境变量/密钥（仅名称与是否提供，不记录值）：
  - 本次流程提供：`L3_ADMIN`（运行期本地随机生成，43 字符，仅通过环境变量注入容器，未打印、未写入仓库/报告）、`L3_PORT=18093`、`L3_VOLUME=sovereignai-week1-5c4f96-l3`、`L3_NETWORK=sovereignai-week1-5c4f96-net`、`L3_NAME=sovereignai-week1-5c4f96-l3`；容器内由脚本固定 `L3_DB=/home/nonroot/tasks.sqlite`。
  - 仓库外本地状态目录由 `WEEK1_STATE_DIR` 指定（权限 700；未纳入 git），用于保存 `env.sh`（含随机管理员凭据，权限 600）、运行日志与证据 JSON；复测时建议重新生成 `L3_ADMIN` 或复用该本地文件，不要提交或外传。
  - 未提供/未使用：`LLMOPS_ENV_FILE`、`.env`、`LITELLM_MASTER_KEY`、`POSTGRES_PASSWORD`、`LITELLM_DB_PASSWORD`、`LITELLM_SALT_KEY`、`REDIS_PASSWORD`、`HF_TOKEN`、`DHI_USERNAME`/`DHI_TOKEN`（CI secrets）等；未生成 `deploy/compose/.env`，未运行 `stack.sh init`。

## 4. 隔离环境配置

| 资源 | 值 | 说明 |
| --- | --- | --- |
| 隔离前缀/项目名 | `sovereignai-week1-5c4f96` | 随机后缀；三条流程通过 `docker run` 启动（非 Compose），因此没有 Compose project name，该前缀用于卷/网络/容器名隔离；未启动 Compose 栈 |
| 宿主端口 | `127.0.0.1:18093` → 容器 `8000` | 启动前用 `lsof -nP -iTCP:18093 -sTCP:LISTEN`、`docker ps --filter publish=18093`、`orca ports --json` 确认无冲突；未使用默认 `8093` |
| 数据卷 | `sovereignai-week1-5c4f96-l3` | 新命名卷，首次创建于 `2026-12-25T14:56:10Z`；挂载到容器 `/home/nonroot`（`tasks.sqlite`）；保留供复测 |
| 网络 | `sovereignai-week1-5c4f96-net` | 独立 bridge 网络，标签 `sovereignai.week1.project=sovereignai-week1-5c4f96`；容器只连接该网络（不挂默认 `bridge`）；保留供复测 |
| 容器 | `sovereignai-week1-5c4f96-l3` | 运行 `dhi.io/litellm:1.110.0-debian13@sha256:8bdd…`；只读根文件系统、`--cap-drop ALL`、`no-new-privileges`、仅本项目源码只读挂载；`--rm`，停止后自动移除 |
| 默认资源碰撞观察 | 会话期间 `docker ps` 曾显示其他既有容器 `127.0.0.1:8093->8000/tcp` 使用镜像 `dhi.io/litellm:1.110.0-debian13`，共享卷 `sovereignai-l3` 创建于 `2026-12-24T05:39:51Z` | 未停止、未修改、未挂载该容器及其卷；仅作为默认名称冲突的实证，本 Worker 全部资源使用上述独立命名 |

说明：三条流程没有构建/拉取镜像（本地摘要命中，0 字节下载、0 秒构建），因此没有 Compose 项目、没有 Docker build 缓存、没有新增镜像标签。

## 5. 实际执行与证据

### 5.1 可复制复现命令

```sh
cd "$(git rev-parse --show-toplevel)"

# 0. 基线核实（只读）
git rev-parse HEAD
git rev-parse v0.2.0^{commit}
git diff --quiet v0.2.0 HEAD && echo "matches v0.2.0"

# 1. 隔离配置（复测时可换新的随机后缀与空闲端口）
export WEEK1_PROJECT=sovereignai-week1-5c4f96
export WEEK1_PORT=18093
export WEEK1_STATE_DIR="${TMPDIR:-/tmp}/sovereignai-week1-state-${WEEK1_PROJECT}"
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

# 2. 只读预检（不创建任何资源；检查 Docker、镜像摘要、端口、隔离命名、凭据条目）
sh scripts/week1/week1-isolated.sh preflight

# 3. 启动隔离 l3-serve（创建/复用独立网络、独立卷，等待 HTTP 就绪）
sh scripts/week1/week1-isolated.sh up

# 4. 实跑三条流程并输出脱敏证据/审计记录
sh scripts/week1/week1-isolated.sh flow
# 证据：$WEEK1_STATE_DIR/flow-evidence.json、audit.json；脚本内部为
#   python3 scripts/week1/l3_flow_check.py \
#     --base-url http://127.0.0.1:18093 \
#     --evidence "$WEEK1_STATE_DIR/flow-evidence.json" \
#     --audit-output "$WEEK1_STATE_DIR/audit.json" \
#     --project sovereignai-week1-5c4f96

# 5. 状态与停止（只停本项目命名容器，保留卷/网络供复测）
sh scripts/week1/week1-isolated.sh status
sh scripts/week1/week1-isolated.sh down

# 6. 仓库既有验收与全量单测
./llmops/stack.sh l3-check
python3 -m unittest discover -s tests -v
```

### 5.2 首次耗时

| 阶段 | 实测 | 说明 |
| --- | --- | --- |
| 镜像拉取/构建 | 0 秒；0 字节下载；无 build | 本地已有锁定摘要镜像；未执行 `docker pull`/`docker build` |
| Docker Desktop 启动 | 会话初 `docker ps` 因 socket 不存在失败；执行 `docker desktop start` 后 `docker info` 成功 | 未对启动命令单独精确计时；到首次 `l3-check` 通过（14:55:57Z–14:56:00Z）整体约 2 分钟内（含环境盘点） |
| 首次 `l3-check`（基线、未改造前） | 2.65 秒（14:55:57.763Z–14:56:00.409Z）；3 行 PASS | 无外网容器，临时 SQLite |
| 首次 `l3-serve` + 首个 HTTP 200（基线） | 14:56:10Z 启动；等待 6 秒后首个 `POST /v1/policies` 返回 HTTP 200 | 当时使用默认 bridge 网络；之后改用独立网络 |
| 隔离版 `up`（含预检，最终验证） | wall 2.08 秒；容器就绪 `ready_seconds=1.3` | 就绪探测为未认证 `POST /v1/policies` 期望 401（不写审计） |
| 隔离版 `flow`（三条流程 24 步） | 脚本内部 0.124 秒；外层 wall 0.23 秒；56 项断言通过 | 最终租户 `acme-7dd3ec` |
| 停止后重启（持久化验证） | `ready_seconds=1.02` | 同一卷、同一 `L3_ADMIN`；旧租户审计 20 条逐字段一致 |
| 改造后 `l3-check` 复测 | 2.52 秒；3 行 PASS | 见第 7 节 |

### 5.3 三条流程预期 vs 实测

最终证据来自本地状态目录中的 `flow-evidence-final.json`（由 `WEEK1_STATE_DIR` 指定，未提交到仓库；租户 `acme-7dd3ec`，任务 `08fabbca8ec741f4ab298b2e7e35aa4d`，动作 `a6c4c9b71f264adeaab1fbbc954dccdd`；所有 token 在证据中均已脱敏；以下金额单位为分）。

| 流程 | 预期 | 实测结果 | 关键请求/响应摘要 |
| --- | --- | --- | --- |
| 1 工单委托 | 仅工单所有者可委托；不得超过策略上限；委托后指定 Agent 才能读取合法任务；只读任务；非所有者/未授权 Agent/错误角色被拒 | 全部符合预期 | `POST /v1/issue` ×5 → 200（alice/user、bob/user、support/agent、worker/agent、manager/reviewer）；`POST /v1/publish` `{enabled:true,ceiling:500}` → 200 `revision=1`；`POST /v1/ticket` `{ticket:"case1-7dd3ec",owner:"alice-7dd3ec",balance:2000}` → 200；bob 委托 → 403 `out_of_scope`；alice 以 `ceiling=501` 委托 → 403 `policy_denied`；alice 以 `ceiling=500,ttl=600` 委托 support → 200 `task=08fabbca…, revision=1`；support `tools/list` → 3 个工具；support `read_ticket` → 200 `balance=2000`；bob `tools/list` → 403（非 agent 不能进入 MCP）；worker（另一 agent）`read_ticket` → 200 `{outcome:"denied", reason:"wrong_agent"}` |
| 2 模拟退款审批 | 超限提案被拒；提案进入审批队列；所有者不能审批；经理批准后可单次执行；重复执行被拒且余额只扣一次 | 全部符合预期 | support `propose_refund(amount=501)` → 200 `{outcome:"denied",reason:"amount_denied"}`；support `propose_refund(amount=300)` → 200 `{outcome:"approval_required",action:a6c4c9b7…}`；manager `queue` → `pending[0]` 含该动作 `amount=300`；alice `review` → 403 `wrong_role`；manager `review approve=true` → 200 `{outcome:"approved"}`；support `execute_refund` → 200 `{outcome:"executed",amount:300}`；重复 `execute_refund` → 200 `{outcome:"denied",reason:"amount_denied"}`（任务累计额度剩余 200 < 300，先命中额度校验；未重复扣款）；最终 `read_ticket` → 200 `balance=1700` |
| 3 审计 | 返回本租户按 seq 升序的决策记录；已执行事件关联 actor/owner/agent/ticket/action/amount；分页正确；不含 token/admin 凭据 | 全部符合预期 | `POST /v1/audit {tenant:"acme-7dd3ec",after:0}` → 200，20 条事件（seq 75–94，因同一隔离卷复用了本次会话前面基线与迭代运行的序号；租户过滤正确）；`after=75` → 19 条，等于 `events[1:]`；全部事件租户为 `acme-7dd3ec`；`execute/executed` 唯一 1 条，字段与任务/动作/工单/金额 300 一致；事件 JSON 中检索不到任何签发 token 与管理员凭据 |

### 5.4 审计记录证据（最终运行，租户 `acme-7dd3ec`）

| seq | op | actor | outcome | task | action | ticket | owner/agent | amount | revision |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 75 | issue | admin | allowed | - | - | - | - | - | 0 |
| 76 | issue | admin | allowed | - | - | - | - | - | 0 |
| 77 | issue | admin | allowed | - | - | - | - | - | 0 |
| 78 | issue | admin | allowed | - | - | - | - | - | 0 |
| 79 | issue | admin | allowed | - | - | - | - | - | 0 |
| 80 | publish | admin | allowed | - | - | - | - | - | 1 |
| 81 | ticket | admin | allowed | - | - | - | - | - | 1 |
| 82 | delegate | bob-7dd3ec | out_of_scope | - | - | - | - | - | 1 |
| 83 | delegate | alice-7dd3ec | policy_denied | - | - | - | - | - | 1 |
| 84 | delegate | alice-7dd3ec | allowed | `08fabbca…` | - | case1-7dd3ec | alice / support | - | 1 |
| 85 | read | support-7dd3ec | allowed | `08fabbca…` | - | case1-7dd3ec | alice / support | - | 1 |
| 86 | authenticate | bob-7dd3ec | wrong_role | - | - | - | - | - | 1 |
| 87 | read | worker-7dd3ec | wrong_agent | `08fabbca…` | - | case1-7dd3ec | alice / support | - | 1 |
| 88 | propose | support-7dd3ec | amount_denied | `08fabbca…` | - | case1-7dd3ec | alice / support | - | 1 |
| 89 | propose | support-7dd3ec | approval_required | `08fabbca…` | `a6c4c9b7…` | case1-7dd3ec | alice / support | 300 | 1 |
| 90 | review | alice-7dd3ec | wrong_role | `08fabbca…` | `a6c4c9b7…` | case1-7dd3ec | alice / support | 300 | 1 |
| 91 | review | manager-7dd3ec | approved | `08fabbca…` | `a6c4c9b7…` | case1-7dd3ec | alice / support | 300 | 1 |
| 92 | execute | support-7dd3ec | executed | `08fabbca…` | `a6c4c9b7…` | case1-7dd3ec | alice / support | 300 | 1 |
| 93 | execute | support-7dd3ec | amount_denied | `08fabbca…` | `a6c4c9b7…` | case1-7dd3ec | alice / support | 300 | 1 |
| 94 | read | support-7dd3ec | allowed | `08fabbca…` | - | case1-7dd3ec | alice / support | - | 1 |

- 已执行事件（seq 92）完整字段：`actor=support-7dd3ec`、`owner=alice-7dd3ec`、`agent=support-7dd3ec`、`ticket=case1-7dd3ec`、`task=08fabbca8ec741f4ab298b2e7e35aa4d`、`action=a6c4c9b71f264adeaab1fbbc954dccdd`、`amount=300`、`outcome=executed`、`revision=1`。
- 持久化证据：执行 `down`（停止容器）→ `up`（同卷重启，容器 ID 改变）后，使用同一管理员凭据查询 `acme-7dd3ec` 的 `/v1/audit`，返回 20 条事件，与重启前 `audit-final.json` 完全一致（`audit-final-after-restart.json`）。

### 5.5 证据文件位置（本地状态目录，未提交到仓库）

- `$WEEK1_STATE_DIR/flow-evidence-final.json`：24 步请求/响应摘要（已脱敏）、56 条断言、任务/动作 ID、20 条审计事件。
- `$WEEK1_STATE_DIR/audit-final.json`、`audit-final-after-restart.json`：审计记录与重启对比。
- `$WEEK1_STATE_DIR/` 下的运行日志：`up-final.log`、`flow-final.log`、`l3-serve.log`、`preflight.log`、`preflight-conflict.log`、`l3-check-baseline.log`、`l3-check-final.log`、`unittest-all.log`、`flow-evidence-run1.json`、`flow-evidence-baseline.json`。
- `$WEEK1_STATE_DIR/env.sh`：含本次随机 `L3_ADMIN`，权限 600，仅本机复测使用，**不得提交或外传**。

## 6. 阻塞、最小修复与复测

### 6.1 阻塞/发现清单

1. **首次部署阻塞：Docker 守护进程未运行**
   - 现象：初始 `docker ps` 报 `failed to connect to the docker API at unix://$HOME/.docker/run/docker.sock ... connect: no such file or directory`（`$HOME` 为执行用户主目录）。
   - 处理：执行 `docker desktop start`（只启动引擎，不登录/登出、不改配置）；随后 `docker info` 正常。未发现现有容器被本 Worker 启动或修改（现有容器保持 `Exited` 状态）。
   - 复测预防：`week1-isolated.sh preflight` 检查 `docker info`，失败时提示先启动 Docker Desktop/dockerd。
2. **隔离缺口：默认端口/卷/默认网络冲突**
   - 现象：会话期间宿主存在其他既有 `l3-serve` 容器占用 `127.0.0.1:8093` 和卷 `sovereignai-l3`；原 `run.sh` 仅支持 `L3_PORT`/`L3_VOLUME`，不支持容器名/网络，且默认接入 Docker `bridge`。若直接使用默认命令会撞端口并共享网络/卷。
   - 最小修复：`control-plane/tasks/run.sh` 增加可选 `L3_NAME`（容器名）与 `L3_NETWORK`（独立网络），未设置时行为与基线完全一致；`scripts/week1/week1-isolated.sh` 强制项目名以 `sovereignai-week1-` 开头，并校验卷/网络/容器名均以项目名开头，拒绝 `sovereignai-l3` 等共享名称，启动前检查 `lsof`、`docker ps publish`、`orca ports --json`。
   - 复测：预检正常通过；用临时本地监听 `127.0.0.1:18094` 验证预检返回 `FAIL host port 18094 is in use by another process (lsof)` 与 `FAIL ... reported by orca ports`（exit 1）；用 `WEEK1_PROJECT=sovereignai-opc` 或 `WEEK1_VOLUME=sovereignai-l3` 验证被隔离护栏拒绝（exit 2）。
3. **镜像前提风险：本地仅有摘要引用，远端标签已漂移**
   - 现象：本地 `dhi.io/litellm:1.110.0-debian13` 标签不可 inspect，但锁定摘要引用可运行；远端同名标签 index 摘要为 `sha256:da8331…`，与锁定 `sha256:8bdd…` 不一致；`docker manifest inspect tag@锁定摘要` 失败。
   - 本次处理：使用本地已有摘要镜像完成全部实跑，未拉取、未修改 `images.lock.env`、未改登录；新增预检只检查完整摘要引用是否在本地，不误报标签缺失。
   - 残余风险：真·空主机从 DHI 拉取锁定摘要的行为未实测；第二周需在干净环境用获批登录验证拉取并决定是否评审更新镜像锁。
4. **行为观察（非阻塞，未改业务逻辑）**
   - 重复执行同一已批准动作时，若任务累计额度剩余小于动作金额（500-300=200<300），`validate` 先返回 `amount_denied`，而不是 `approval_inactive`；结果均为 denied，未重复扣款，余额保持 1700。已在证据与报告中如实记录，未修改策略逻辑；建议第二周澄清错误语义或调整校验顺序并补对应测试。
   - 审计事件 `seq` 连续递增，跨运行共享同一隔离卷时新租户的 seq 不从 1 开始（属正常全局序号）；租户过滤与分页正确。

### 6.2 改动文件列表

| 文件 | 类型 | 说明 |
| --- | --- | --- |
| `control-plane/tasks/run.sh` | 修改 | `l3-serve` 支持可选 `L3_NAME`、`L3_NETWORK`；默认行为不变 |
| `control-plane/tasks/README.md` | 修改 | 补充共享默认名称风险、隔离环境变量与首周脚本/报告入口 |
| `scripts/week1/week1-isolated.sh` | 新增（可执行） | 隔离预检/启动/流程验证/状态/停止；只操作 `sovereignai-week1-*` 资源；不打印凭据；卷默认保留 |
| `scripts/week1/l3_flow_check.py` | 新增（可执行） | 宿主侧标准库 HTTP/MCP 客户端；验证委托、退款审批、审计三条流程并输出脱敏证据与审计记录 |
| `tests/test_l3_tasks.py` | 修改 | 新增 `RunScriptIsolation` 2 个单测：默认参数保持 legacy bridge/端口/卷；可选 `L3_NAME`/`L3_NETWORK` 正确透传（用 PATH 中 stub docker，无需守护进程） |
| `docs/week1-sovereignai-report.md` | 新增 | 本中文报告 |

## 7. 自测结果

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 仓库既有 L3 验收（基线） | `./llmops/stack.sh l3-check` | PASS，3 行通过，2.65 秒（14:55:57Z–14:56:00Z）；使用 `--network none`，无外网 |
| 仓库既有 L3 验收（改动后） | `./llmops/stack.sh l3-check` | PASS，3 行通过，2.52 秒 |
| 全量单元测试 | `python3 -m unittest discover -s tests -v` | `Ran 79 tests in 18.448s`，`OK`；其中 `tests/test_l3_tasks.py` 6 个（4 个既有策略测试 + 2 个新增隔离参数测试），`test_llmops*.py` 73 个 |
| 隔离预检（正常） | `sh scripts/week1/week1-isolated.sh preflight` | exit 0；Docker 可达、镜像摘要命中、端口空闲、`dhi.io` 凭据条目存在（只读）、命名隔离通过 |
| 隔离预检（端口冲突） | 临时监听 `127.0.0.1:18094` 后 `WEEK1_PORT=18094 sh scripts/week1/week1-isolated.sh preflight` | exit 1；lsof 与 orca ports 均报 FAIL（docker publish 检查无冲突） |
| 隔离护栏（共享资源） | `WEEK1_PROJECT=sovereignai-opc … preflight`；`WEEK1_VOLUME=sovereignai-l3 … preflight` | 均 exit 2 拒绝 |
| 宿主侧三条流程实跑 | `sh scripts/week1/week1-isolated.sh flow` | exit 0；24 步、56 项断言、耗时 0.124 秒；20 条审计事件 |
| 重启持久化 | `down` → `up` → `/v1/audit` 对比 | 同租户 20 条事件逐字段一致；容器 ID 变化、卷不变 |
| Shell 语法 | `for f in llmops/stack.sh control-plane/tasks/run.sh control-plane/guardrails/kya.sh scripts/week1/week1-isolated.sh; do sh -n "$f" || exit 1; done` | 全部通过 |
| Python 编译 | `python3 -m compileall -q llmops/scripts tests scripts/week1` | 通过 |
| 基础安全边界 | 检查容器挂载/网络/权限 | 只读根文件系统、`--cap-drop ALL`、`no-new-privileges`、代码只读绑定挂载、仅独立网络、仅 loopback 端口 |

说明：单元测试中 `test_llmops*.py` 的 73 个测试为仓库既有契约测试（Compose 渲染/运维等，虚拟环境/临时目录；未触碰共享 Docker 资源），全部通过。

## 8. 未验证项

- **从零拉取 DHI 私有镜像**：本次使用本地已有锁定摘要镜像，未执行 `docker pull`；未验证当前 DHI 登录对锁定摘要的实际拉取授权（只读确认凭据条目存在、远端标签可解析、锁定摘要 `buildx imagetools` 可解析；`manifest inspect tag@digest` 失败）。未执行 `docker login/logout`。
- **`./llmops/stack.sh kya-check`**：未运行。该验收需启动 PostgreSQL 19（`postgres:19.0-trixie` 本地未见，需拉取）与真实 LiteLLM 迁移、Agent 注册与护栏，超出首周三流程最小范围。
- **`./llmops/stack.sh guardrails-check`**：未运行（同属相邻 L3.2 能力，不属三条流程范围）。
- **完整 OPC / 企业版 Compose 栈、Ollama/vLLM 模型权重与推理、Langfuse、备份恢复演练**：未启动、未验证；本次未创建 `.env`，未拉取模型或大型镜像。
- **跨平台/跨 Docker 版本**：仅在 macOS 27.2.1 arm64 + Docker Desktop 29.10.2/Compose 5.8.1 上验证；未在 Linux 或不同 Compose 版本上复测 `L3_NETWORK`/脚本。
- **网络出口隔离**：`l3-serve` 使用独立 bridge 网络（资源隔离），但未启用 `--internal`/出口防火墙；`l3-check` 为 `--network none`。如需无外网运行 `l3-serve`，需另行验证内部网络与发布端口的组合。
- **真实外部写操作/支付/企业 IdP/防篡改审计/多实例并发**：基线明确未实现，本次未扩展。
- **`L3_NETWORK` 变更对现有用户的回归**：仅验证默认行为不变（单测 stub docker）与隔离模式实跑；未在 Linux/其他 Docker 引擎上验证。

## 9. 隔离环境最终状态

- 容器：`sovereignai-week1-5c4f96-l3` 已停止并由 `--rm` 移除；`docker ps` 无本 Worker 容器；端口 `127.0.0.1:18093` 空闲（`lsof` 确认）。
- 卷：`sovereignai-week1-5c4f96-l3` **保留**（未删除），供复测/审计复查；其中仅含本次合成测试数据（多次运行的合成租户，最终运行租户 `acme-7dd3ec` 有 20 条审计记录）。
- 网络：`sovereignai-week1-5c4f96-net` **保留**（0 个容器连接），供 `up` 直接复用；未连接任何共享容器。
- 共享资源：未触碰既有容器/卷/网络/登录；既有 `sovereignai-l3` 卷仍为 `2026-12-24T05:39:51Z` 创建状态、未挂载；既有容器仍为 `Exited`；未执行任何 prune/清理、未登录/登出。
- Docker Desktop：由本 Worker 从“未运行”启动并保持运行（避免影响同期其他任务）；未修改任何 Docker 设置或凭据。
- 仓库：提交位于分支 `week1/sovereignai-l3-isolation`（基于 `origin/main`）；`deploy/compose/.env` 不存在；工作树不包含临时日志/密钥/证据。

## 10. 风险与第二周建议

1. **镜像摘要/标签漂移（高优先级）**：在干净环境用获批 DHI 凭据验证锁定摘要 `sha256:8bdd…` 的 `docker pull`；评审是否将 `images.lock.env` 更新到当前 DHI 索引摘要 `sha256:da8331…`（需同步验证运行时契约、SBOM/签名、arm64/amd64 与 `smoke`/`l3-check`），或固定可用的离线镜像包；在预检中增加可选远端摘要核对（默认离线不访问网络）。
2. **默认资源碰撞**：建议将 `l3-serve` 默认值改为显式要求隔离命名，或在启动时默认检查端口/卷占用并提示；为 L3 增加项目标签/名称约定，减少共享开发机误撞。
3. **审计可信度**：当前 SQLite 审计缺少防篡改链、归档与保留策略；第二周可补哈希链/导出校验、备份恢复演练；同时考虑 `audit` 的 `execute` 重放语义澄清（先判审批状态或明确返回码）。
4. **网络/安全边界**：独立网络不等于出口隔离；如需离线或受控出口，评估 `--internal` 网络或网络策略，并在 Linux 目标环境复测；继续只向 `127.0.0.1` 发布端口。
5. **补齐相邻验收**：在获批环境执行 `kya-check`（需 PostgreSQL 19 镜像拉取）、`guardrails-check`，以及 OPC Compose 首次拉取/启动/`smoke`，确认全链路镜像与凭据前提。
6. **范围外功能**：真实退款支付、企业 IdP、跨服务委托、分布式撤销、生产级幂等/对账仍属后续规划，不应在首周伪装为已实现。

## 11. 精确复测命令

复用本次保留的隔离卷/网络（推荐，验证持久化；每次 flow 会使用新的随机租户标签，不影响历史数据）：

```sh
cd "$(git rev-parse --show-toplevel)"
export WEEK1_PROJECT=sovereignai-week1-5c4f96
export WEEK1_PORT=18093
export WEEK1_STATE_DIR="${TMPDIR:-/tmp}/sovereignai-week1-state-${WEEK1_PROJECT}"
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
sh scripts/week1/week1-isolated.sh preflight
sh scripts/week1/week1-isolated.sh up
sh scripts/week1/week1-isolated.sh flow
sh scripts/week1/week1-isolated.sh status
sh scripts/week1/week1-isolated.sh down

./llmops/stack.sh l3-check
python3 -m unittest discover -s tests -v
```

如需从完全空白卷重新验证（建议用新的随机后缀与空闲端口，避免与本次资源混用）：

```sh
cd "$(git rev-parse --show-toplevel)"
export WEEK1_PROJECT="sovereignai-week1-$(python3 -c 'import secrets; print(secrets.token_hex(3))')"
export WEEK1_PORT=18095   # 先用 lsof/docker ps/orca ports --json 确认为空闲
export WEEK1_STATE_DIR="${TMPDIR:-/tmp}/sovereignai-week1-state-${WEEK1_PROJECT}"
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
sh scripts/week1/week1-isolated.sh preflight
sh scripts/week1/week1-isolated.sh up
sh scripts/week1/week1-isolated.sh flow
sh scripts/week1/week1-isolated.sh status
sh scripts/week1/week1-isolated.sh down
```

查看实跑审计证据（由上面的 `flow` 输出到本地状态目录，未提交到仓库）：

```sh
python3 -m json.tool "$WEEK1_STATE_DIR/audit.json"
python3 -m json.tool "$WEEK1_STATE_DIR/flow-evidence.json" | head -40
```

## 12. 本地容器运行时（Docker）可用方式与阻塞解除条件（供 CTO 独立复测）

针对“测试侧发现 Docker 默认套接字不可用”：本机已确认存在可用的本地容器运行时，方式为**安全启动已安装的本地 Docker Desktop 引擎**（`docker desktop start`），无需也不得连接远程运行时或修改全局上下文/配置/登录。以下是本机实测记录。

### 12.1 初始症状与精确错误

- 会话开始时 Docker Desktop 未运行：
  - `docker ps` 报错：`failed to connect to the docker API at unix://$HOME/.docker/run/docker.sock; check if the path is correct and if the daemon is running: dial unix $HOME/.docker/run/docker.sock: connect: no such file or directory`（exit 1；`$HOME` 为执行用户主目录）。
  - `docker desktop status` 输出：`Could not retrieve status. Is Docker Desktop running? You can start Docker Desktop by running 'docker desktop start'.`
  - `/var/run/docker.sock -> ~/.docker/run/docker.sock` 符号链接存在，但目标 `~/.docker/run/docker.sock` 当时不存在；Docker 上下文 `desktop-linux` 指向该 socket，`DOCKER_HOST`/`DOCKER_CONTEXT` 均未设置。

### 12.2 本次确认可用的本地方式（已实际验证）

1. 现有安装与上下文：Docker Desktop 已安装；`docker --version` 为 Docker 29.10.2（build 57d3ebd）；`docker compose version` 为 v5.8.1；`docker context show` 为 `desktop-linux`（本机默认，未切换）；`docker context ls` 中 `desktop-linux *` 的 endpoint 为 `unix://$HOME/.docker/run/docker.sock`。
2. 安全启动本地引擎（本次采用并成功）：在仓库根目录执行：

   ```sh
   docker desktop start
   docker info --format '{{.ServerVersion}} {{.Driver}} {{.Architecture}} {{.OperatingSystem}}'
   ```

   实测结果：`docker desktop start` exit 0；随后 `docker desktop status` 为 `Status running`；`docker info` 返回 `29.10.2 overlay2 aarch64 Docker Desktop`；`~/.docker/run/docker.sock` 出现并可连接。该操作只启动已安装的本地引擎，不连接远程主机、不修改 `~/.docker/config.json`、不切换上下文、不更改镜像仓库登录。
3. 若引擎已在运行但当前进程需要显式指定本地端点，可只在当前 shell/进程内使用（不写配置、不改全局上下文）：

   ```sh
   # 二选一，仅当前进程生效；不要执行 docker context use，不要改 ~/.docker/config.json
   export DOCKER_HOST="unix://$HOME/.docker/run/docker.sock"
   # 或
   export DOCKER_CONTEXT=desktop-linux
   ```

   本机启动 Docker Desktop 后默认上下文直接可用，本次没有导出 `DOCKER_HOST`/`DOCKER_CONTEXT`，也没有修改任何全局配置。
4. 启动后按本报告第 5/11 节命令即可独立复测；实测 `sh scripts/week1/week1-isolated.sh preflight` 可检查 `docker info`、镜像摘要、端口、隔离命名和凭据条目（只读）并输出 `PASS Docker engine reachable`。

### 12.3 若仍受阻：阻塞记录与非容器本地验证

- 精确阻塞步骤与错误示例（只在本进程用不可达 `DOCKER_HOST` 模拟，未改全局配置）：

  ```sh
  DOCKER_HOST=unix:///nonexistent.sock docker info
  # failed to connect to the docker API at unix:///nonexistent.sock; check if the path is correct and if the daemon is running: dial unix /nonexistent.sock: connect: no such file or directory

  DOCKER_HOST=unix:///nonexistent.sock sh scripts/week1/week1-isolated.sh preflight
  # FAIL Docker engine unavailable; start Docker Desktop/dockerd and retry（exit 1）
  ```

- 在本地运行时不可用的条件下，可完成的非容器本地验证（本次已在 `DOCKER_HOST=unix:///nonexistent.sock` 下实测通过，退出码 0）：

  ```sh
  cd "$(git rev-parse --show-toplevel)"
  DOCKER_HOST=unix:///nonexistent.sock python3 -m unittest discover -s tests -p 'test_l3_tasks.py' -v
  # Ran 6 tests in 0.126s，OK（含 2 个基于 PATH stub docker 的隔离参数单测，不依赖守护进程）
  DOCKER_HOST=unix:///nonexistent.sock python3 -m unittest discover -s tests -p 'test_llmops*.py'
  # Ran 73 tests in 14.427s，OK（Compose 配置/契约测试，不需要运行中的 Docker 守护进程）
  for f in llmops/stack.sh control-plane/tasks/run.sh control-plane/guardrails/kya.sh scripts/week1/week1-isolated.sh; do sh -n "$f" || exit 1; done
  python3 -m compileall -q llmops/scripts tests scripts/week1
  ```

- 非容器验证不能替代三条流程的容器实跑；三条流程的**阻塞解除条件**是：提供可用的本机 Docker 守护进程（启动已安装的 Docker Desktop，如 `docker desktop start`；或由执行环境明确提供本地 endpoint 后仅在当前进程设置 `DOCKER_HOST`/`DOCKER_CONTEXT` 指向该本地 socket），且不要连接远程、不要重置/清理共享资源、不要更改登录。满足后执行第 5/11 节命令即可复测。

### 12.4 约束遵守与补充核查时的状态

- 本次未做：未连接远程 Docker；未执行 `docker context use` 或修改全局上下文；未修改 `~/.docker/config.json`、`daemon.json` 或任何镜像仓库登录；未设置持久环境变量；未执行 `docker system/volume/network prune`、reset 或共享资源清理；未启动/停止/修改既有共享容器、卷或网络。
- 补充核查时（2026-12-25T15:04Z）：Docker Desktop 运行中，`docker context show` 为 `desktop-linux`，`docker info` 正常；`DOCKER_HOST`/`DOCKER_CONTEXT` 未设置；本 Worker 隔离容器仍为停止状态，卷 `sovereignai-week1-5c4f96-l3` 与网络 `sovereignai-week1-5c4f96-net` 保留供复测，端口 `18093` 空闲。
- 相关日志保存在本地状态目录：`$WEEK1_STATE_DIR/preflight-no-daemon.log`（预检阻塞输出）、`$WEEK1_STATE_DIR/llmops-no-daemon.log`（73 项契约测试无守护进程通过记录）。
