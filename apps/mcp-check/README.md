# Sovereign MCP check

在独立的 sai-mcp-check 环境复跑，使用仓库根目录执行以下命令。

```sh
python3 apps/mcp-check/manage.py check
```

主机脚本读取本机 .env.mcp-check 的管理员密钥核对注册信息并通过 LiteLLM A2A 发起 check。脚本另用 Agent 专用密钥测试缺少追踪标识、越权调用 unix_time 和 daily_forecast 三种拒绝场景。容器只获得 .env.mcp-agent 中的 Agent ID 和短期密钥，连接独立内部网络，无对外端口。不要提交这两个文件。

Agent 仅支持同步 message/send 的 check 指令。它通过 LiteLLM REST 发现四个工具，读取 UTC 时间、新加坡天气，并用 Context7 返回的库 ID 查询 FastAPI 入门文档。外部服务需要联网。该固定流程不加载模型。按返回的 trace_id 在 LiteLLM 用量记录中查找同一 session_id 的一次 asend_message 和四次 call_mcp_tool，并核对 agent_id。Trace ID 只用于关联，身份依据是绑定到注册记录的虚拟密钥。

## 首次部署或密钥过期

前提是独立 OPC 测试栈已运行，已在 LiteLLM 中注册 clock、weather、context7。若密钥已过期，先移走旧的 deploy/compose/.env.mcp-agent 文件。setup 会复用同名注册记录，签发 24 小时密钥。旧密钥不会自动撤销，提前换发请在 LiteLLM 中撤销旧密钥。

```sh
export LLMOPS_PROJECT_NAME=sai-mcp-check
export LLMOPS_ENV_FILE="$PWD/deploy/compose/.env.mcp-check"
python3 apps/mcp-check/manage.py setup
./llmops/stack.sh opc -f "$PWD/deploy/compose/compose.mcp-check.yaml" --profile agent up -d litellm mcp-agent
python3 apps/mcp-check/manage.py check
```

管理端可在 Agents 查看 sovereign-mcp-check，在 Virtual Keys 按别名查找绑定凭据。当前测试只验证机器身份、工具授权和追踪，未配置最终用户委托或人工审批。
