# 本地模型性能测试

启动已下载模型的 OPC 后，在仓库根目录运行一条命令即可完成整套性能测试。

```sh
./llmops/stack.sh opc benchmark
```

脚本按目录逐个测试模型。默认 OPC 的四个模型共运行 12 组测试。每组先发送一次请求，再计时两次，生成上限为 12 个 token。快速测试适用于检查功能，增加 `--runs 20` 可扩大样本量。

| 场景 | 对话和推理 | 文本向量 |
| --- | --- | --- |
| single | 单路流式生成，绕过缓存 | 单条输入，绕过缓存 |
| concurrent | 两路并发，绕过缓存 | 两路并发，每次两条输入 |
| repeat | 非流式重复请求 | 重复相同输入 |

脚本在 LiteLLM 容器内使用管理员密钥调用本地网关，会产生推理负载和用量记录。标准错误显示进度，标准输出为 JSON Lines，每组一行，最后一行汇总模型数、通过数、失败项和耗时。单组请求失败后继续测试，其余组结束后以非零退出码报告失败。输出不包含密钥、提示内容或模型回复。

## 可选参数

```sh
# 流式对话，观察首 token 和生成吞吐
./llmops/stack.sh opc benchmark --model qwen3.5:2b --concurrency 1 --tokens 32 --runs 10

# 向量批处理和并发测试
./llmops/stack.sh opc benchmark --model qwen3-embedding:0.6b --batch 2 --concurrency 2 --runs 10

# 重复完全相同的请求，分别检查对话和向量缓存
./llmops/stack.sh opc benchmark --model qwen3.5:2b --cache --runs 5
./llmops/stack.sh opc benchmark --model qwen3-embedding:0.6b --cache --runs 5

# 输出到文件，便于比较不同配置
./llmops/stack.sh opc benchmark --model gemma4:e2b-it-qat --runs 5 > /tmp/gemma.jsonl
```

使用企业版时将 `opc` 改为 `enterprise` 并使用相应的模型 ID。重排模型执行单路和并发测试，不测响应缓存。Ollama 默认关闭测试请求的 thinking，可加 `--think` 开启并适当增加 `--tokens`。普通流式测试将推理内容也计入首 token。每轮按模型顺序运行，并发只针对同一模型。单机内存紧张时可用 `--concurrency 1` 只测单路。

## 如何读结果

- `first_request_ms` 单独记录首次请求。可能包含模型加载时间，脚本不会强制卸载模型。要测冷启动，先用 `./llmops/stack.sh opc exec -T inference /usr/bin/ollama ps` 确认目标模型未加载。
- `p50_ms`、`p95_ms` 是后续成功请求的端到端耗时，按最近秩计算。小样本仅供快速检查。比较时请固定硬件、模型版本、并发和 token 上限。
- `ttft_p50_ms`、`ttft_p95_ms` 计算从发送请求到收到首个非空文本或推理片段的耗时。
- `output_tokens_per_s` 使用服务端返回的生成 token 总数除以整轮墙钟时间，包含排队和首 token 等待。服务端未返回计数时为 null。`vectors_per_s` 和 `requests_per_s` 同样按整轮耗时计算。
- `single` 和 `concurrent` 使用的 `bypass` 模式每次使用不同输入并禁止读写缓存。`repeat` 场景使用非流式请求，首轮预热后重复同一输入，不会强行开启服务器缓存。结果标为 `repeat`，不能仅凭耗时断定命中。在无其他流量时对照 `./llmops/stack.sh opc logs --since 5m inference` 中的 POST 次数。不要分享原始日志。
- `first_error` 和 `errors` 分别记录首次及后续请求错误。出现失败时退出码非零。使用专用测试环境，避免并发测试影响正在使用的服务。

## 响应缓存

在私有 `.env` 中配置。已有安装若没有 Redis 密码，先运行 `./llmops/stack.sh init-db`。

```dotenv
OPC_RESPONSE_CACHE=true
ENTERPRISE_RESPONSE_CACHE=false
CHAT_CACHE_TTL=3600
EMBEDDING_CACHE_TTL=86400
```

TTL 单位为秒，设为 0 可禁用对应类型。更改后执行 `./llmops/stack.sh opc up -d --no-deps --force-recreate --wait litellm`，企业版替换部署名称。修改开关不会删除已有数据，旧条目会按原 TTL 过期。更换同名模型的权重后，应避免在旧缓存过期前复用相同模型 ID。

普通非流式文本对话与向量结果按 API 密钥、团队及用户分区。不同用户应使用独立密钥。工具调用、工具历史、流式请求和带有 `metadata.sensitive=true` 的请求跳过缓存。客户端处理敏感内容时请发送 `Cache-Control: no-store`，或在请求体中设置 `"cache":{"no-cache":true,"no-store":true}`。系统不会自动识别所有敏感文本。

缓存和限流共享 Redis 内存。响应中可能包含敏感内容，请限制管理员访问并监控内存。默认 noeviction 策略在内存不足时会拒绝写入，可能影响限流计数。关闭响应缓存后 Redis 仍用于协调。

终端和[评测报告](../evaluation/README.md)中的 `usage` 显示输入、输出和总 token。用 `run_id` 可查询 PostgreSQL 历史。
