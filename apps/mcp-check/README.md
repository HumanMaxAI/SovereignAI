# Sovereign MCP check

## 用 OPC 标准版验证 Agent

在仓库根目录执行，沿用当前 OPC 的项目、环境文件和网络设置。若此前在同一个终端导出了旧项目的变量，先执行 `unset LLMOPS_PROJECT_NAME LLMOPS_ENV_FILE` 切回默认 OPC。

```sh
./llmops/stack.sh opc standard
./llmops/stack.sh opc standard ps
./llmops/stack.sh opc standard mcp-smoke
```

若已运行高级版，请把上述命令中的 `standard` 换成 `advanced`，以免切换到标准版时停止 Langfuse。高级版可另运行 `./llmops/stack.sh opc advanced langfuse-smoke`。

`unified` 是高级版的别名，同时启用 `LLMOPS_MCP=1`、`LLMOPS_AGENT=1` 和 `LLMOPS_LANGFUSE=1`，不带子命令等价于 `up -d --wait`。也可分别导出开关后用 `opc up -d --wait`。Agent 自动启用 MCP。后续管理请保留相同开关或使用 `opc unified down`。如原有部署使用了 `LLMOPS_NETWORK_CIDR`，请继续导出同一个网段。

启动先等待网关、Clock 和 Weather 就绪，再注册两个本地服务与远程 Context7。发现同名地址冲突时中止。测试 Agent 凭据保存到 `deploy/compose/.env.mcp-agent.<项目名>`。重新启动会复用有效密钥，收到 HTTP 401 后换发 24 小时密钥。旧项目的数据库和密钥不迁移。模型准备和缓存规则见[部署指南](../../deploy/compose/README.md)。

同一凭据文件的并发 setup 通过旁边的 `.lock` 文件串行执行：锁覆盖读取凭据、注册 MCP 服务、注册/复用 Agent 和写入凭据的全过程；锁文件权限为 600，不跟随符号链接，进程退出或被强制结束后自动释放。默认等待上限 60 秒，可用 `LLMOPS_AGENT_LOCK_TIMEOUT` 调整，超时会明确报错。取得锁后会重新读取凭据。生成新 Key 后若写凭据失败，会撤销刚生成的 Key；撤销也失败时只报告 Key 别名，不打印 Key 本身。

setup 在任何一步被强制结束后，重跑会清理上次留下的 Key。每次生成 Key 前，setup 先生成一个随机标识，写入 `.lock` 文件并落盘，再把它放进 Key 的别名和元数据（`setup_id`）。重跑时只撤销 `.lock` 中登记过、元数据标识一致、且凭据文件没有引用的 Key。标识不含路径或用户名，因此其他凭据文件、其他机器或容器（即使路径相同）以及用户自建的 Key 不受影响。查询或撤销失败时 setup 报错并返回非零，再次运行会继续清理。

以下 Key 不会自动清理，需要手工删除或等待 24 小时到期：旧版本生成的（没有 `setup_id`）；`.lock` 文件被删除后留下的；别名或元数据被人改过的。不要删除 `.lock` 文件。被强制结束时，若网关仍在处理生成请求，Key 可能在重跑之后才出现，下一次 setup 会撤销它。

**每次重启 LiteLLM 网关后都必须重新运行 setup**（`./llmops/stack.sh opc standard` 等 `up` 流程会自动执行）。网关内存注册表在重启后为空：在 setup 运行前，`GET /v1/agents` 会返回空列表，已有 Agent Key 的 `x-litellm-trace-id` 强制检查也会暂时被跳过。要让一个 Agent 真正停止调用，**仅停用 Agent 不够**；必须同时删除或封禁它绑定的虚拟 Key（例如调用 `/key/delete` 或 `/key/block`），并确认旧 Key 被拒绝。只停用 Agent 时，其旧 Key 在网关重启后仍可通过认证并调用允许的工具；工具权限限制仍然有效，但不能替代撤销密钥。

MCP 测试通过网关调用 Agent，访问天气与 Context7 服务。它不调用模型。Langfuse 测试另发一次模型请求，验证推理观测。两者共用网关，目前没有把每次工具调用导出为独立 Langfuse span。

## 验收范围

测试脚本检查缺少追踪标识、越权调用 unix_time 和 daily_forecast 三种拒绝场景。Agent 容器只获得自己的 ID 和短期密钥，连接独立内部网络，无对外端口。

Agent 仅支持同步 message/send 的 check 指令。它通过 LiteLLM REST 发现四个工具，读取 UTC 时间、新加坡天气，并用 Context7 返回的库 ID 查询 FastAPI 入门文档。外部服务需要联网。该固定流程不加载模型。按返回的 trace_id 在 LiteLLM 用量记录中查找同一 session_id 的一次 asend_message 和四次 call_mcp_tool，并核对 agent_id。Trace ID 只用于关联，身份依据是绑定到注册记录的虚拟密钥。

管理端可在 Agents 查看 sovereign-mcp-check，在 Virtual Keys 按别名查找绑定凭据。当前测试只验证机器身份、工具授权和追踪，未配置最终用户委托或人工审批。
