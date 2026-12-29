# L3 验收记录 · 2026-12-24 UTC

本次验证了以下问题。客户资料离开网关前是否已脱敏？上级撤销授权后，子任务还能否执行？审计人员能否核对工具调用，同时避免把业务正文写入 Langfuse？换版之前能否发现受影响的授权？

以下报告截图是用本次测试输出和 API 回读数据生成的本地 HTML 报告截图。[查看对应的命令输出与 JSON 字段](verification.txt)。数据来自隔离测试，未使用真实客户信息或外部模型。

## 1. 客服对话的输入和输出

客服 Agent 已获内部原文权限。本次请求选择模拟外部推理地址，网关将手机号、邮箱、证件号和卡号替换为类别占位符。第二段取自后端实际接收的消息。模拟模型刻意在回复中再次写入合成手机号和邮箱，第三段为客户端实际收到的回复。工单编号 TS-2048 得以保留，示例没有执行退款或在业务系统登记工单。

![TS-2048 的合成请求、模拟模型实际收到的脱敏请求和网关返回给用户的回复](dialogue.png)

## 2. 身份、委托、审批与撤销

当前全量 107 项 Python 测试通过（首次验收时为 92 项）。另运行真实 LiteLLM 1.110.0、PostgreSQL 19 和本地 MCP。用量记录按工具调用 ID 和专用转发凭据的二次摘要核对。测试覆盖越权、并发重复执行、父密钥撤销及同名密钥替换。在上级密钥被删除后，已审批的子任务也未能执行。

![单元测试汇总和 KYA 集成测试的通过记录](checks.png)

## 3. Langfuse 实际回读

独立运行本地 Langfuse 和测试工单服务，网关与下游工具使用回环模拟服务。按该次调用的 trace ID 回读到类型为 TOOL 的观测记录，input 与 output 都是 null。截图包含 API 选定字段。这里展示的是第二次独立运行，不能用其追踪 ID 查询上图 KYA 测试的临时数据库。

![Langfuse 工具追踪 API 返回的类型、起止时间以及空输入输出](langfuse.png)

此检查只验证当前导出的观测字段。它不能证明数据库、代理错误日志或其他第三方系统都不保留敏感信息。

<a id="policy-preview"></a>

## 4. 策略模拟与发布冲突

加入预览功能后 97 项 Python 测试通过，当前含撤销并发、幂等与管理后台权限回归共 107 项通过。下图来自独立的合成工单验收（历史截图，当时 97 项）。将额度从 500 分降至 200 分时，300 分的新申请不再满足策略。新增 worker 作为转委托对象，原来的 clock 授权规则不变。新版本仍会使全部旧版本任务失效，包括涉及 clock 的旧授权。

![策略变更影响计数、三条申请模拟、HTTP 409 与当时 97 项测试结果](policy-preview.png)

[查看本轮预览 JSON 和测试输出节选](policy-preview.txt) · [接口及统计口径](../../../control-plane/tasks/README.md)

## 5. L3 管理后台

以下为 [React 管理后台](../../../control-plane/console/README.md)的真实 Chrome 页面。测试在独立 Docker 卷内创建 4 个 Agent、10 个任务，通过本地 MCP 提交 10 笔模拟退款。截图时还有 3 笔待审批，审批人通过一笔后队列降至 2 笔。管理员不能代替审批人操作。测试还验证了委托人撤销、修改策略后重新预览、发布 v2 并回读上限，以及跨租户读取被拒绝。

![管理员总览](console-overview.png)

[登录](console-login.png) · [移动端总览](console-mobile.png) · [策略影响预览](console-policy.png) · [审批人队列](console-review.png)

## 复现

在仓库根目录运行。默认不打印对话。以下开关仅让隔离测试额外输出固定的合成对话和策略预览结果，请勿替换成客户原文。

```sh
python3 -m unittest discover -s tests
L3_TEST_EVIDENCE=1 ./llmops/stack.sh l3-check
L3_TEST_EVIDENCE=1 ./llmops/stack.sh kya-check
```

若要验证 Langfuse，请先启动具有 Langfuse 的高级版环境。设置 `L3_REGISTRY_PROJECT` 为该 Compose 项目名，通过受信任的环境注入 `L3_LF_PUBLIC_KEY` 和 `L3_LF_SECRET_KEY`，使用**单独的 Langfuse 项目**的完整公钥和密钥（不要与网关共用同一对项目密钥；若本地能取得网关公钥且与 `L3_LF_PUBLIC_KEY` 相同，启动会被拒绝）。以下命令留下的临时容器直接接入 `${L3_REGISTRY_PROJECT}_lf-link`，直接写入合成工具追踪并通过 API 回读，不经过 `l3-serve` 的 POST-only 转发代理，因此只验证导出器与回读配置，不验证代理路径。每次运行的追踪 ID 和耗时会变化。

```sh
./llmops/stack.sh l3-langfuse-check
```

当前全量单测为 107 项。`verification.txt`、`policy-preview.txt` 与截图保留当时运行记录（92/97 项）。

[工单审计接口](../../../control-plane/tasks/README.md) · [聊天护栏及 KYA 验收](../../../control-plane/guardrails/README.md)
