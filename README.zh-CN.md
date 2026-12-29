# SovereignAI

[English](README.md) | 简体中文

[模型部署资源索引](docs/model-resources.zh-CN.md) · [参数、权重大小与内存预算 CSV](docs/model-resources.csv)

[L3 管理后台 · React + TypeScript](control-plane/console/README.md)

[L3 本地委托、MCP 审批与审计](control-plane/tasks/README.md) · `./llmops/stack.sh l3-check`

[L3 实测截图 · 对话脱敏、KYA 与 Langfuse 回读](docs/evidence/l3/README.md)

## What · 什么是主权 AI？

主权 AI 意味着你有能力决定数据在哪里处理、使用哪个模型、谁可以访问，并能在需要时更换模型或运行环境。

**从国家到企业，从一人公司到个人，每个层面都需要这种自主权，也都可以从自己能掌控的设备和任务做起。** SovereignAI 是一套开源工具，帮助你在自己的设备上运行、管理和评测 AI 模型。

## Why · 为什么需要主权 AI？

个人用 AI 整理私人笔记时，需要决定哪些内容可以离开电脑。一人公司用 AI 处理客户资料时，需要考虑外部服务中断后能否继续工作。企业让多个团队共用模型时，还需要知道谁有权调用、用了多少，以及换一个模型能否满足业务要求。

这些选择越早掌握在自己手中，日后调整工作方式就越容易。

## How · 如何迈出第一步？

