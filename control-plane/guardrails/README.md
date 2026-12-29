# L3.2 · LiteLLM 免费版内容护栏

[查看脱敏对话、KYA 及 Langfuse 测试截图](../../docs/evidence/l3/README.md)

网关统一执行凭据规则。[配置文件](litellm.yaml)使用 LiteLLM [内置过滤器](https://docs.litellm.ai/docs/proxy/guardrails/litellm_content_filter)，匹配到密钥、带标签的密码、Bearer 令牌或私钥头时拒绝输入，输出中的匹配内容替换为占位符。所有 Agent 都受这些规则约束。

[自定义回调](customer_policy.py)复用同一过滤器处理客户信息。当前识别中国大陆手机号、18 位身份证号、邮箱和 16 位卡号样式。下表同时适用于聊天输入和输出。

| LiteLLM 认证身份 | 全部候选地址均为内部且无备用路由 | 外部、混合、未知或配置了备用路由 |
|---|---|---|
| Agent ID 已授权 | 保留客户原文 | 脱敏 |
| 其他 Agent 或未绑定 Agent | 脱敏 | 脱敏 |

身份取自认证结果的 `agent_id`，忽略请求 metadata 中自报的权限。地址取自网关模型配置的 `api_base`，按完整字符串匹配。配置备用路由时首跳就脱敏。每次部署调用前再核对地址。内部地址应由管理员控制，不能指向会转发到外部的代理。

处理客服工单时，Agent 可在业务系统内保留工单 ID 与客户的关联，发给外部模型的文本只含占位符。当前占位符按类别生成，同类的不同客户会得到相同标记，无法据此还原身份。工单级授权仍由业务系统执行。

## 一条命令验收

在仓库根目录执行。默认使用[官方公开镜像](../../deploy/compose/images.lock.env)，免登录即可运行；如果设置了 `SOVEREIGNAI_IMAGES=dhi`，需要先执行 `docker login dhi.io`，未登录时脚本会给出明确提示。强烈建议使用 DHI，切换方式和差异见[镜像清单](../../deploy/compose/IMAGES.md)。

```sh
./llmops/stack.sh guardrails-check
```

[验收脚本](check.py)在禁用外部网络的临时容器中运行锁定的 LiteLLM 1.115.1 代理，加载部署脚本生成的规则和缓存回调。使用[测试认证模块](probe_auth.py)和回环地址上的模拟模型，移除数据库、Redis 和观测依赖。无需企业许可、模型权重或项目凭据。测试认证模块不会挂载到正式网关。

- 四种权限与去向组合、未绑定身份、内部 503 后切换到模拟外部模型共六组，直接断言后端收到的文本。
- 验证普通中文、带区号手机号、自报身份、覆盖推理地址和空护栏列表。命中凭据规则时检查拒绝状态与后端新增调用为零。
- 比较普通响应和每段五字符的流式响应，覆盖跨段客户信息、密钥、含空格的密码和合成多行私钥。

## 真实 KYA 验收

```sh
./llmops/stack.sh kya-check
```

[脚本](kya.sh)在临时 PostgreSQL 19 中执行迁移，通过 LiteLLM API 注册两个非公开 Agent，签发有效期十分钟、限定聊天路由和模型的密钥，另发一把未绑定密钥。网关重启时只把第一个注册 ID 放入原文白名单。该模式不加载测试认证模块。容器共享禁用外网的回环网络，无宿主端口，退出时清理临时数据。用例仍采用合成客户信息和模拟推理端。

启用护栏后，已绑定 Agent 的聊天请求必须带非空 `x-litellm-trace-id`。在锁定版本的隔离测试中，仅配置注册项的追踪要求曾在重启后放行无追踪请求，回调再次检查该头。聊天凭据不可列举 MCP 工具。撤销密钥后复测同一入口和[工单 MCP](../tasks/README.md)。验收还检查只读角色权限、撤销后禁止已审批退款、同名密钥替换与重新委托。另用独立的受限密钥经 LiteLLM 调用本地 MCP，核对资源授权和下游实际收到的参数。见 [KYA 评估与验收目标](../../docs/kya-2027.zh-CN.md)。

## 测试环境启用

默认关闭。宿主机在生成配置时读取 `LLMOPS_GUARDRAILS`，只把它写入 Compose 的 .env 不会启用。以下示例沿用 OPC 标准版，现有环境应保留原档位、项目名和环境文件。

```sh
export LLMOPS_GUARDRAILS=1
./llmops/stack.sh opc standard config --quiet
./llmops/stack.sh opc standard up -d --wait
```

两个白名单默认留空，此时所有身份都脱敏。如需允许原文，在部署环境文件中配置以下两项，多个值用英文逗号分隔。

- `CUSTOMER_PLAINTEXT_AGENTS` 填注册记录中的 Agent ID，禁止填入虚拟密钥。先核对虚拟密钥与 Agent 的绑定。
- `CUSTOMER_INTERNAL_BASES` 只填受信任的推理地址。仓库 OPC 默认为 `http://inference:11434`，enterprise 默认为 `http://inference:8000/v1`。

重新部署时保持开关一致。启用期间关闭网关响应缓存，既有缓存不会被删除。回滚时执行 `export LLMOPS_GUARDRAILS=0` 并按原档位重新部署，恢复原缓存策略。

## 验证边界

本次仅验证 `/v1/chat/completions` 消息正文。上线前仍需在真实推理、Redis 与多实例环境复测，并检查日志和观测出口。MCP、工具参数、推理字段、图片、嵌入和其他 API 未验收。

格式匹配可能把订单号识别为卡号，也可能漏掉无标签口令、超长或变形凭据、姓名和地址。未引入 Presidio。扩展识别范围前可用中文标注集评估误报、漏报和延迟。
