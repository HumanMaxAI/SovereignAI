# Moonshot → LiteLLM Lens Evals

已经在本地 OPC 验证 LiteLLM 1.110.0、[Lens 0.15.0](https://github.com/BerriAI/lens/tree/9acb2d0738cf490402d4c4d3476853e8fd0dc23b) 和 ClickHouse 26.9。此接入使用官方 Lens Compose 文件及其镜像，适用于本地单机、单个受信任的管理环境。只在一套本地栈启用，独占 4318 端口及部署目录下的 .env.lens。勿跨租户共享。网关连接后也可以将用量数据发往本地 Lens。

## 首次连接

在仓库根目录执行，沿用启动栈的环境文件与项目名。下例为默认 OPC。先完成模型部署和 Moonshot 镜像构建。

```sh
export LLMOPS_PROJECT_NAME=sovereignai-opc
./evaluation/lens/start.sh
./llmops/stack.sh opc -f "$PWD/deploy/compose/compose.lens.yaml" up -d --no-deps --wait litellm
```

启动脚本下载并校验固定版 Compose 文件，生成网关和 Lens 的共享密钥。凭据、下载的配置和数据库卷须保留。Lens 和 LiteLLM 通过项目独立的内部网络连接。ClickHouse 只接入 Lens 存储网络。重新部署网关时保留原有 Compose 覆盖文件并追加 compose.lens.yaml，否则会断开 Lens。不要使用 --remove-orphans。

使用已有独立 Lens 时，先设置 LENS_PROJECT 和 LENS_DIR，指向原 Compose 项目及包含 compose.yaml、.env 的目录。已有凭据和数据卷不能另行初始化。统一 OPC 用户请将上述网关重连命令中的 `opc -f` 改为 `opc unified -f`，保留 MCP、Agent 和 Langfuse 配置。

## 运行和导入

```sh
./llmops/stack.sh opc eval run arc-easy --limit 4 --lens --request-logs
./llmops/stack.sh opc eval lens RUN_ID
```

首条执行测试，第二条按 ID 从当前项目数据库重发已有报告。需保留本机数据集缓存。缺少数据可先执行 `eval fetch arc-easy`。只传 --lens 可独立写入 Lens。--request-logs 另写网关的请求日志。打开命令输出的 Lens 链接，或在 Gateway 的 Lens → Evals 中选择 moonshot 开头的记录。登录账号默认 admin，密码取自本地部署环境的 LITELLM_MASTER_KEY。可用 LENS_UI_USER 与 LENS_UI_PASSWORD 覆盖。仅支持本地密码登录。导入脚本使用控制台会话，独立 Lens 的管理员与控制台可能看到不同的评测范围。

Lens 保存固定数据集的实际问题、预期答案和断言结果。每条断言对应一个新建的 OTLP 检查记录，包含评测 ID、模型、题号和判定，不复制模型回答或原始推理链路。临时追踪密钥使用后撤销。task_completed 检查的是本地规则是否通过。选择题答对或未检出目标词计通过，无法判定的批次不发布。Lens 中的成本和延迟不能代替原始模型指标，实际用量查 Moonshot 报告。默认门槛为 100%，第一轮还可能提示缺少 main 基线。状态和重试映射存于 reports/summary 下的 lens 目录，保留该目录可避免串行重发产生重复运行。

当前版本组合已验证 Evals 列表及运行摘要。Signals、活动和模型信息等部分辅助接口可能返回 404。测试仍由 CLI 发起，Lens 展示已执行的断言。
