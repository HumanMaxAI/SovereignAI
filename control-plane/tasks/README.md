# L3 初版 · 客服工单委托与 MCP 审批

本地单机参考实现。管理 API、[L5 校验](../../trust-engine/task_policy.py)和工单 MCP 共用一个容器。SQLite 事务内重新校验身份、任务、策略与审批，同时更新余额、消费审批并写入审计。工单仅含不透明编号、归属和测试余额，不接支付系统。

## 验收

在仓库根目录运行。默认使用官方公开镜像，免登录即可运行；如需改用强烈建议的 Docker Hardened Images（DHI），先执行 `docker login dhi.io`，再设置 `SOVEREIGNAI_IMAGES=dhi`。未登录时会提示先执行 `docker login dhi.io`。

```sh
./llmops/stack.sh l3-check
./llmops/stack.sh kya-check
```

第一条在无外网容器内启动 HTTP 服务，用四类凭据调用管理接口与三个 MCP 工具。覆盖跨租户、工单归属、只读任务、轮换、审批拒绝、改参、重复并发执行、累计限额、撤销、过期、策略换版、停用和审计。第二条另启动 PostgreSQL 与真实 LiteLLM，把注册返回的 Agent ID 用于同一套工单验收，并验证[聊天护栏](../guardrails/README.md)。测试结束清理临时数据。

## 本地运行

```sh
export L3_ADMIN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
./llmops/stack.sh l3-serve
```

前台运行，Ctrl+C 停止。管理地址默认 `http://127.0.0.1:8093/v1/`，MCP 地址为 `http://127.0.0.1:8093/mcp`。可设 `L3_PORT` 和独立的 Docker 卷名 `L3_VOLUME`，默认卷为 `sovereignai-l3`。重启保留数据。每次重新生成 L3_ADMIN 都会替换管理员凭据。不要把该凭据交给 Agent。仅在可信的本地 Docker 环境运行。

在共享开发机上请先确认端口、卷和容器名未被占用，并使用独立网络与命名：`L3_PORT`、`L3_VOLUME`、`L3_NAME`（可选容器名）以及 `L3_NETWORK`（可选，需先创建或由脚本创建）。默认的 `8093` 端口与 `sovereignai-l3` 卷是共享名称，不用于隔离验收。首周隔离自测脚本位于 [`scripts/week1/`](../../scripts/week1/)：`week1-isolated.sh preflight|up|flow|status|down` 只操作以 `WEEK1_PROJECT` 开头的独立资源，卷默认保留供复测；`l3_flow_check.py` 通过真实 HTTP/MCP 路径验证工单委托、模拟退款审批与审计并输出脱敏证据。详见[首周自测报告](../../docs/week1-sovereignai-report.md)。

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

凭据仅在签发或轮换时返回，默认一小时，上限一天。ID 在本实例全局唯一。将示例 support 替换为管理员已核对的 LiteLLM 注册 ID。每个角色使用各自的 token。任务 ID 由委托接口返回，动作 ID 由提案返回。MCP 客户端须检查 `isError` 和 `structuredContent.outcome`。只有 `executed` 表示测试账本扣减成功。可运行的客户端见 [check_tasks.py](check_tasks.py)。

- `/v1/rotate` 接受 tenant、id 和可选 ttl，立即替换旧凭据。撤销权限用 `/v1/disable`，接受 tenant 和 id，停用后不可轮换。
- `/v1/policies` 接受 tenant，列出策略版本。重新发布历史配置实现回滚，每次发布都生成新版本，旧任务不会复活。
- 委托默认为只读，最长一小时，到期时间不超过委托人和 Agent 的凭据期限。上限按单个任务累计。审批最多有效五分钟。只有所属租户的 reviewer 可审批，拒绝后需重新提案。
- 审计按 seq 升序每次最多返回 500 条，下一页传最后一条的 seq。记录已认证业务决策，可按任务和动作关联委托人、Agent、工单、策略、审批人和执行结果。未认证请求和格式错误不属于决策记录。

## 边界

LiteLLM 聊天密钥与工单凭据分别签发。当前由受信任管理员绑定相同 Agent ID，两个注册表没有自动同步停用或撤销。聊天白名单不授予工单权限，工单委托也不会自动约束独立的聊天入口。既有 Clock、Weather、Context7 测试路径保持原有权限。当前仅验收本工单 MCP 的操作和参数，禁止将其当成任意 MCP 的统一拦截器。

初版未接企业 IdP、跨服务委托、真实支付、分布式撤销或防篡改审计。真实外部写操作还需下游幂等键、失败恢复与对账。管理员与审批人由本地运营者分配，演示脚本自动模拟审批人。见 [2027 规划](../../docs/kya-2027.zh-CN.md)。
