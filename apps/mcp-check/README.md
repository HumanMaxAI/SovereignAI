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

MCP 测试通过网关调用 Agent，访问天气与 Context7 服务。它不调用模型。Langfuse 测试另发一次模型请求，验证推理观测。两者共用网关，目前没有把每次工具调用导出为独立 Langfuse span。

## 验收范围

测试脚本检查缺少追踪标识、越权调用 unix_time 和 daily_forecast 三种拒绝场景。Agent 容器只获得自己的 ID 和短期密钥，连接独立内部网络，无对外端口。

Agent 仅支持同步 message/send 的 check 指令。它通过 LiteLLM REST 发现四个工具，读取 UTC 时间、新加坡天气，并用 Context7 返回的库 ID 查询 FastAPI 入门文档。外部服务需要联网。该固定流程不加载模型。按返回的 trace_id 在 LiteLLM 用量记录中查找同一 session_id 的一次 asend_message 和四次 call_mcp_tool，并核对 agent_id。Trace ID 只用于关联，身份依据是绑定到注册记录的虚拟密钥。

管理端可在 Agents 查看 sovereign-mcp-check，在 Virtual Keys 按别名查找绑定凭据。当前测试只验证机器身份、工具授权和追踪，未配置最终用户委托或人工审批。
