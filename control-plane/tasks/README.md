# L3 初版 · 客服工单委托与 MCP 审批

本地单机参考实现。管理 API、[L5 校验](../../trust-engine/task_policy.py)和工单 MCP 共用一个容器。SQLite 事务内重新校验身份、任务、策略与审批，同时更新余额、消费审批并写入审计。工单仅含不透明编号、归属和测试余额，不接支付系统。

[L3 管理后台 · 构建、登录和角色权限](../console/README.md)

## 验收

在仓库根目录运行。默认使用官方公开镜像，免登录即可运行；如需改用强烈建议的 Docker Hardened Images（DHI），先执行 `docker login dhi.io`，再设置 `SOVEREIGNAI_IMAGES=dhi`。未登录时会提示先执行 `docker login dhi.io`。

```sh
./llmops/stack.sh l3-check
./llmops/stack.sh kya-check
```

第一条在无外网容器内启动 HTTP 服务，用四类凭据调用管理接口与四个 MCP 工具。覆盖跨租户、工单归属、只读任务、轮换、审批拒绝、改参、重复并发执行、累计限额、撤销、过期、策略换版、停用和审计。第二条另启动 PostgreSQL 与真实 LiteLLM，把注册返回的 Agent ID 用于同一套工单验收，并验证[聊天护栏](../guardrails/README.md)。测试结束清理临时数据。

## 本地运行

### 启动、状态、停止

需要 Docker 与 Docker Compose。在仓库根目录执行：

```sh
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export L3_VOLUME="l3-local-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
./llmops/stack.sh l3-serve
```

`l3-serve` 等服务就绪后返回，**L3 留在后台运行**。关闭终端不会停止它。查看状态和停止（使用同一个 `L3_VOLUME`）：

```sh
./llmops/stack.sh l3-status
./llmops/stack.sh l3-stop
```

`l3-stop` 删除容器和网络，保留数据卷。用同一个 `L3_VOLUME` 再次启动，数据仍在。请记下卷名：之后的状态、停止、升级和应急操作都要用它。

| 入口 | 默认地址 | 用途 |
| --- | --- | --- |
| 主入口 | `http://127.0.0.1:8093` | 管理接口 `/v1/`、MCP `/mcp`、管理后台 `/console/`；也接受撤销和停用 |
| 撤销入口 | `http://127.0.0.1:8094` | **只接受** `POST /v1/revoke` 和 `POST /v1/disable`，其他路径 404，其他方法 405。鉴权与主入口相同。主入口拥挤时用它 |

两个端口都只绑定 `127.0.0.1`。

| 变量 | 说明 |
| --- | --- |
| `L3_VOLUME` | 必填。独立的 Docker 卷名。不要使用其他实例的卷 |
| `L3_ADMIN` | `l3-serve` 必填，至少 32 个可见 ASCII 字符（0x21 至 0x7E），不可含空格、制表符、CR、LF 或中文，不裁剪、不改写。换一个值重新启动就会替换管理员凭据。不要交给 Agent |
| `L3_PORT` | 主入口端口，默认 8093 |
| `L3_CONTROL_PORT` | 撤销入口端口，默认 `L3_PORT` + 1 |
| `L3_PROJECT` | Compose 项目名，默认等于 `L3_VOLUME`。设置过就要在 `l3-status` 和 `l3-stop` 时也设置。不能等于 `L3_REGISTRY_PROJECT` |
| `L3_AGENT_CONCURRENCY` | 每个凭据的普通操作并发数，默认 4 |

同一台机器运行多个实例时，为每个实例设置不同的 `L3_VOLUME`、`L3_PORT` 和 `L3_CONTROL_PORT`。撤销入口默认占用下一个端口，所以 8093 和 8094 不能同时作为两个实例的 `L3_PORT`。

`l3-serve` 遇到以下情况返回非 0，不改动已有容器：

- 端口不是 1–65535 的整数、两个端口相同，或端口已被其他程序占用。
- 数据卷正被另一个项目的容器使用。卷内还有一把独占锁，绕过本脚本直接启动第二个容器也会因 `already locked` 退出。e9711ca 及更早版本没有这把锁。
- Compose 项目里有不属于本卷 L3 的容器或网络。`l3-stop` 和 `l3-status` 同样拒绝。

首次启动失败时，本次创建的容器和网络会被删除，数据卷保留。已有实例更换设置后启动失败时，容器留在原处，用 `l3-status` 查看原因。

**撤销只对当前实例有效。** 主机上有其他 L3 容器时，`l3-serve` 会打印 `NOTICE`，列出它们的名称、数据卷、状态和端口，包括没有标签的旧版容器。每个实例有自己的账本和凭据，在这里撤销对它们无效。要同时切断，请逐个实例撤销，或在 LiteLLM 删除该 Agent 的密钥（仅限已启用注册库联动的实例）。

### 异常退出与 Docker 重启

容器使用 `restart: unless-stopped`：

- L3 或代理异常退出后，Docker 自动重启，次数不限。
- Docker 或主机重启后，容器自动恢复。用 `docker stop` 或 `docker kill` 停掉的容器除外。
- `l3-status` 在容器缺失、停止、不健康或入口无应答时返回非 0，并打印 `PROBLEM` 和恢复命令。

为了自动恢复，`L3_ADMIN`、`L3_MCP_KEY` 等环境变量保存在容器配置里，直到执行 `l3-stop`。能使用本机 Docker 的人可以读到它们。

### 升级

从本版本升级到更新的版本，数据卷不变。`L3_ADMIN` 必须至少 32 个可见 ASCII 字符（0x21 至 0x7E），不裁剪、不改写。容器直接挂载源码，原地更新代码后旧容器如果重启，会按新规则检查 `L3_ADMIN`。

1. **先在旧版本用合规的新密钥执行 `l3-serve`，再更新代码。** 如果当前 `L3_ADMIN` 不合规（例如少于 32 个字符、含空格、制表符、CR、LF 或中文），先在旧版本生成新的合规密钥并用原设置执行 `l3-serve`；否则跳过此步。
2. 更新代码。
3. 用原来的 `L3_VOLUME`、`L3_ADMIN`、端口和 `L3_PROJECT` 再次执行 `l3-serve`。代码、代理配置或设置有变化的容器会重建，期间服务短暂中断。没有变化时容器保持不动。
4. 执行 `l3-status`，确认返回 0。

