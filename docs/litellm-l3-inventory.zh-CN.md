# LiteLLM 1.110.0 与 L3 能力盘点

**建议先复用 LiteLLM 做网关管理，暂缓建设统一后台。** 首先验证工具授权能否覆盖每条执行路径。即使购买 Enterprise，也要单独验证动作审批和执行证据。

## 核对范围

- [锁定镜像](../deploy/compose/images.lock.env)默认使用官方 `docker.io/litellm/litellm:v1.115.1`（免登录），设置 `SOVEREIGNAI_IMAGES=dhi` 时使用强烈建议的 `dhi.io/litellm:1.115.1-debian13`（需 `docker login dhi.io`）。以下源码复盘、行号与 MCP 实测基于 1.110.0，尚未在 1.115.1 上逐行复核或重跑 MCP 实测。SovereignAI 的 enterprise 部署配置选择 vLLM，不代表获得 LiteLLM Enterprise 授权。
- 核对了 [PyPI 1.110.0 源码包](https://pypi.org/project/litellm/1.110.0/#files)及官方功能表。包内 LICENSE 将 enterprise/ 单独授权，其余内容按 MIT 许可。以下免费指无需购买 LiteLLM Enterprise，不包括外部服务、镜像供应或运维成本。限额免费不等于 MIT 授权。
- [Compose](../deploy/compose/compose.yaml) 未显式传入企业许可。[网关配置](../llmops/routing/litellm/config.yaml)使用 YAML 路由、PostgreSQL、Redis 和缓存回调，关闭消息日志和提示词入库。仓库[已有验证记录](../deploy/compose/IMAGES.md)包含虚拟密钥。初次静态盘点后已在锁定镜像实测 MCP，详见文末。在线文档会更新，源码检查不能替代镜像验收。

## 授权对照

依据[官方价格表](https://www.litellm.ai/pricing)、[企业版明细](https://docs.litellm.ai/docs/enterprise)、[SSO 说明](https://docs.litellm.ai/docs/proxy/admin_ui_sso)、[MCP 权限](https://docs.litellm.ai/docs/proxy/access_management/mcp)和[护栏说明](https://docs.litellm.ai/docs/proxy/guardrails/quick_start)。表中右侧仅指 LiteLLM 自带的对应实现。

| 功能 | 开源免费或限额免费 | 企业授权 | 当前仓库 |
|---|---|---|---|
| 模型网关 | 多模型路由、重试、回退、缓存、模型白名单 | 团队自管模型、项目级治理 | YAML 路由、Redis 缓存，无外部回退 |
| 管理与身份 | 基础 Admin UI、本地管理员、用户与团队 | 组织、团队管理员委派、SCIM、网关原生 JWT 认证 | 本地端口与主密钥，未验证 UI |
| 管理后台 SSO | 官方给出最多 5 用户免费额度 | 超过 5 用户，自定义 SSO 登录 | 未配置，不能将额度推及 API JWT |
| 虚拟密钥 | 创建、限制模型、到期、撤销 | 虚拟密钥原位重新生成、自动轮换 | 已有生成与调用测试 |
| 配额 | 基础预算、请求与 Token 速率限制、用量统计 | 按标签预算、单 Key 分模型预算、临时提额、软预算邮件 | 已有用量存储，未验证业务配额 |
| MCP | 基础网关、注册、列举和调用，源码含团队与 Key 的工具过滤 | 依赖企业 JWT 的身份桥接 | 默认未配置，独立测试栈已验证逐工具权限 |
| 护栏 | 自定义护栏、全局 Presidio 脱敏接入 | 按 Key 或团队分配护栏、动态传参、部分内置回调 | [L3.2 内置过滤器与自定义回调](../control-plane/guardrails/README.md)，默认关闭 |
| 可观测性 | 请求日志、消费记录、Prometheus 指标 | 管理操作审计与保留策略、分团队日志、GCS/Azure Blob 导出 | 有用量记录，未建立管理审计 |
| 凭据管理 | 环境变量引用 | 官方企业密钥管理器集成 | 使用部署环境变量 |

企业版内置回调包括 `llmguard_moderations`、`llamaguard_moderations`、`hide_secrets`、`openai_moderations`、`google_text_moderation`、`lakera_prompt_injection`、`aporia_prompt_injection`。该限制针对 LiteLLM 集成，第三方项目各有自己的许可。

### 1.110.0 源码复核位置

以下路径相对源码包的 `litellm/proxy/`。行号仅适用于该版本。

| 检查项 | 文件与行号 |
|---|---|
| 组织接口、委派团队管理员 | management_endpoints/organization_endpoints.py 100–115，team_endpoints.py 3092–3099 |
| 虚拟密钥再生成、分模型预算 | management_endpoints/key_management_endpoints.py 6587–6599、8555–8570 |
| 管理审计 | management_helpers/audit_logs.py 39–41、284–317 |
| SSO 用户创建 | management_endpoints/ui_sso.py 2932，../repositories/user_repository.py 160–180 |
| MCP 工具权限与身份桥接 | mcp_server/mcp_server_manager.py 6006，mcp_server/bridge_token_flow.py 520 |
| Presidio 与收费回调 | common_utils/callback_utils.py 185–324 |

## 按项目架构判断缺口

本地[工单 MCP 初版](../control-plane/tasks/README.md)已单独实现任务委托、金额限制、审批、策略版本、撤销与决策查询。下表的缺口针对全平台覆盖范围。

依据[职责边界](architecture.md)与[接口约定](../contracts/README.md)，下列是项目尚未闭环的能力。现有配置未启用某项功能，不代表必须开发它。

| 优先级 | L3 管理职责 | 复用方案与验收条件 |
|---|---|---|
| P0 | 人、Agent、任务与凭据的关联 | [KYA 评估](kya-2027.zh-CN.md)已验证 Agent 密钥绑定与单实例撤销。仍需绑定委托人、资源与任务，验证级联撤销 |
| P0 | 工具注册与授权 | 先验证内置 MCP。分别测试团队继承、显式空列表、访问组和直接调用。禁止的工具即使知道名称也无法执行 |
| P0 | 审批管理 | 复用编排框架的暂停与恢复。审批绑定动作 ID、参数摘要、策略版本、审批人和有效期。L5 验证，工具入口执行，参数变化、过期或重放必须拒绝 |
| P0 | 策略生命周期 | Git 评审、测试、发布、回滚，L5 可评估 OPA。每次决策记录实际生效版本。只把策略放进 Git 无法证明已生效 |
| P1 | 护栏管理 | L3.2 已用真实注册与模拟模型验证全局凭据拦截及按 Agent ID、推理地址动态脱敏，覆盖普通、流式输出和故障切换。工具参数与日志出口待验证 |
| P1 | 证据与查询 | 关联策略变更、审批、L5 决策和执行结果。区分用量统计、管理审计和动作证据，避免保存原始敏感载荷 |
| 多人部署前 | 统一身份与管理权限 | 可复用现有 IdP 或 Keycloak。单独评估 LiteLLM 的 SSO、SCIM、委派权限和审计授权，外接 IdP 不改变许可 |

## 首轮验收

在无企业许可、无试用的隔离 Compose 环境，用无副作用的模拟 MCP 服务验证。管理凭据只用于配置，Agent 只持受限凭据。

1. 打开管理 UI，创建一个团队和两个受限 Key，验证模型白名单、限流与撤销。记录接口状态和实际生效结果。
2. 给一个 Key 只开放读取工具。分别测试列举、直接调用、跨团队访问和撤销后调用，核对模拟服务收到的请求。
3. 对模拟写入要求审批。验证未批准、变更参数、重复提交、L5 不可用时均无执行副作用。确认 Agent 无网络或凭据直连工具。
4. 若内置 MCP 入口无法在执行前强制检查 L5，保留可复用的注册与权限能力，在受保护工具前增加执行检查。仅在证明确有缺口后开发适配代码。

## MCP 实测结果

使用锁定的 DHI 1.110.0 镜像，无企业许可配置，独立 Compose 项目 `sai-mcp-check`。通过 `POST /v1/mcp/server` 注册 [Context7 托管服务](https://context7.com/docs/clients/claude-code)（`https://mcp.context7.com/mcp`）和[本地时钟](../tests/mcp_clock.py)（`http://clock:8000/mcp`），均为 HTTP 传输。仅时钟容器加入工具服务端网络与网关通信，无宿主机端口。Context7 查询需联网，本次只发送公开 FastAPI 查询。

| 验证项 | 独立 Key，REST | 继承团队权限的 Key，原生 MCP |
|---|---|---|
| 工具发现 | utc_time、resolve-library-id | clock-utc_time、context7-query-docs |
| UTC 时间 | 成功 | 成功 |
| Unix 时间 | HTTP 403 | isError=true |
| FastAPI 库 ID | 返回 /websites/fastapi_tiangolo | isError=true |
| FastAPI 文档 | HTTP 403 | 返回官方入门示例 |

管理员能列出全部四个工具。两组分别在 Key 和 Team 的 `object_permission.mcp_servers` 中指定两个服务器 ID，并在 `mcp_tool_permissions` 中按服务器 ID 列出允许的原始工具名。直接调用未授权工具均被拒绝。原生 MCP 的 HTTP 200 仍可能带有工具错误，调用方必须检查结果。时钟服务执行日志只出现 utc_time。未检查远程服务日志。此次不涉及模型推理、L5 审批或全路径隔离验收。

以上记录来自历史独立测试环境。当前请使用[统一 OPC 的 MCP 验收流程](../apps/mcp-check/README.md)，无需另起测试项目。
