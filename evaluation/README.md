# 模型评测与用量

在仓库根目录操作已启动的栈。企业版把 `opc` 换成 `enterprise`。首次使用 Moonshot 先按[连接器说明](moonshot/README.md)构建镜像。

```sh
./llmops/stack.sh opc eval                       # Moonshot 单次连通性检查
./llmops/stack.sh opc eval performance           # 所有已配置模型的性能测试
./llmops/stack.sh opc eval history               # 当前项目与部署模式的最近 50 次记录
./llmops/stack.sh opc eval show RUN_ID           # 用实际 run_id 查看完整 JSON
```

`eval moonshot` 等同于 `eval`，`benchmark` 等同于 `eval performance`。只执行 `eval --export` 不发送请求，也不生成报告。

## 查看结果

测试在容器中运行。宿主机的 `cli.py` 调用测试入口，`reports.py` 汇总指标并保存结果。终端标准输出保留 JSON 或 JSON Lines，标准错误打印 HTML 路径。默认目录已被 Git 忽略，可在宿主机导出 `EVAL_REPORT_DIR` 修改。

- `reports/summary/<项目>/<模式>/index.html` 汇总最近 50 次评测，点击时间打开详情。旁边的 index.json 可用于自动化。
- `reports/{moonshot,performance}/<run_id>.{html,json}` 保存每次结果。JSON 的 `results` 包含各场景，顶层为整次合计。时间使用 UTC。

| 字段 | 含义 |
| --- | --- |
| usage.prompt_tokens / completion_tokens / total_tokens | 网关返回的输入、输出、总 token，包含首次成功请求和缓存返回值 |
| cache_hits | 响应缓存命中次数 |
| uncached_tokens | 排除响应缓存命中后的总 token，不能直接换算成费用或 GPU 工作量 |
| status | 请求或连接器执行状态。Moonshot 的 exact_match 单独显示，不代表模型质量评分 |

性能分位数和吞吐不含首次请求。请求失败时仅统计成功响应的用量，结合错误项查看。缺失字段显示为 null 或 —。重复请求开启缓存时，通过请求 ID 核对 LiteLLM 异步用量日志，最多重试 25 次。无法确认时保留未知值。测试用的模型输入、回复、密钥和请求 ID 不写入报告。

## 存储和备份

首次使用自动在现有 PostgreSQL 容器中创建独立数据库 `sovereign_eval`，撤销 PUBLIC 访问，管理脚本通过容器内本地连接读写。项目和部署模式用于筛选历史。数据库写入失败时保留本地详情并输出警告，索引可能滞后。历史查询需要数据库在线。索引链接依赖本机详情文件，换机时一起复制报告目录。

现有 LiteLLM 备份不包含评测库。请单独备份，并按组织保留策略管理数据库和本地文件。最近 50 条仅为显示限制。

```sh
umask 077
./llmops/stack.sh opc exec -T postgres pg_dump -U postgres -Fc sovereign_eval > sovereign_eval.dump
```

报告右上角可切换中英文。英文汇总为 `index.en.html`，详情为 `<run_id>.en.html`。连接检查显示固定公开指令及匹配结果。[提示注入小样本](moonshot/README.md)另列每条判定。

[接入 LiteLLM Lens 原生 Evals](lens/README.md) 可使用 `eval run arc-easy --lens` 发布新结果，或用 `eval lens RUN_ID` 导入历史记录。