**已经起不来时：** 生成新的合规密钥，用原来的 `L3_VOLUME`、端口和 `L3_PROJECT` 再次执行 `l3-serve`；已有租户、用户凭据和任务不受影响。不要为更换密钥删除数据卷。`server.py` 的拒绝原因放在日志最后一行（l3-status 只显示末 3 行）。

从前台运行的旧版本（使用 `port_forward.py` 的版本）升级：

1. 执行 `docker ps -a`，找出旧容器，包括名称以 `l3-serve-`、`l3-forward-` 开头但没有标签的。
2. 在旧版本的终端按 Ctrl+C，或对服务容器执行 `docker stop <容器>`。确认它们已停止。
3. 如有 e9711ca 及更早版本留下的容器，确认不再需要后删除。它们没有卷锁，再次启动会与新版本同时写同一个卷。
4. 更新代码，用原来的 `L3_VOLUME` 执行 `l3-serve`。
5. 从启动脚本中移除 `L3_NAME`、`L3_NETWORK`。它们已取消，设置后会报错。`L3_PROXY_*`、`L3_GUARD_*` 也已取消，设置后不起作用。

### 回滚

数据格式没有变化，旧版本可以直接使用同一个卷。旧代码没有 `l3-stop`，所以顺序不能颠倒：

1. **先用当前代码**执行 `l3-stop`。
2. 切换到旧代码。
3. 用原来的 `L3_VOLUME` 和 `L3_ADMIN` 执行旧版本的 `l3-serve`。

忘记先停止时，旧版本会因为卷被占用而拒绝启动，新版本继续服务。

### 应急撤销和停用

按顺序尝试：

1. 主入口 8093 失败或很慢时，把同一个请求发到撤销入口 8094。返回 429 `busy_not_applied` 时，撤销没有生效，1 秒后重试。每个凭据的撤销名额由两个入口共用，所以换入口不能代替重试。
2. 两个端口都不可用时，在 L3 容器内执行。这不经过端口和代理。

**急停一个 Agent 时，先在 L3 停用它的身份（`disable`），再删除 LiteLLM 中的上游密钥。** 停用提交后，L3 立即拒绝它的所有新请求。如果先删上游密钥，正在等待写锁的请求可能已经通过上游检查，仍会被放行。

第 2 种方法使用容器内的 `/tasks/emergency_control.py`。它只接受 `revoke` 和 `disable`，从标准输入读取 JSON，总超时 15 秒。`l3-status` 会打印完整的 `docker exec` 命令。也可以用数据卷名查找容器：

凭据必须能放进 HTTP 请求头且不含控制字符：含 NUL、制表符、CR、LF、CRLF 等控制字符，或无法编码进请求头的字符（例如中文），会在发送请求前以退出码 2 拒绝，stdout 为空，stderr 只有固定提示，请求数 0。其余凭据（包括不符合上文 32 个可见 ASCII 规则的旧密钥，例如较短或带空格的旧密钥）按原样发送，以便旧密钥实例仍能急停。凭据请在一行内隐藏输入，不要把换行粘进输入。

```sh
L3_CONTAINER=$(docker ps -q --filter "label=sovereignai.l3.volume=$L3_VOLUME" --filter label=sovereignai.l3.service=server)
# 容器内 Python 路径随镜像集不同（官方镜像与 DHI），直接取该容器自己的入口
L3_PYTHON=$(docker inspect -f '{{index .Config.Entrypoint 0}}' "$L3_CONTAINER")

# 用户撤销：凭据从终端隐藏读取（一行，不回显，也不进入命令行参数、shell 历史或进程列表），任务 ID 按提示输入
printf '用户凭据（隐藏输入）: ' >&2
stty -echo 2>/dev/null || true
IFS= read -r L3_CREDENTIAL
stty echo 2>/dev/null || true
printf '\n' >&2
printf '任务 ID: ' >&2
IFS= read -r L3_TASK
printf '{"op":"revoke","token":"%s","body":{"task":"%s"}}\n' "$L3_CREDENTIAL" "$L3_TASK" |
  docker exec -i "$L3_CONTAINER" "$L3_PYTHON" /tasks/emergency_control.py
unset L3_CREDENTIAL L3_TASK

# 管理员停用：管理员凭据同样从终端隐藏读取（一行），租户与身份 ID 按提示输入
printf '管理员凭据（隐藏输入）: ' >&2
stty -echo 2>/dev/null || true
IFS= read -r L3_CREDENTIAL
stty echo 2>/dev/null || true
printf '\n' >&2
printf '租户: ' >&2
IFS= read -r L3_TENANT
printf '身份 ID: ' >&2
IFS= read -r L3_ID
printf '{"op":"disable","token":"%s","body":{"tenant":"%s","id":"%s"}}\n' "$L3_CREDENTIAL" "$L3_TENANT" "$L3_ID" |
  docker exec -i "$L3_CONTAINER" "$L3_PYTHON" /tasks/emergency_control.py
unset L3_CREDENTIAL L3_TENANT L3_ID
```

成功时退出码为 0，输出 `{"outcome":"allowed"}`。失败时退出码非 0；命令不回显服务端响应内容、提交的任务/租户/身份或凭据，只输出固定状态或已知拒绝原因（例如 422 不会回显提交内容）。凭据含控制字符或无法放入请求头时按上文退出码 2 处理。端口恢复后可用 `/v1/audit` 或 `/v1/timeline` 核对。L3 容器本身停止时，这个命令也不可用，先按 `l3-status` 的提示恢复。

**不要把真实凭据写进命令行参数、脚本文件或 shell 历史。** 上面的命令隐藏输入，并通过标准输入传递 JSON。凭据也可以从权限为 `600` 的文件读入（`IFS= read -r L3_CREDENTIAL < "$HOME/.l3-credential"`，用完 `unset`）。`L3_ADMIN`、`L3_MCP_KEY` 和其他凭据同样只通过环境变量、秘密管理工具或权限为 600 的文件传入。

### 网络

L3 容器不发布端口，也不能访问外网。[compose.yaml](compose.yaml) 定义两个容器：

- **l3**：只接入 internal 网络 `private`。该网络上只有 L3 和代理。
- **edge**：HAProxy，发布上述两个本机端口，把请求转给 L3。它接入 `publish` 网络，因此代理本身能访问外网，但不持有任何密钥。

