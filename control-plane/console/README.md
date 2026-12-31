# L3 管理后台

React + TypeScript + Ant Design，图标使用 Lucide。Vite 构建静态文件，现有 FastAPI 进程提供页面和管理 API。复用 SQLite 账本、策略引擎和 MCP 工具，不需要附加数据库或 Node.js 常驻服务。

## 启动

从仓库根目录执行，已验证 Node.js 26 和 npm 12。先按[本地服务说明](../tasks/README.md)配置随机的 `L3_ADMIN`（至少 32 个可见 ASCII 字符，0x21 至 0x7E，不裁剪、不改写；不可含空格、制表符、CR、LF 或中文），不要将凭据写入仓库或任何前端环境变量。

```sh
(cd control-plane/console && npm ci && npm run build)
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export L3_VOLUME="l3-console-local-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
./llmops/stack.sh l3-serve
```

`l3-serve` 必须显式设置 `L3_VOLUME`（独立卷名），未设置或为空时会报错并以非零退出码退出，不再默认使用共享卷 `sovereignai-l3`。

L3 在后台运行，`l3-status` 查看状态，`l3-stop` 停止。

`L3_ADMIN` 必须是至少 32 个可见 ASCII 字符（0x21 至 0x7E，不可含空格、制表符、CR、LF 或中文），不裁剪、不改写；`l3-serve` 在任何 Docker 命令之前检查，`server.py` 启动时用同一规则再检查。

### 升级与恢复

先在旧版本用合规的新密钥执行 `l3-serve`，再更新代码。已经起不来时：生成新的合规密钥，用原来的 `L3_VOLUME`、端口和 `L3_PROJECT` 再次执行 `l3-serve`；已有租户、用户凭据和任务不受影响，不要删除数据卷。`server.py` 的拒绝原因放在日志最后一行（l3-status 只显示末 3 行）。

访问 [本地管理后台](http://127.0.0.1:8093/console/)。重新构建后再次执行 `l3-serve` 才会使用新的 dist 目录。未构建时保留纯 API 模式。登录输入租户 ID 和凭据本身，省略 Bearer 前缀。

| 登录身份 | 页面与权限 |
| --- | --- |
| 管理员 | 运行总览、身份签发与轮换、停用、注册库重绑、创建工单、策略预览与发布、任务时间线、只读审批、审计 |
| 委托人 | 查看自己的工单与任务，选择 Agent、资源和转委托名单，创建或级联撤销委托 |
| 审批人 | 查看本租户待审申请，确认批准或拒绝 |
| Agent | 仅供程序调用，禁止登录管理后台 |

首次使用时，管理员选择租户 ID，签发委托人、Agent 和审批人凭据，启用并发布首版策略，再为委托人创建工单。各角色分别登录。退款申请由 Agent 经 MCP 提出。金额单位为分，仅操作本地测试账本。资源规则使用 JSON 数组，字段说明见[管理接口](../tasks/README.md)。

## 数据与安全边界

- 管理接口请求体上限为 64 KiB（`/mcp` 为 1 MiB），先校验 Bearer 凭据再读取请求体。
- 只在可信本机使用。管理员凭据是跨租户的服务级密钥，租户 ID 用于选择管理范围。不要分发给普通用户。当前没有企业 SSO、个人管理员归因或公网入口防护。
- 静态页面允许匿名读取。业务请求使用同源 Bearer，服务端检查角色、租户和归属。页面不写入浏览器存储，刷新、退出或闲置 15 分钟后清除会话。退出不会吊销已签发的凭据。使用可信浏览器，避免保存密码或安装不可信扩展。
- `POST /v1/console` 接受 tenant 和可选 `limit`、`action_limit`、`action_offset`。成功读取不追加审计记录。任务列表按最新优先最多返回 `limit` 条（默认 200，最大 500），并用 `task_limit`、`tasks_truncated` 标明截断情况；更早的任务需直接查库或按需调整 `limit`。管理员和审批人的 `actions` 列表按最新优先分页，`action_limit` 默认 200、最大 500，`action_offset` 为 0–1000000，返回 `actions_limit`、`actions_offset`、`actions_truncated`、`actions_next_offset`；界面当前展示第一页。`POST /v1/queue` 在只读事务中按最新优先分页（默认 200、最大 500，偏移 `offset` 0–1000000，返回 `pending_limit`、`pending_offset`、`pending_truncated`、`pending_next_offset`），每个任务同时有效的待审批记录最多 64 条。列表按快照时间显示，使用右上角刷新。有效委托统计按撤销、期限和版本判断，实际执行还需通过身份及注册库校验。日志显示最近 500 条，较早记录可通过 `/v1/audit` 分页获取。其余列表保持原有行为，适用于小规模本地验证。
- 宿主机端口不可达时可在 L3 容器内用 `docker exec` 执行用户撤销和管理员停用，命令与凭据传参方式见[本地服务说明](../tasks/README.md#应急撤销和停用)。管理员停用与用户撤销使用独立线程池和统一 10 秒时限，不受慢注册库和 MCP 负载影响。
- 预览和发布使用同一份策略参数并携带版本号。策略发布会使旧任务失效。预览后新产生的任务也可能受影响。服务端继续校验版本冲突，直接 API 调用仍遵循原接口约定。
- 后台不接收 LiteLLM 主密钥。重绑填写 Key Alias。禁止在资源参数中保存凭据或客户原文。策略历史对管理员可见。

## 验证

```sh
cd control-plane/console
npm ci
npm audit
npm test
```

需要 Docker、可用的 L3 镜像和 Chrome。默认识别 macOS 的 Chrome，可用 CHROME_PATH 指定可执行文件。测试占用本机 18093 端口，创建独立临时卷、合成身份和工单，结束后删除测试卷。用 `SCREENSHOTS=1 npm test` 更新[浏览器截图](../../docs/evidence/l3/README.md)。依赖扫描和回归测试只覆盖已检查的行为，不能证明不存在漏洞。