1. **在本地跑通一个任务。** 个人和小团队可以从 [OPC 单机版](#opc-快速开始)开始，按设备内存选择模型。下载好镜像和模型后，断开外网，试着用本地模型整理一份笔记。
2. **管理访问和用量。** 通过 LiteLLM 统一接入模型，为不同应用或团队分配独立密钥，设置调用限额并查看用量记录。
3. **验证能否更换模型。** 用同一组任务比较不同模型的回答质量，再结合[本地性能测试](docs/llmops-benchmark.md)和[评测报告](evaluation/README.md)，判断哪个模型适合你的设备和工作。

## 项目进展

[当前部署与规划架构图](docs/architecture.md#current-compose-deployment) · [Moonshot 测试集目录](evaluation/moonshot/README.md#dataset-catalog)

已实现第 1、2 层的 Docker Compose 部署。OPC 版已在本地 CPU 环境完成四个模型的离线推理测试。企业版已提供 vLLM 配置，仍需在 NVIDIA GPU 主机上实测。[MCP 测试 Agent](apps/mcp-check/README.md) 已支持通过 LiteLLM 验证身份、工具权限和调用追踪。完整的编排、运行时信任验证和 Kubernetes 部署仍在规划中。评测结果可选用 [Lens 本地导入](evaluation/lens/README.md)。

## 选择部署方式

| 项目 | OPC 单机版 | 企业单机版 |
| --- | --- | --- |
| 推理服务 | 一个 Ollama 容器共享多个模型 | 每个模型使用独立的 vLLM 容器和缓存卷 |
| 硬件 | 当前镜像使用 CPU，包括 Apple Silicon 上的 Linux 容器 | Linux、NVIDIA GPU 和 NVIDIA Container Toolkit，完整示例使用 4 张 GPU |
| 模型来源 | Ollama 官方仓库 | Hugging Face Hub |
| 适用场景 | 本地开发、个人或小团队使用 | 在专用 GPU 主机上部署和验证模型服务 |

两种部署均使用 LiteLLM、PostgreSQL 和 Redis。Redis 通过独立内部网络连接网关，共享限流计数和协调状态，OPC 默认开启响应缓存，企业版默认关闭。详见[本地性能测试与缓存配置](docs/llmops-benchmark.md)。默认只有网关监听宿主机的 `127.0.0.1:4000`。推理服务和数据库分别接入独立的内部网络，不向宿主机发布端口。数据库保存虚拟密钥、用户、团队和用量记录。独立的一次性容器负责初始化数据库角色和迁移表结构。

**已有 PostgreSQL 18 数据的用户**请先按[升级指南](docs/postgresql-19.md)备份并迁移至 PostgreSQL 19，保留原数据卷和密钥。新安装可直接按下面的步骤初始化。

## OPC 启动菜单

在仓库根目录执行 `./llmops/stack.sh` 或 `./llmops/stack.sh opc`。回车默认最简版，输入 `q` 退出。

| 选择 | 模式 | 启动内容 | 直接启动 |
| --- | --- | --- | --- |
| 1 | 最简版 | LiteLLM、Ollama、PostgreSQL、Redis，支持多模型路由 | `./llmops/stack.sh opc minimal` |
| 2 | 标准版 | 最简版加 MCP 和测试 Agent | `./llmops/stack.sh opc standard` |
| 3 | 高级版 | 标准版加 Langfuse | `./llmops/stack.sh opc advanced` |

三种模式共用当前 OPC 项目。若已设置 `LLMOPS_NETWORK_CIDR`，请沿用同一网段。首次启动会初始化缺失的配置文件。模型按本机缓存复用，缺少主模型时可在启动后运行 `./llmops/stack.sh opc minimal pull-chat`。三种模式均使用同一模型目录，模型文件需要另行准备。

三档服务统一定义在 [compose.yaml](deploy/compose/compose.yaml)，通过启动脚本选择对应的服务和网关配置。

首次启动时，脚本会在 `deploy/compose/` 创建本地 `.env`。标准版和高级版按项目生成 `.env.mcp-agent.<项目名>`，三档中仅高级版加载 `.env.langfuse`。可选的 Lens 单独使用 `.env.lens`。请妥善保管这些文件，随数据库备份。

默认安装使用各项目官方公开镜像，全部固定版本和对应多平台 digest，**无需登录任何镜像仓库**。**强烈建议改用 Docker Hardened Images（DHI）**，尤其是生产环境和联网主机：DHI 提供最小化加固镜像和非 root 默认用户，部分组件可验证 Docker 签名；代价是需要一次 `docker login dhi.io`，且运行路径或 UID 与官方镜像不同。切换方式：先执行 `docker login dhi.io`，再设置 `SOVEREIGNAI_IMAGES=dhi`（或写入私有环境文件）。该选项对 `stack.sh` 的所有入口生效（`l3-check`、`l3-serve`、`guardrails-check`、`kya-check`、`opc` 三档和 `enterprise`）。默认模式启动时会打印一行非交互提示，给出切换方法；选 DHI 但未登录时会明确提示执行 `docker login dhi.io`。两种镜像的差异、安全限制和数据卷兼容性见 [镜像清单](deploy/compose/IMAGES.md)。

已有安装如果环境文件里没有记录 `SOVEREIGNAI_IMAGES`，会继续使用 DHI，不会被悄悄换成别的镜像，并提示如何保留 DHI 或切换到官方镜像。脚本不会删除、重建或自动迁移已有数据卷；切换前请先核对 `IMAGES.md` 中的 UID/缓存路径兼容性表（例如 vLLM 缓存卷和 `lf-v4-redis` 不能直接跨镜像集切换）。

从高级版切回标准版只停止 Langfuse 及其依赖。切回最简版还会停止 MCP 工具容器和测试 Agent，保留数据卷、密钥及数据库注册记录。原 `opc unified` 等同于 `opc advanced`。标准版和高级版的天气和 Context7 工具需要联网，Lens 仍单独启用。

## OPC 快速开始

准备 Docker Engine 或 Docker Desktop、Docker Compose 2.24 及以上版本（企业版需 2.24.4 及以上）、POSIX Shell、OpenSSL 和 Python 3.12 及以上版本。宿主机上的 Python 用于生成部署配置和执行运维命令，推理、网关和数据库均在容器中运行。

默认模型权重共约 9 GB，另需预留容器镜像和数据卷空间。Ollama 的内存上限为 5500 MiB，默认一次加载一个模型。切换模型时需要等待加载，整机还需为 LiteLLM、PostgreSQL、Redis 和操作系统预留内存。

### 1. 初始化

在仓库根目录执行以下命令。已有 `deploy/compose/.env` 时跳过 `init`，改用 `./llmops/stack.sh init-db` 补齐 Redis 密码。该命令保留现有密钥。

```sh
./llmops/stack.sh init
./llmops/stack.sh opc doctor
```

`init` 根据 [环境变量示例](deploy/compose/.env.example) 创建私有配置文件，并生成网关密钥、数据库密码和加密盐值；同时记录 `SOVEREIGNAI_IMAGES`（默认 `official`）。如需 DHI，先执行 `docker login dhi.io`，再用 `SOVEREIGNAI_IMAGES=dhi ./llmops/stack.sh init` 初始化，或稍后在 shell 中导出 `SOVEREIGNAI_IMAGES=dhi`。请妥善保管这些值，尤其是 `LITELLM_SALT_KEY`。不要提交私有配置或公开完整的 Compose 渲染结果。

### 2. 首次联网下载

```sh
LLMOPS_ONLINE=1 ./llmops/stack.sh opc pull
LLMOPS_ONLINE=1 ./llmops/stack.sh opc up -d --wait --wait-timeout 180
LLMOPS_ONLINE=1 ./llmops/stack.sh opc pull-models
```

`pull` 下载容器镜像，`pull-models` 将模型权重下载到 Ollama 的持久化数据卷。可在下载前编辑 [模型目录](deploy/compose/models.json)，删除不需要的附加模型。

### 3. 关闭推理服务的下载网络并验收

```sh
LLMOPS_ONLINE=1 ./llmops/stack.sh opc down
./llmops/stack.sh opc up -d --wait --wait-timeout 180
./llmops/stack.sh opc smoke
```

验收脚本检查鉴权、模型列表、实际推理、数据库连接以及临时虚拟密钥的创建、使用和删除。为缩短 CPU 测试时间，OPC 验收请求关闭 thinking，并将生成上限设为 32 个 token。应用请求仍可自行配置推理参数。

日常停止服务可执行 `./llmops/stack.sh opc down`。**请勿随意添加 `--volumes`**，该选项会删除本项目的模型缓存和数据库卷。

## 模型评测接口

使用 `./llmops/stack.sh opc eval --export` 导出不含密钥的 [AI Verify Moonshot 端点配置](evaluation/moonshot/README.md)。运行 `./llmops/stack.sh opc eval` 可通过 LiteLLM 发送一条连通性样例，不会启动完整评测集。

[评测模块](evaluation/README.md)统一记录输入、输出、总 token 和缓存命中次数。运行 `./llmops/stack.sh opc eval history` 查看历史。

## 一键性能测试

在运行中的 OPC 上执行以下命令，自动测试所有模型的单路、并发和重复请求性能，最后汇总结果。

```sh
./llmops/stack.sh opc benchmark
```

## 默认模型与 API

调用时将下表中的模型 ID 填入请求的 `model` 字段。可通过 `GET /v1/models` 查看当前密钥可访问的模型。

| 用途 | OPC 模型 ID | 企业模型 ID | 接口 |
| --- | --- | --- | --- |
| 对话 | `qwen3.5:2b` | `Qwen/Qwen3.5-9B` | `/v1/chat/completions` |
| 备用对话 | `gemma4:e2b-it-qat` | — | `/v1/chat/completions` |
| 推理 | `qwen3:1.7b` | `Qwen/Qwen3.5-4B` | `/v1/chat/completions` |
| 文本向量 | `qwen3-embedding:0.6b` | `Qwen/Qwen3-Embedding-0.6B` | `/v1/embeddings` |
| 检索重排 | — | `BAAI/bge-reranker-v2-m3` | `/v1/rerank` |

按[部署指南](deploy/compose/README.md#database-operation)创建允许访问目标模型的虚拟密钥，并将其保存到当前终端的 `APP_KEY` 环境变量。应用只使用所需模型的虚拟密钥，主密钥留给管理员。

```sh
curl http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $APP_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.5:2b","messages":[{"role":"user","content":"用一句话介绍主权 AI。"}],"think":false}'
```

## 企业版部署与隔离

先核对 [模型目录](deploy/compose/models.json) 中的 `chat_gpus` 和各模型的 `gpus`，确保 GPU 编号与主机一致且不重复。单卡只运行对话模型时，可复制一份目录文件，将 `enterprise` 设为 `{}`，将 `chat_gpus` 设为 `["0"]`，再用 `LLMOPS_CATALOGUE` 指向该文件的绝对路径。

首次部署前应核准权重来源，并将各模型版本固定到对应的 Hugging Face 提交。按[企业版部署步骤](deploy/compose/README.md#enterprise-host-vllm--litellm)联网准备权重，再关闭推理服务的下载网络，从缓存启动。

当前 Compose 配置只覆盖单机 LLMOps。生产环境还需落实管理面、应用、智能体、工具与 MCP、模型和数据服务之间的访问规则，以及出口限制、TLS、租户隔离和高可用。关闭推理服务的下载网络并不保证整个系统无法访问外网。

## 六层架构与仓库目录

| 层级 | 目录 | 职责 |
| --- | --- | --- |
| 1. 模型推理 | [llmops/inference](llmops/inference/) | 使用 Ollama 或 vLLM 提供本地推理服务 |
| 2. 模型路由 | [llmops/routing](llmops/routing/) | 通过 LiteLLM 统一接入模型、管理密钥并记录用量 |
| 3. 控制平面 | [control-plane](control-plane/) | 管理安全护栏、身份、策略、工具和 MCP 访问权限 |
| 4. 智能体编排 | [orchestration](orchestration/) | 协调智能体、工作流、状态和任务执行 |
| 5. 信任引擎 | [trust-engine](trust-engine/) | 在智能体执行过程中验证操作并记录决策依据 |
| 6. 智能体应用 | [apps](apps/) | 基于共享能力交付业务应用 |

第 1、2 层合称 LLMOps。层号表示职责划分，信任引擎贯穿智能体执行过程。模块间的版本化接口位于 [contracts](contracts/)，部署配置和测试分别位于 [deploy](deploy/) 和 [tests](tests/)。

## 部署原则与参考资料

所有可运行的组件均采用容器部署。默认使用各项目官方公开镜像以保证免登录安装，**强烈建议**选用 Docker Hardened Images（DHI），通过 `SOVEREIGNAI_IMAGES=dhi` 一键切换。通过配置和适配器集成上游项目，模型与持久化数据使用独立存储，密钥在运行时注入。评估数据主权时，还需核查数据存放地点、运维权限、网络出口、模型来源和适用法规。

- [架构与网络边界](docs/architecture.md)
- [Compose 部署指南](deploy/compose/README.md)
- [运维、备份与恢复演练](docs/llmops-operations.md)
- [容器镜像策略](images/README.md)

## 许可证

SovereignAI 采用 [Apache License 2.0](LICENSE)，适用于本仓库中的代码和文档。它下载或引用的容器镜像、模型和数据集仍适用各自的许可证，例如可选的 Langfuse 配置所用的 MinIO 镜像是 AGPL-3.0。再分发或对外提供服务前，请先确认这些条款。