联动模式另加 `${L3_REGISTRY_PROJECT}_l3-link`（internal），供 L3 访问 LiteLLM 和 PostgreSQL。L3 不在这个网络上监听，其他容器不能直连 L3，只能使用宿主端口。

### 可选的 Langfuse 上报

同时设置 `L3_LF_PUBLIC_KEY` 和 `L3_LF_SECRET_KEY` 才启用。两者都不设置时关闭，也不创建代理。只设置一个、值为空或格式不对（公钥 `pk-lf-`、私钥 `sk-lf-`）时，`l3-serve` 在创建容器前报错，不回显密钥。

启用还需要 `L3_MCP_KEY`、`L3_REGISTRY_PROJECT` 和 `L3_REGISTRY_DSN`，并且 `${L3_REGISTRY_PROJECT}_l3-link` 和 `${L3_REGISTRY_PROJECT}_lf-link` 都是已存在的 internal 网络。**L3 必须使用单独的 Langfuse 项目**，因为同一对密钥也能读取数据。`l3-serve` 能读到网关公钥时会比对，相同就拒绝启动；读不到时只打印提示，需自行确认。

L3 不直接接入 Langfuse 的网络，只能经过代理 `lf-proxy`：

- 只转发 `POST /api/public/otel/v1/traces`，路径逐字比较。其他路径 404，其他方法 405。
- 请求体上限 1 MiB，必须带 `Content-Length`，不接受分块请求。
- 同时最多 16 个连接，超出返回 503。
- 只转发 `Authorization`、`Content-Type` 和 `Content-Length`。代理不持有密钥，日志只有方法、状态和耗时。

上报总时限 5 秒，响应超过 64 KiB 记为 `failed`，不重试、不排队。**Langfuse 或代理停止时，业务、撤销和停用不受影响**，只丢失这段时间的上报。Langfuse 容器更换 IP 后，代理会重新解析，不必重启 L3。

`${L3_REGISTRY_PROJECT}_lf-link` 上应只有 langfuse、litellm 和 lf-proxy。同网络的容器可以直连 Langfuse，但没有密钥就读不到数据。

`l3-langfuse-check` 是手动检查：在临时容器中直接向 Langfuse 写入并回读。它不经过代理。

### 请求限制

先校验凭据再读取请求体：未认证（缺少或无效 Bearer）请求在读取或扫描请求体前即返回 401/403，不消耗请求体处理。管理接口（`/v1/*`）请求体上限为 64 KiB，`/mcp` 为 1 MiB，超限返回 HTTP 413 且不进入下游；畸形或超深嵌套 JSON 返回 HTTP 400，且不会执行下游操作。请求体 JSON 深度扫描在独立的有界线程池中执行，`/mcp` 请求体只扫描一次。凭据校验使用独立于 MCP 调用默认线程池的有界线程池：普通凭据校验与 `/mcp` 鉴权使用 8 线程的认证池，`/v1/revoke` 与 `/v1/disable` 的凭据校验、请求体扫描和执行共用 8 线程控制池，其余请求体扫描使用 2 线程池；这些线程池随 FastAPI 生命周期关闭，不占用 `asyncio.to_thread` 的默认 MCP 执行线程（默认通常为 16 线程）。慢注册库下多个 Agent 持续调用 MCP 时，管理员停用和其他用户撤销不会被默认线程池拖慢。

同一非管理员凭据默认最多 4 个并发普通操作；可在启动 `l3-serve` 时设置正整数 `L3_AGENT_CONCURRENCY`，宿主设置的条件透传到 L3 容器并生效（未设置时默认 4；空值、0、负数或非正整数会报错并以非零退出）。`l3-serve` 在执行任何 Docker 命令之前检查它和 `L3_ADMIN`（至少 32 个可见 ASCII 字符，0x21 至 0x7E；中文、空格、制表符、CR、LF 一律拒绝，不裁剪、不改写），不合格时正在运行的实例不受影响。撤销使用独立的每凭据并发名额（默认 2），与普通操作名额互不挤占但同样有界；超限的撤销在 `/v1/revoke` 返回 HTTP 429 `busy_not_applied`，表示没有生效、请重试；其他超限请求返回 `agent_busy`（`/v1` 中为 HTTP 403 且 `detail=agent_busy`；`/mcp` 入口可能表现为 HTTP 403 `{"outcome":"denied"}`，见下文“HTTP 接口与 MCP 的拒绝表示”及 R-13）；撤销和停用不持有写锁等待注册库查询。取得写锁后以当前时间重新校验凭据与审批到期。

撤销和停用使用统一的 10 秒操作预算：从凭据读取（HTTP 路径还包括鉴权中间件的凭据校验，二者共享同一截止时间）、本地复核到写事务提交共用同一截止时间，遇到 SQLite 锁/忙时退避重试；提交等待上限取剩余预算，不再是独立的 1 秒读/5 秒提交。确定性场景下，读事务占用 1.5 秒且有并发写入、或单个读事务占用 6 秒时，撤销和停用都能在预算内成功、提交后立即生效且无部分生效。SQLite 仍使用 `journal_mode=delete`，未切换 WAL。其他非撤销/停用写操作保留原有行为。

`/v1` 的普通操作使用 16 个线程，其余请求排队。

分页与限量：`POST /v1/console` 的任务列表按最新优先限量返回，默认 200 条、最大 500 条（`limit`），并返回 `task_limit` 与 `tasks_truncated`；管理员和审批人的 `actions` 按最新优先分页，默认 200 条、最大 500 条（`action_limit`），偏移为 `action_offset`（0–1000000），返回 `actions_limit`、`actions_offset`、`actions_truncated` 与 `actions_next_offset`（无下一页为 null）。`POST /v1/queue` 在只读事务中按最新优先返回待审批记录，默认 200 条、最大 500 条（`limit`），偏移为 `offset`（0–1000000），返回 `pending`、`pending_limit`、`pending_offset`、`pending_truncated` 与 `pending_next_offset`。每个任务同时有效（`state='pending'` 且未过期）的待审批记录上限为 64 条；当前没有 `/v1/propose` HTTP 路由，因此该上限不通过 `/v1/*` HTTP 403 返回：MCP 工具调用（如 `propose_refund`）超出上限时返回 HTTP 200 的 JSON-RPC 结果，客户端需检查 `isError`、`structuredContent.outcome="denied"` 与 `structuredContent.reason="too_many_pending_actions"`；直接调用 `Store` 返回 `outcome="denied"`/`reason="too_many_pending_actions"` 的字典（不抛异常）。非法 `limit`/`offset` 参数在 HTTP 层返回 422，直接调用 `Store` 返回 `denied`/`invalid_arguments`。

审批表索引：`Store` 初始化和启动时执行幂等 schema 初始化，自动创建 `actions(task,state,expires)` 索引（`actions_task_state_expires`，`CREATE INDEX IF NOT EXISTS`）；旧数据库升级时在首次启动自动建索引（重复启动不会重建，遇到短暂数据库锁时有界重试）。提案计数、`queue` 和停用不再因其他租户的大量过期审批记录全表扫描而变慢或失败。

### 连接与资源限制

| 容器 | 内存 | CPU | 进程数 | 描述符 |
| --- | --- | --- | --- | --- |
| l3 | 512 MiB | 1 | 256 | 4096 |
| edge | 128 MiB | 0.5 | 64 | 16384 |
| lf-proxy（启用 Langfuse 时） | 128 MiB | 0.5 | 64 | 512 |

三个容器都使用只读根文件系统、非 root 用户、`cap_drop: ALL` 和 `no-new-privileges`，不挂载 Docker 套接字。

| 限制（[haproxy.cfg](haproxy.cfg)） | 主入口 | 撤销入口 |
| --- | --- | --- |
| 客户端连接数 | 4000 | 2000 |
| 收完请求头和前 8 KB 请求体的时限 | 3 秒，超时 408 | 1 秒，超时 408 |
| 同时交给 L3 的请求 | 普通请求 400，撤销和停用另有 16，管理后台静态文件另有 32 | 64 |
| 排队等待 L3 | 10 秒，超时 503 | 10 秒，超时 503 |
| 撤销和停用的请求体 | 4 KiB，超出 413 | 4 KiB，超出 413 |

超过 8 KB 的请求体由 L3 继续读取：总时限 10 秒，超时 408 `body_timeout`；同一凭据最多 16 个请求同时上传，超出 429 `too_many_uploads`。撤销和停用不受这两条限制。GET 和 HEAD 不能带请求体，否则 413。

edge 容器还限制了 TCP 缓冲大小（[compose.yaml](compose.yaml) 中的 `sysctls`），避免大量连接的缓冲耗尽它的内存。

客户端应这样处理错误：

| 状态 | 含义 | 处理 |
| --- | --- | --- |
| 408、429 | 请求没有执行 | 重试 |
| 429 `{"detail":"busy_not_applied"}` | 同一凭据的并发撤销过多，这次撤销没有生效 | 等 `Retry-After`（1 秒）后重试；主入口持续很慢时改用 8094 |
| 503 `{"detail":"busy_not_applied"}` | 数据库一直被占用，操作没有生效 | 等 `Retry-After`（1 秒）后重试 |
| 其他 503 | 代理没有空位，或 L3 不可用 | 稍后重试；撤销和停用改用 8094 |
| 502、504 或连接中断 | 结果不明 | 撤销和停用可以安全重试；其他写操作先查询结果 |

实测（Docker Desktop，arm64）：

| 场景 | 结果 |
| --- | --- |
| 3900 个连接持续发送假凭据的撤销 | 8094 停用 20/20 成功，最慢 0.07 秒 |
| 4100 个无凭据连接占用主入口 | 主入口 20/20 成功，最慢 0.29 秒 |
| 同上，断开后立即重连，4100 / 5000 / 8000 个 | 全部成功，最慢 0.50 / 1.53 / 2.01 秒（8000 个时只取样 10 次） |
| 一个有效 Agent 用 420 个连接缓慢上传，持续 40 秒 | 其他用户 95/95 成功，最慢 0.02 秒 |
| 450 个无凭据连接上传到一半停住 | 其他用户全部成功，最慢 0.02 秒 |
| 450 个连接请求管理后台文件但不读取 | 其他用户全部成功，最慢 0.03 秒 |
| 1500 个无凭据连接全速上传 | 主入口 35/35 成功，最慢 0.47 秒 |
| 4100 个无凭据连接上传到一半停住 | 主入口全部成功，最慢 7.3 秒 |
| 4100 个无凭据连接全速上传 | **主入口基本不可用**；8094 全部成功，最慢 4.7 秒；代理没有重启；攻击停止后约 10 秒恢复 |
| 两个入口同时承压 20 秒：4100 个无凭据连接全速上传到主入口，另有 1990 个连接在 8094 只发一半请求头 | **主入口不可用**；8094 停用 2/2 成功，**最慢 11.5 秒**；容器内应急停用 8/8 成功，最慢 0.16 秒；代理和 L3 没有重启 |

**剩余风险。** 更多的连接仍可能挤掉主入口上的普通用户，此时从主入口发的撤销也可能失败，请改用 8094。8094 与主入口共用一个代理进程和一个 L3：代理停止时两个端口都不可用，只剩容器内应急命令；L3 停止时应急命令也不可用。这些限制不能抵御耗尽 CPU、带宽或临时端口的洪泛。只向可信的本机进程开放端口。

单独攻击主入口时，8094 和应急命令都可用。两个入口同时承压时，8094 上的撤销可能要等 11.5 秒，请改用容器内应急命令。项目于 2026-12-29 接受此风险，仅限端口只绑定本机 127.0.0.1 的部署。开放到公司网络或公网之前，必须重新评估。

超时和连接数属于安全设置。修改这些数字或 `sysctls` 后，要重新运行 `tests/test_l3_floods.py` 和 `tests/test_l3_slow_connections.py`。

### 首周隔离自测

[`week1-isolated.sh`](../../scripts/week1/week1-isolated.sh) 调用同样的 `l3-serve`、`l3-status` 和 `l3-stop`，只操作 `WEEK1_PROJECT` 这一个项目：

```sh
export WEEK1_PROJECT="sovereignai-week1-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
export WEEK1_PORT=18093
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
./scripts/week1/week1-isolated.sh preflight
./scripts/week1/week1-isolated.sh up
./scripts/week1/week1-isolated.sh flow
./scripts/week1/week1-isolated.sh status
./scripts/week1/week1-isolated.sh down
```

- 撤销入口默认使用 `WEEK1_PORT` + 1，可用 `WEEK1_CONTROL_PORT` 修改。
- `flow` 通过真实 HTTP 和 MCP 验证委托、审批、撤销和审计，输出脱敏证据。
- `down` 保留数据卷，供复测。
- 状态目录默认在 `/tmp` 下，权限 700。脚本拒绝符号链接、他人所有或组/其他用户可写的目录。`up` 和 `down` 用锁避免同时执行。

设计变更前的记录见[首周自测报告](../../docs/week1-sovereignai-report.md)。

### HTTP 接口与 MCP 的拒绝表示

两类入口的拒绝形式不同，客户端不要只凭 HTTP 状态码判断业务结果：

- **`/v1/*` 管理 HTTP 接口**：业务拒绝使用 HTTP 状态码，原因在响应体 `detail` 中（如 `wrong_role`、`wrong_owner`、`wrong_scope`、`unknown_task`、`inactive_task`、`unauthenticated`、`agent_busy`、`invalid_arguments` 等）。缺少 Bearer 返回 401 `{"outcome":"denied"}`，无效凭据返回 403 `{"detail":"unauthenticated"}`，其他拒绝通常为 403 且 `detail` 为上述原因；`/v1/revoke` 并发超限为 429 `detail=busy_not_applied`；策略版本冲突为 409 `detail=revision_conflict`；参数校验失败为 422，请求体超限为 413，畸形/超深 JSON 为 400。客户端应检查 HTTP 状态码并读取 `detail`。
- **MCP（`/mcp`）**：`/mcp` 入口鉴权失败或入口并发超限（如 `agent_busy`）时返回 HTTP 401/403 `{"outcome":"denied"}`，响应体没有 `detail`/`reason`，其中并发繁忙在入口表现为 403 `denied`、不易与凭据错误区分（见已知问题 R-13）。通过入口鉴权后的工具调用若被业务规则拒绝，HTTP 通常仍为 200，拒绝在 JSON-RPC 的 `result` 内表达：客户端须检查 `isError`、`structuredContent.outcome` 与 `structuredContent.reason`（例如 `isError=false`、`outcome="denied"`、`reason="inactive_task"`/`"wrong_agent"`/`"amount_denied"`/`"agent_busy"` 等；只有 `outcome` 为 `allowed`、`approval_required`、`executed`、`succeeded` 等才按成功/待审批结果处理）。MCP 请求格式错误或未声明参数返回 HTTP 400，请求体超限返回 413。遇到 `/mcp` 入口 403 `denied` 或工具结果中的繁忙原因时，可做有限退避重试，并查看对应租户审计记录中的 `outcome` 与 reason。

### 最小调用顺序

所有管理端点使用 POST JSON，携带 `Authorization: Bearer <token>`。以下以租户 acme 为例。金额单位为分，时长单位为秒。ID 只使用 1 至 64 个英文字母、数字、下划线及连字符。禁止用客户原文作 ID。

| 调用者 | 路径或 MCP 工具 | 示例参数 |
|---|---|---|
| 管理员 | /v1/issue | `{"tenant":"acme","id":"alice","role":"user"}` |
| 管理员 | /v1/issue | `{"tenant":"acme","id":"support","role":"agent"}` |
| 管理员 | /v1/issue | `{"tenant":"acme","id":"manager","role":"reviewer"}` |
| 管理员 | /v1/publish | `{"tenant":"acme","enabled":true,"ceiling":500}` |
| 管理员 | /v1/ticket | `{"tenant":"acme","ticket":"case1","owner":"alice","balance":2000}` |
| alice | /v1/delegate | `{"ticket":"case1","agent":"support","ceiling":500,"ttl":600}` |
| support | read_ticket | `{"task":"<task>"}` |
| support | propose_refund | `{"task":"<task>","amount":300}` |
| manager | /v1/queue | `{}` |
| manager | /v1/review | `{"action":"<action>","approve":true}` |
| support | execute_refund | `{"action":"<action>"}` |
| alice | /v1/revoke | `{"task":"<task>"}` |
| 管理员 | /v1/audit | `{"tenant":"acme","after":0}` |

凭据仅在签发或轮换时返回，默认一小时，上限一天。ID 在本实例全局唯一。将示例 support 替换为管理员已核对的 LiteLLM 注册 ID。每个角色使用各自的 token。任务 ID 由委托接口返回，动作 ID 由提案返回。MCP 客户端须检查 `isError`、`structuredContent.outcome` 与 `structuredContent.reason`，不要只看 HTTP 状态码。只有 `executed` 表示测试账本扣减成功。可运行的客户端见 [check_tasks.py](check_tasks.py)。

- `/v1/rotate` 接受 tenant、id 和可选 ttl，立即替换旧凭据。撤销权限用 `/v1/disable`，接受 tenant 和 id，停用后不可轮换。
- `/v1/policies` 接受 tenant，列出策略版本。重新发布历史配置实现回滚，每次发布都生成新版本，旧任务不会复活。
- 委托默认为只读，最长一小时，到期时间不超过委托人和 Agent 的凭据期限。上限按单个任务累计。审批最多有效五分钟；每个任务同时有效（`state='pending'` 且未过期）的待审批记录最多 64 条；该上限不在 `/v1/*` HTTP 路由上（没有 `/v1/propose` 路由），MCP 工具调用（如 `propose_refund`）超出时返回 HTTP 200 的 JSON-RPC 结果，客户端需检查 `isError`、`structuredContent.outcome="denied"` 与 `structuredContent.reason="too_many_pending_actions"`；直接调用 `Store` 返回 `outcome="denied"`/`reason="too_many_pending_actions"` 的字典。只有所属租户的 reviewer 可审批，拒绝后需重新提案。审批人队列 `/v1/queue` 使用只读事务并分页限量；管理员和审批人 console 的 `actions` 同样分页限量，详见上文。
- 审计按 seq 升序每次最多返回 500 条，下一页传最后一条的 seq。记录已认证业务决策，可按任务和动作关联委托人、Agent、工单、策略、审批人和执行结果。未认证请求和格式错误不属于决策记录，但有一个例外：已停用身份使用停用时的凭据被拒绝时，记录 `op=authenticate`、`outcome=disabled_credential`。因并发超限被拒的撤销记录 `op=revoke`、`outcome=agent_busy` 和任务 ID。这两类记录按身份限频，每分钟最多各一条；数据库繁忙时可能漏记，不影响拒绝结果。未知凭据、已过期凭据和轮换前的旧凭据不记录。管理员的被拒操作按目标任务归属租户记录，`unknown_task` 等拒绝事件保留被请求的任务 ID；`/v1/timeline` 与 `/v1/console` 的非管理员越权拒绝写入认证凭据所属租户（不向请求指定的其他租户写审计），管理员按目标/请求租户记录，停用或改绑导致任务失效会在对应任务时间线留下 `disable`/`rebind` 事件。

## 发布前的策略模拟

管理员可向 `POST /v1/preview` 提交完整候选策略和最多 32 条用户委托样本。预览只读本地数据，不写策略、任务、审批或审计事件，不访问注册库、模型或工具。下例将单任务上限调至 200 分，保留一个时钟资源并允许 worker 接手任务。请替换为实际注册的 ID。省略 resources 或 delegates 等价于清空对应列表。

```json
{
  "tenant": "acme",
  "expected_revision": 1,
  "enabled": true,
  "ceiling": 200,
  "delegates": ["worker"],
  "resources": [
    {"name":"clock","agent":"support","owner":"alice","server_id":"clock-id","tool":"utc_time","arguments":{}}
  ],
  "samples": [
    {"owner":"alice","agent":"support","ceiling":300},
    {"owner":"alice","agent":"support","delegates":["worker"]},
    {"owner":"alice","agent":"support","resources":["clock"]}
  ]
}
```

- **旧任务**。每次发布都产生新版本，包括配置未变的情况。invalidated 统计当前版本未撤销、未过期的任务和授权，以及这些任务中未过期且待审或已批准的动作。subtasks 已计入 tasks。统计不排除因外部身份或余额问题暂时无法执行的记录。
- **新申请**。simulations 按样本顺序比较启用状态、额度、可转委托名单及资源归属。policy_allows 只表示通过这些静态条件。真实申请仍需检查工单归属、凭据、委托链和有效期。资源参数变化列在 resources.changed，申请同名资源通过不代表旧参数仍可使用。
- **正式发布**。确认影响后，移除 samples，将 expected_revision 设为预览返回的 base_revision，向 `POST /v1/publish` 提交相同配置。新租户从 0 开始。若有人已发布更新，服务返回 HTTP 409 和 revision_conflict，请重新预览。版本检查只保护策略版本，不冻结任务状态，也不要求提交内容与预览逐字相同。为兼容旧调用方，省略 expected_revision 时仍可直接发布。

[查看策略预览实测截图与输出](../../docs/evidence/l3/README.md#policy-preview)

## 多级 Agent 委托

默认禁止转委托，旧任务不会自动获得权限。管理员在租户策略中列出可接手任务的 Agent ID，用户从中选取本次任务允许的下级。每一级只能继续缩小名单。当前最多四个 Agent，用户不计入层数。所有身份必须在同一租户，禁止回到祖先 Agent。示例假设管理员已为 support、specialist 和 assistant 分别签发独立 agent 凭据。

| 调用者 | 接口 | 请求体 |
|---|---|---|
| 管理员 | /v1/publish | `{"tenant":"acme","enabled":true,"ceiling":500,"delegates":["specialist","assistant"]}` |
| alice | /v1/delegate | `{"ticket":"case1","agent":"support","ceiling":500,"ttl":600,"delegates":["specialist","assistant"]}` |
| support | /v1/subdelegate | `{"task":"<根任务ID>","agent":"specialist","ceiling":300,"ttl":300,"delegates":["assistant"]}` |
| specialist | /v1/subdelegate | `{"task":"<子任务ID>","agent":"assistant","ceiling":0,"ttl":120}` |

每次返回新的 task。编排端只需把任务 ID 传给接手方，接手方使用自己的凭据。此接口只签发授权，不启动 Agent 或转发任何人的密钥。示例中 assistant 只可读工单。specialist 若需退款仍要独立提案并由 reviewer 审批。

- **额度和时效**。子任务绑定原委托人、工单和策略版本。到期时间取申请期限、上级任务和双方凭据有效期的最早值。下发额度不预留资金，实际执行时检查并在同一事务中扣减每一级剩余额度。兄弟任务共享上级上限。不同根任务各自计额，仍受工单余额限制。
- **资源**。子任务默认不继承 MCP 资源。接手方必须有自己的策略规则，且对应的服务器 ID、工具和参数与上级已经获准使用的一条资源完全相同。每次转委托都显式传入接手方的 resources 名称。发布策略时须一次提交 delegates 和 resources，省略某项会清空该项。
- **撤销**。用户可以撤销自己的任意任务，Agent 可以撤销自己直接签发的子任务。调用 `/v1/revoke` 传入目标 task 即撤销该分支及全部后代，其他分支仍有效。停用或重新绑定中间 Agent 也会撤销其任务分支，并在受影响任务的时间线中记录对应 `disable`/`rebind` 事件。联动模式下执行前逐级核对上游密钥状态，注册库查询在本地写事务之外执行，取得写锁后会复核本地任务状态、凭据有效性和绑定指纹，注册库不可用时拒绝执行；撤销/停用从凭据读取到提交使用统一 10 秒预算并在遇到 SQLite 锁/忙时退避重试（见上文）。撤销、停用或改绑在本地事务提交后立即生效，之后的新调用都会被拒绝；已经授权并已发出的下游 MCP 请求不会被中止或回滚，详见下文资源授权说明。
- **追溯**。审批队列与审计结果提供 parent_task 和 root_task。根任务的 parent_task 为空。通过 subdelegate 事件中的 actor 和 agent 可以还原直接委托关系。不可用的上游密钥可能仍有待审条目，审批和执行时会重新校验。

## 可选的 LiteLLM 撤销联动

默认新卷继续使用独立模式。联动模式在签发、轮换、委托、审批、读取、提案和执行前检查当前绑定。LiteLLM 密钥删除、封禁、过期，Agent 停用，或注册库不可用时拒绝相关操作。工单服务只接收专用只读连接，禁止传入网关主密钥、聊天密钥或数据库管理员凭据。

### 部署

适用于仓库的 LiteLLM 1.110.0 和 PostgreSQL 19。先完成数据库迁移。下面以默认 OPC 项目为例，在仓库根目录执行。先用单独的测试卷。启用联动后卷会持久记录该要求，移除连接配置不会恢复独立访问。

1. 在 litellm 数据库中由管理员创建专用 `l3_reader` 登录角色，使用 `CREATE ROLE l3_reader LOGIN;` 和 psql 的 `\password l3_reader` 设置独立随机密码。该角色无需业务表权限。以下命令可进入本地 psql。

```sh
docker exec -it "$(docker ps -q --filter label=com.docker.compose.project=sovereignai-opc --filter label=com.docker.compose.service=postgres)" psql -U postgres -d litellm
```

2. 退出 psql 后，在本地容器中以表所有者安装[只读视图](active_keys.sql)。视图仅返回启用的 Agent ID、有效且有到期时间的密钥别名和二次摘要。读者能看到该库所有租户的这些标识，应限定为受信任的服务账号。

```sh
docker exec -i "$(docker ps -q --filter label=com.docker.compose.project=sovereignai-opc --filter label=com.docker.compose.service=postgres)" \
  psql -X -v ON_ERROR_STOP=1 -U litellm -d litellm < control-plane/tasks/active_keys.sql
```

3. 配置前文的 L3_ADMIN，另通过秘密管理工具注入 `L3_REGISTRY_DSN`，格式为 `postgresql://l3_reader:<URL编码后的密码>@postgres:5432/litellm`。两个配置项必须同时提供。容器只加入所选项目的 `l3-link` internal 网络（由 Compose 创建，仅含 LiteLLM、PostgreSQL 和 L3），不再加入 gateway、database 或 lf-link 网络；启用 Langfuse 上报时另加一个仅含 L3 与 lf-proxy 的 internal 网络。必须显式设置 `L3_VOLUME`，未设置会报错退出。

```sh
export L3_REGISTRY_PROJECT=sovereignai-opc
export L3_VOLUME=sovereignai-l3-linked
./llmops/stack.sh l3-serve
```

4. 管理员调用 `/v1/issue` 时，为 agent 传入真实注册 ID 和 `key_alias`。别名仅支持 1 到 128 个英文字母、数字、点、下划线或连字符。匹配结果必须唯一。其他角色仍沿用本地凭据。

```json
{"tenant":"acme","id":"<LiteLLM Agent ID>","role":"agent","key_alias":"support-chat","ttl":600}
```

### 更换绑定与故障处理

- `/v1/rotate` 只替换工单凭据。更换上游密钥或迁移旧卷中的 Agent 时，由管理员调用 `/v1/rebind`，传入 tenant、id、key_alias 和可选 ttl。它在一次本地事务中更换绑定、轮换凭据并撤销该 Agent 的全部旧任务，必须重新委托和审批。复用同一个别名也不继承旧审批。
- 审计中的 `missing_binding` 表示尚未绑定，`inactive_binding` 表示没有唯一有效记录，`binding_changed` 表示原别名已指向其他密钥，`registry_unavailable` 表示连接或查询失败。拒绝期间仍允许本地撤销。数据库短暂不可用或临时封禁解除后，原绑定、任务和审批仍有效时可再次请求。
- 每次检查都会查询 PostgreSQL，不缓存允许结果。该检查只覆盖密钥与 Agent 状态，不复刻 LiteLLM 预算、团队或路由策略。查询和本地提交分属两个数据库，已通过检查的在途操作可能完成。联动不反向删除 LiteLLM 密钥，也不会中止已完成的操作；撤销后的任何新调用会被拒绝，但已发出的下游请求不会因撤销而中止。

## 可选的只读 MCP 资源授权

`invoke_resource` 让 Agent 在工单任务范围内调用已注册的 LiteLLM MCP 服务。默认关闭转发。只适用于管理员已核实为只读、允许多次调用且返回内容可以交给该 Agent 的工具。服务不能从工具名推断是否有副作用。

1. 先启用上文的注册库联动。为工单服务单独签发短期 LiteLLM 虚拟密钥，通过秘密管理工具注入 `L3_MCP_KEY`，重新执行 `l3-serve`。限定 allowed_routes 为 `["/mcp-rest/tools/call"]`，object_permission 中同时配置 mcp_servers 和按服务器 ID 限制的 mcp_tool_permissions。禁止使用主管理密钥或将此密钥发给 Agent。
2. 管理员向 `/v1/publish` 发布完整策略。示例中的 support 和 weather-id 要替换为已绑定的 Agent ID 及实际注册的服务器 ID。参数以原文保存在策略版本中，限用无敏感信息的常量。管理员可通过 `/v1/policies` 查看历史资源规则。每次发布最多 64 条，省略 resources 将清空新版本的资源权限。

```json
{
  "tenant": "acme",
  "ceiling": 500,
  "enabled": true,
  "resources": [{
    "name": "sg-weather",
    "owner": "alice",
    "agent": "support",
    "server_id": "weather-id",
    "tool": "current_weather",
    "arguments": {"latitude": 1.35, "longitude": 103.82}
  }]
}
```

3. alice 向 `/v1/delegate` 提交 `{"ticket":"case1","agent":"support","resources":["sg-weather"]}`。已有任务和未列出资源的任务均不能使用新增权限。
4. Agent 调用 MCP 工具 `invoke_resource`，参数为 `{"task":"<task>","resource":"sg-weather","arguments":{"latitude":1.35,"longitude":103.82}}`。必须匹配全部字段和 JSON 类型。对象键顺序不影响匹配，数组顺序有意义，布尔值、整数和小数分别比较。网关收到的是策略保存的服务器 ID、工具和参数。客户端无法指定转发地址、密钥或请求头。

成功时 `outcome=succeeded`，返回下游 content 和 call_id。将内容视为不可信数据，当前未对成功响应另做脱敏。失败时检查 outcome 和 reason。工单审计的 action 对应 call_id 和发给 LiteLLM 的追踪头，tool_status 标明 authorized、succeeded 或 failed。仅有 authorized 表示结果尚未确认。工具调用在本地授权事务提交后进行，不自动重试，不保证与下游原子提交。撤销不会中止已发出的下游请求，已返回的结果也不会回滚；撤销后的任何新调用都会在本地校验阶段被拒绝。审计不保存请求参数与返回正文。

`l3-check` 使用模拟网关，`kya-check` 使用真实 LiteLLM、受限转发密钥与一个回环 MCP 服务器。三个离线工具模拟 UTC 时间、天气和文档查询。验收检查参数改写、越权、撤销和策略换版均不会增加下游调用，错误响应正文也不会返回给 Agent。测试未联系外部天气服务或 Context7。

## 按任务追溯

管理员调用 `POST /v1/timeline`，使用任一子任务或根任务的 ID 查询整棵委托树。请求示例为 `{"tenant":"acme","task":"<任务ID>","after":0}`。按本地事件 seq 升序，每页最多 100 条。将 next_after 传入下一页的 after，直到 next_after 为空。普通用户和 Agent 无权查询。传错租户不会返回其他租户的数据。

- **谁委托、谁审批**。root_task、parent_task、task、actor、agent 和 action 关联同一个任务树中的申请、审批、执行与撤销。只返回本地身份标识，请使用不含个人信息的 ID。时间线不含工单号、金额、参数、响应正文和凭据摘要。独立的 /v1/audit 保留管理所需的工单和金额字段。
- **调用是否成功**。tool_status 是本地转发结果，elapsed_ms 是网关请求耗时。trace_id 与 MCP 转发的追踪头一致。联动模式按该 ID 和转发密钥的二次摘要共同查询 LiteLLM。gateway_status 为 success 或 failure。not_found 可能是用量记录异步写入尚未完成，稍后重查同一页。ambiguous 表示匹配多条，unavailable 表示注册库查询失败，not_configured 表示未连接，unverified 表示缺少历史证据。以上情况均不推断调用成功。升级旧安装时须由数据库所有者重新应用 [active_keys.sql](active_keys.sql)，增加仅含 MCP 追踪 ID、二次摘要和状态的只读视图。
- **追踪是否已接收**。默认关闭，导出内容限于随机调用 ID、随机 span ID、时间、状态和固定类型字段。export_status 的 accepted 仅代表 OTLP 接口已接收，需在 Langfuse 用 trace_id 回查确认。disabled、pending、rejected、failed 分别表示未启用、尚无结果、接收端拒绝、导出失败。观测失败不会重试业务操作。独立模型聊天与任务没有可靠关联时不拼接到时间线。启用后 L3 只能经代理写入 Langfuse，不能读取，见上文“可选的 Langfuse 上报”。

[查看实测报告及截图](../../docs/evidence/l3/README.md)

## 已知问题（未修复）

以下问题不在本次上线前修复范围，记录问题、影响与规避方式：

| 编号 | 问题与影响 | 规避 |
| --- | --- | --- |
| R-7（其余部分） | Docker Desktop 的宿主端口代理可能短暂异常，宿主到 L3 的两个端口都连不上，容器内仍正常。Linux arm64 的 Docker 引擎上没有出现，Linux amd64 未验证。 | 用上文容器内的应急命令撤销或停用。等待恢复，或执行 `docker restart` 重启 edge 容器。 |
| R-8 | 启动过程被强制中断时，可能留下本项目的容器或空网络。 | 用同一个 `L3_VOLUME` 执行 `l3-stop`。 |
| R-9 | Langfuse 变慢时，`invoke_resource` 的业务请求可能额外等待上报完成；上报仍不重试、不排队。 | 保持 Langfuse 可用，或关闭上报（不设置 `L3_LF_PUBLIC_KEY`/`L3_LF_SECRET_KEY`）；对时延敏感场景避免在上游故障时依赖同步上报。 |
| R-10 | 单个 Agent 的高并发/较大请求负载可能增加停用等管理操作的延迟（仍在统一预算内）。 | 控制 Agent 并发与入口带宽；后续可评估在凭据校验阶段计入并发名额。 |
| R-11 | 网关公钥比对可能漏检部分环境变量写法或同一项目的另一对密钥；存在误用同项目密钥的风险。 | 启动前由操作者手动确认 L3 与网关使用不同 Langfuse 项目；后续统一环境变量解析规则。 |
| R-12 | 部分畸形 JSON 或输入校验错误可能返回 500（不执行操作）；部分错误状态码与文档描述不完全一致。 | 客户端保证使用合法 JSON/UTF-8；服务端记录并排查异常请求，后续统一输入错误映射。 |
| R-13 | 并发超限在 `/mcp` 入口可能表现为不易与凭据错误或繁忙区分的 HTTP 403 `{"outcome":"denied"}`；通过入口鉴权后的工具调用拒绝为 HTTP 200 的 `structuredContent.outcome=denied` 与 `reason`，`/v1` 拒绝为 HTTP 403 且 `detail=agent_busy` 等原因，撤销为 429 `busy_not_applied`（见“HTTP 接口与 MCP 的拒绝表示”）。 | 客户端降低并发或对 403/繁忙进行有限退避重试；同时检查 MCP 的 `isError`/`outcome`/`reason` 并查看审计记录中的 reason。 |
| N-7 | 单个 Agent 的在途下游 MCP 调用仍无独立上限（除任务/凭据并发、代理并发和容器资源限制外）。 | 在网关侧限流并只向受信 Agent 签发凭据；后续增加在途下游调用上限。 |
| P-6（后续） | 应急命令的总超时（15 秒）可能先于服务端操作结束，此时结果不明。 | 再次执行同一命令；重复撤销或停用是安全的。 |
| P-4（后续） | 部分防护没有防回退测试。端口绑定、容器加固、撤销通道、Langfuse 路径和洪泛场景已由 CI 中的容器测试覆盖。 | 发布前复跑全部测试。 |
| 数据库占用 | SQLite 同时只允许一个写操作。数据库被长时间占用时，请求返回 503 `busy_not_applied`，操作没有生效。实测 150 个用户同时冷启动访问，连跑 10 次共 6000 个请求：正常磁盘全部成功；磁盘持续高负载时有 3 到 9 个返回 503，重试一次后全部成功。没有再出现 500。 | 按 `Retry-After` 重试。 |

## 边界

LiteLLM 聊天密钥与工单凭据分别签发。独立模式由管理员核对注册 ID，联动模式在工单入口单向核对上游状态。聊天白名单不授予工单权限，工单委托也不会自动约束独立的聊天入口。既有 Clock、Weather、Context7 测试路径保持原有权限。资源规则仅覆盖经过 invoke_resource 的调用。独立的 LiteLLM 工具密钥及直连 MCP 路径不会自动受它约束。部署时要收回受管 Agent 的旁路凭据并隔离其网络。

初版未接企业 IdP、跨服务委托、真实支付、分布式撤销或防篡改审计。真实外部写操作还需下游幂等键、失败恢复与对账。管理员与审批人由本地运营者分配，演示脚本自动模拟审批人。见 [2027 规划](../../docs/kya-2027.zh-CN.md)。
