# Open-weight model deployment index

[简体中文](model-resources.zh-CN.md) · [CSV](model-resources.csv) · 2026-12-21

Start with the memory shortlist, then compare local Ollama packages or upstream checkpoints. The 23 tags and 51 checkpoints are sorted by size. Model names link to the source. This inventory does not change the model catalogue.

## Sizing DeepSeek V4.1

**[DeepSeek-V4.1-Flash-1214](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214) has 48 weight files totaling 510,296,712,944 bytes, or 510.30 GB (475.25 GiB).** The [snapshot](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/tree/1589ebaad349c28fa53ee02584ff0b48c1728522) contains 85 files totaling 510,311,320,090 bytes (510.31 GB, 475.26 GiB).

**A full Git LFS clone is estimated at 950.52 GiB (1.02 TB).** The working tree uses 475.26 GiB and 51 unique [LFS objects](https://huggingface.co/api/models/deepseek-ai/DeepSeek-V4.1-Flash-1214/tree/1589ebaad349c28fa53ee02584ff0b48c1728522?recursive=true) use another 475.25 GiB, usually under `.git/lfs/objects`. Plan for at least 1.1 TB of free disk for the clone, plus conversion and inference space.

The [family architecture](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash) lists a 552B backbone plus 196B Engram memory. Prefill activates 8B per token and decoding activates 16B. The [mixed format](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/blob/main/config.json) includes FP4 experts and FP8. Active parameters describe computation per step. Storage must cover all shards.

The estimate below gives **573 GiB** for full residency. With the [reference implementation](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/blob/main/inference/README.md) example of eight parallel ranks, a perfect split would average 71.6 GiB per rank. Sharding, Engram offload and unpacking change the GPU and host allocation. This does not establish support for a 1M context on eight 80 GB cards.

## Reading the tables

- **Size** sums listed file lengths. GB is decimal and GiB is binary. Repository totals include alternate exports, code and documentation, excluding Git history. The CSV contains exact bytes and revisions.
- **Budget** is a screening estimate of ⌈artifact GiB × 1.2 + 2⌉ for a single short text request with native weights fully resident. The 20% and 2 GiB are planning allowances. Compare with available CPU RAM, the unified memory pool or aggregate GPU memory and check each rank. Reserve additional space for the OS and other services.
- **Limits** are unmeasured. Unpacking, long contexts, batching, images and concurrency can exceed the estimate. Size the [KV cache](https://docs.vllm.ai/en/latest/api/vllm/config/cache/) separately. For offload, check host and device memory separately.
- **Parameters** use published model classes in billions. Blank active counts are unspecified. Gemma E2B has 2.3B effective and 5.1B including embeddings. Qwen4 lists backbone, n-gram embeddings and MTP separately.

## Shortlist by available memory

Compare one model at a time with the capacity remaining after the OS, gateway and other services.

| Available | Candidates to test | Estimated budget |
|---|---|---:|
| 8 GiB | Ollama qwen3.5:2b or llama3.1:8b | 5 or 8 GiB |
| 16 GiB | Ollama qwen3.5:9b | 10 GiB |
| 24 GiB | Ollama qwen3.5:27b or upstream Qwen3.5-9B BF16 | 22 or 24 GiB |
| 48 GiB | Ollama qwen3.5:35b | 27 GiB |
| 80 GiB | Upstream Qwen4-35B-A3B-FP8 or gpt-oss-120b | 70 or 75 GiB |

The four default OPC packages total about 9.02 GB before cross-tag deduplication. Defaults are `OLLAMA_MEMORY=5500m` (about 5.37 GiB) and `OLLAMA_MAX_LOADED_MODELS=1`. Downloaded packages need not all reside in memory. The Gemma E2B estimate exceeds the default cap. Verify the actual peak with your runtime and context.

## Local Ollama deployments

Package sizes include configuration and unique layers per tag, including vision projectors. Shared layers can reduce incremental downloads. Formats come from the Ollama model configuration.

| Tag | Params B | Format | Package GB | Package GiB | Budget GiB |
|---|---:|---|---:|---:|---:|
| [qwen3-embedding:0.6b](https://ollama.com/library/qwen3-embedding:0.6b) | 0.6 | Q8_0 | 0.64 | 0.60 | 3 |
| [qwen3:1.7b](https://ollama.com/library/qwen3:1.7b) | 1.7 | Q4_K_M | 1.36 | 1.27 | 4 |
| [qwen3.5:2b](https://ollama.com/library/qwen3.5:2b) | 2 | Q8_0 | 2.68 | 2.50 | 5 |
| [ministral-3:3b](https://ollama.com/library/ministral-3:3b) | 3 | Q4_K_M | 2.95 | 2.75 | 6 |
| [qwen3.5:4b](https://ollama.com/library/qwen3.5:4b) | 4 | Q4_K_M | 3.32 | 3.10 | 6 |
| [gemma4:e2b-it-qat](https://ollama.com/library/gemma4:e2b-it-qat) | 5.1 | Q4_0 | 4.34 | 4.04 | 7 |
| [mistral:7b](https://ollama.com/library/mistral:7b) | 7 | Q4_K_M | 4.37 | 4.07 | 7 |
| [llama3.1:8b](https://ollama.com/library/llama3.1:8b) | 8 | Q4_K_M | 4.92 | 4.58 | 8 |
| [deepseek-r1:8b](https://ollama.com/library/deepseek-r1:8b) | 8 | Q4_K_M | 5.23 | 4.87 | 8 |
| [ministral-3:8b](https://ollama.com/library/ministral-3:8b) | 8 | Q4_K_M | 6.02 | 5.61 | 9 |
| [qwen3.5:9b](https://ollama.com/library/qwen3.5:9b) | 9 | Q4_K_M | 6.55 | 6.10 | 10 |
| [gemma4:e4b](https://ollama.com/library/gemma4:e4b) | 8 | Q4_K_M | 6.58 | 6.13 | 10 |
| [gemma4:12b](https://ollama.com/library/gemma4:12b) | 11.95 | Q4_K_M | 8.02 | 7.47 | 11 |
| [ministral-3:14b](https://ollama.com/library/ministral-3:14b) | 14 | Q4_K_M | 9.08 | 8.46 | 13 |
| [gpt-oss:20b](https://ollama.com/library/gpt-oss:20b) | 21 | MXFP4 | 13.79 | 12.85 | 18 |
| [mistral-small:24b](https://ollama.com/library/mistral-small:24b) | 24 | Q4_K_M | 14.33 | 13.35 | 19 |
| [qwen3.5:27b](https://ollama.com/library/qwen3.5:27b) | 27 | Q4_K_M | 17.48 | 16.28 | 22 |
| [gemma4:26b](https://ollama.com/library/gemma4:26b) | 25.2 | Q4_K_M | 18.73 | 17.44 | 23 |
| [deepseek-r1:32b](https://ollama.com/library/deepseek-r1:32b) | 32 | Q4_K_M | 19.85 | 18.49 | 25 |
| [gemma4:31b](https://ollama.com/library/gemma4:31b) | 30.7 | Q4_K_M | 20.39 | 18.99 | 25 |
| [qwen3.5:35b](https://ollama.com/library/qwen3.5:35b) | 35 | Q4_K_M | 22.07 | 20.55 | 27 |
| [llama3.3:70b](https://ollama.com/library/llama3.3:70b) | 70 | Q4_K_M | 42.52 | 39.60 | 50 |
| [gpt-oss:120b](https://ollama.com/library/gpt-oss:120b) | 117 | MXFP4 | 65.37 | 60.88 | 76 |

## Upstream checkpoints

**Family notes**

- [GLM-5.3-Flash](https://huggingface.co/zai-org/GLM-5.3-Flash) is listed separately from GLM-5. Both FP8 and BF16 Flash checkpoints have 320B parameters with 18B active.
- Kimi K2 covers Instruct, Thinking, K2.5, K2.6 and K2.7 Code. K3 and K3.1 Pro have separate MXFP4 entries.
- Gemma 4 includes E2B, E4B, 12B, 26B A4B and 31B. E4B has 8B including embeddings and 4.5B effective. The 26B A4B entry follows the published 25.2B total and 3.8B active counts.
- Mistral covers Ministral, 7B, Small, Medium and Large. Large 4 counts embeddings and the output layer in its 52B active figure. Check hardware compatibility for NVFP4.

Weights count one root-level `model*.safetensors` set or, if absent, one `consolidated*.safetensors` set. Format indicates primary precision. Licenses differ across open weights. For other, consult the repository terms.

**Clone GiB** adds the snapshot size to unique Git LFS object sizes for a full checkout with a separate cache. Estimates exclude ordinary Git history, temporary files and filesystem overhead. Sparse checkouts, skipped downloads and shared storage change the result.

| Model | Params B | Active B | Format | Shards | Weights GB | Snapshot GB | Clone GiB | Budget GiB | License |
|---|---:|---:|---|---:|---:|---:|---:|---:|---|
| [Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B/tree/97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3) | 0.6 |  | BF16 | 1 | 1.19 | 1.21 | 2.24 | 4 | apache-2.0 |
| [bge-reranker-v2-m3](https://huggingface.co/BAAI/bge-reranker-v2-m3/tree/953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e) | 0.568 |  | FP32 | 1 | 2.27 | 2.29 | 4.27 | 5 | apache-2.0 |
| [Qwen3-1.7B](https://huggingface.co/Qwen/Qwen3-1.7B/tree/70d244cc86ccca08cf5af4e1e306ecf908b1ad5e) | 1.7 |  | BF16 | 2 | 4.06 | 4.08 | 7.59 | 7 | apache-2.0 |
| [Qwen3.5-2B](https://huggingface.co/Qwen/Qwen3.5-2B/tree/15852e8c16360a2fea060d615a32b45270f8a8fc) | 2 |  | BF16 | 1 | 4.55 | 4.57 | 8.51 | 8 | apache-2.0 |
| [Ministral-3-3B-Instruct-2512](https://huggingface.co/mistralai/Ministral-3-3B-Instruct-2512/tree/d07744a1b69c36ce86636d90ac03c7ca710d40d4) | 3 |  | FP8 | 1 | 4.67 | 9.38 | 17.47 | 8 | apache-2.0 |
| [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B/tree/851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a) | 4 |  | BF16 | 2 | 9.32 | 9.34 | 17.39 | 13 | apache-2.0 |
| [gemma-4-E2B-it](https://huggingface.co/google/gemma-4-E2B-it/tree/4adf15748de9e1a0097b6274cee9c15836c41c37) | 5.1 | 2.3 eff. | BF16 | 1 | 10.25 | 10.28 | 19.15 | 14 | apache-2.0 |
| [Ministral-3-8B-Instruct-2512](https://huggingface.co/mistralai/Ministral-3-8B-Instruct-2512/tree/d2ff65a33fc5f72d77a65a2bc366feefd44ca320) | 8 |  | FP8 | 3 | 10.42 | 20.88 | 38.88 | 14 | apache-2.0 |
| [gpt-oss-20b](https://huggingface.co/openai/gpt-oss-20b/tree/6cee5e81ee83917806bbde320786a8fb61efebee) | 21 | 3.6 | MXFP4 | 3 | 13.76 | 41.30 | 76.93 | 18 | apache-2.0 |
| [Mistral-7B-Instruct-v0.3](https://huggingface.co/mistralai/Mistral-7B-Instruct-v0.3/tree/c170c708c41dac9275d15a8fff4eca08d52bab71) | 7 |  | BF16 | 3 | 14.50 | 29.00 | 54.01 | 19 | apache-2.0 |
| [Ministral-3-14B-Instruct-2512](https://huggingface.co/mistralai/Ministral-3-14B-Instruct-2512/tree/d5c22c88d8d86ab6a1eb7a0a804720a111810dee) | 14 |  | FP8 | 4 | 15.73 | 31.49 | 58.65 | 20 | apache-2.0 |
| [gemma-4-E4B-it](https://huggingface.co/google/gemma-4-E4B-it/tree/4ecc2ba63bcac23ba4a767fc87025b1450f84c9c) | 8 | 4.5 eff. | BF16 | 1 | 15.99 | 16.02 | 29.85 | 20 | apache-2.0 |
| [Llama-3.1-8B-Instruct](https://huggingface.co/meta-llama/Llama-3.1-8B-Instruct/tree/0e9e39f249a16976918f6564b8830bc894c89659) | 8 |  | BF16 | 4 | 16.06 | 32.13 | 59.84 | 20 | llama3.1 |
| [DeepSeek-R1-0528-Qwen3-8B](https://huggingface.co/deepseek-ai/DeepSeek-R1-0528-Qwen3-8B/tree/6e8885a6ff5c1dc5201574c8fd700323f23c25fa) | 8 |  | BF16 | 2 | 16.38 | 16.39 | 30.52 | 21 | mit |
| [Qwen3.5-9B](https://huggingface.co/Qwen/Qwen3.5-9B/tree/c202236235762e1c871ad0ccb60c8ee5ba337b9a) | 9 |  | BF16 | 4 | 19.31 | 19.33 | 35.99 | 24 | apache-2.0 |
| [gemma-4-12B-it](https://huggingface.co/google/gemma-4-12B-it/tree/43c9d014b231474fa7212dbb48a762566c2b255d) | 11.95 |  | BF16 | 1 | 23.92 | 23.95 | 44.61 | 29 | apache-2.0 |
| [Mistral-Small-3.2-24B-Instruct-2506](https://huggingface.co/mistralai/Mistral-Small-3.2-24B-Instruct-2506/tree/95a6d26c4bfb886c58daf9d3f7332c857cb27b43) | 24 |  | BF16 | 10 | 48.02 | 96.07 | 178.94 | 56 | apache-2.0 |
| [gemma-4-26B-A4B-it](https://huggingface.co/google/gemma-4-26B-A4B-it/tree/4d7ae4984b7db7de8f8457170b3f1a419ee76d52) | 25.2 | 3.8 | BF16 | 2 | 51.61 | 51.64 | 96.19 | 60 | apache-2.0 |
| [Qwen3.6-27B](https://huggingface.co/Qwen/Qwen3.6-27B/tree/1cda14dd71a3f47115850eb790f416f165da1cb5) | 27 |  | BF16 | 15 | 55.56 | 55.59 | 103.53 | 65 | apache-2.0 |
| [Qwen3.5-27B](https://huggingface.co/Qwen/Qwen3.5-27B/tree/81a287ca484a5e71148f5beb7f367bb5286d70f9) | 27 |  | BF16 | 11 | 55.56 | 55.59 | 103.53 | 65 | apache-2.0 |
| [Qwen4-35B-A3B-FP8](https://huggingface.co/Qwen/Qwen4-35B-A3B-FP8/tree/96ea0a8503cae69ab63ba4710bce595e50d2998e) | 35+20+2 | 3 | FP8 | 33 | 60.17 | 60.20 | 112.12 | 70 | apache-2.0 |
| [gemma-4-31B-it](https://huggingface.co/google/gemma-4-31B-it/tree/842da3794eaa0b77d5f08bae87a17459d91ff475) | 30.7 |  | BF16 | 2 | 62.55 | 62.58 | 116.56 | 72 | apache-2.0 |
| [gpt-oss-120b](https://huggingface.co/openai/gpt-oss-120b/tree/b5c939de8f754692c1647ca79fbf85e8c1e70f8a) | 117 | 5.1 | MXFP4 | 15 | 65.25 | 195.76 | 364.64 | 75 | apache-2.0 |
| [Qwen3.5-35B-A3B](https://huggingface.co/Qwen/Qwen3.5-35B-A3B/tree/2508b2437e382c605eb0fc52b83f5545960f6b4a) | 35 | 3 | BF16 | 14 | 71.90 | 71.93 | 133.96 | 83 | apache-2.0 |
| [Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B/tree/c93e56b88723044caa5fb44d752795e41f7a0cc8) | 35+20+2 | 3 | BF16 | 33 | 113.65 | 113.68 | 211.73 | 130 | apache-2.0 |
| [Mistral-Small-4-119B-2603](https://huggingface.co/mistralai/Mistral-Small-4-119B-2603/tree/7ecb947bde3885a67436a956c76681660eb32456) | 119 | 6.5 | FP8 | 3 | 120.92 | 241.89 | 450.55 | 138 | apache-2.0 |
| [Mistral-Medium-3.5-128B](https://huggingface.co/mistralai/Mistral-Medium-3.5-128B/tree/ff62230e1c990bdf05bbf6efa1c73fefe094ebf4) | 128 |  | FP8 | 3 | 133.61 | 267.25 | 497.79 | 152 | other |
| [Llama-3.3-70B-Instruct](https://huggingface.co/meta-llama/Llama-3.3-70B-Instruct/tree/6f6073b423013f6a7d4d9f39144961bfbfbc386b) | 70 |  | BF16 | 30 | 141.11 | 282.25 | 525.74 | 160 | llama3.3 |
| [Qwen3-Coder-Next](https://huggingface.co/Qwen/Qwen3-Coder-Next/tree/a7fbcb5c0e12d62a448eaa0e260346bf5dcc0feb) | 80 | 3 | BF16 | 40 | 159.36 | 159.38 | 296.84 | 181 | apache-2.0 |
| [DeepSeek-V4-Flash](https://huggingface.co/deepseek-ai/DeepSeek-V4-Flash/tree/60d8d70770c6776ff598c94bb586a859a38244f1) | 284 | 13 | FP4+FP8 | 46 | 159.62 | 159.63 | 297.32 | 181 | mit |
| [GLM-5.3-Flash](https://huggingface.co/zai-org/GLM-5.3-Flash/tree/46a050bec13002ad29ee795c16e61cf4fa3c4a9c) | 320 | 18 | FP8 | 62 | 328.34 | 328.37 | 611.62 | 369 | mit |
| [DeepSeek-V4.1-Flash](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/tree/314113f8a7dadb388215396ba5fbee2c610a04d6) | 552+196 | 8/16 | FP4+FP8 | 48 | 510.30 | 510.31 | 950.52 | 573 | mit |
| [DeepSeek-V4.1-Flash-1214](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1214/tree/1589ebaad349c28fa53ee02584ff0b48c1728522) | 552+196 | 8/16 | FP4+FP8 | 48 | 510.30 | 510.31 | 950.52 | 573 | mit |
| [Kimi-K2-Thinking](https://huggingface.co/moonshotai/Kimi-K2-Thinking/tree/a51ccc050d73dab088bf7b0e2dd9b30ae85a4e55) | 1000 | 32 | INT4 | 62 | 594.23 | 594.26 | 1106.89 | 667 | other |
| [Kimi-K2.5](https://huggingface.co/moonshotai/Kimi-K2.5/tree/94b44e57fb4797fde1c1872bed70aef3c93a07f6) | 1000 | 32 | INT4 | 64 | 595.18 | 595.21 | 1108.66 | 668 | other |
| [Kimi-K2.6](https://huggingface.co/moonshotai/Kimi-K2.6/tree/7eb5002f6aadc958aed6a9177b7ed26bb94011bb) | 1000 | 32 | INT4 | 64 | 595.18 | 595.20 | 1108.66 | 668 | other |
| [Kimi-K2.7-Code](https://huggingface.co/moonshotai/Kimi-K2.7-Code/tree/74797c9c62378b951a1f6fcf5c4631024e9b8bef) | 1000 | 32 | INT4 | 64 | 595.18 | 595.20 | 1108.66 | 668 | other |
| [Mistral-Large-4-1T-A52B-NVFP4](https://huggingface.co/mistralai/Mistral-Large-4-1T-A52B-NVFP4/tree/b8897f6fc5e86fadd6ebd0bddf08fe99591790db) | 1000 | 52 | NVFP4 | 32 | 610.04 | 610.11 | 1136.40 | 684 | other |
| [GLM-5.3-Flash-BF16](https://huggingface.co/zai-org/GLM-5.3-Flash-BF16/tree/f9fed3bbc82291073373d67452e9f25317ef7577) | 320 | 18 | BF16 | 120 | 642.65 | 642.68 | 1197.07 | 721 | mit |
| [Mistral-Large-3-675B-Instruct-2512](https://huggingface.co/mistralai/Mistral-Large-3-675B-Instruct-2512/tree/51330c9da67945183568346369a07be224e5e1b0) | 675 | 41 | FP8 | 272 | 681.50 | 681.54 | 1269.47 | 764 | apache-2.0 |
| [DeepSeek-R1-0528](https://huggingface.co/deepseek-ai/DeepSeek-R1-0528/tree/4236a6af538feda4548eca9ab308586007567f52) | 671 | 37 | FP8 | 163 | 688.59 | 688.60 | 1282.61 | 772 | mit |
| [GLM-5-FP8](https://huggingface.co/zai-org/GLM-5-FP8/tree/4f96cc5eec29dcee5d6ded54f7ffe889438f9516) | 744 | 40 | FP8 | 142 | 756.18 | 756.21 | 1408.55 | 848 | mit |
| [Qwen3.5-397B-A17B](https://huggingface.co/Qwen/Qwen3.5-397B-A17B/tree/8472618112abcbd45acbcdc58436aff4233c23f7) | 397 | 17 | BF16 | 94 | 806.80 | 806.82 | 1502.81 | 904 | apache-2.0 |
| [MiniMax-M3](https://huggingface.co/MiniMaxAI/MiniMax-M3/tree/8f11016727d9e05be3ca12d45ce8ad88ccb2bafe) | 428 | 23 | BF16 | 59 | 854.18 | 854.20 | 1591.05 | 957 | other |
| [DeepSeek-V4-Pro-0813](https://huggingface.co/deepseek-ai/DeepSeek-V4-Pro-0813/tree/72e1d3230f6c080a530b0a1d46f8eb4602340597) | 1600 | 49 | FP4+FP8 | 66 | 892.74 | 892.76 | 1662.89 | 1000 | mit |
| [Kimi-K2-Instruct-0905](https://huggingface.co/moonshotai/Kimi-K2-Instruct-0905/tree/ac6c49f04883bd0a0598b790693a72061c676629) | 1000 | 32 | FP8 | 62 | 1029.19 | 1029.21 | 1917.05 | 1153 | other |
| [Mistral-Large-4-1T-A52B](https://huggingface.co/mistralai/Mistral-Large-4-1T-A52B/tree/6c0166e17ab8a3d504ff1553804abec9fb0993dc) | 1000 | 52 | FP8 | 54 | 1060.55 | 1060.62 | 1975.55 | 1188 | other |
| [GLM-5](https://huggingface.co/zai-org/GLM-5/tree/c183ef8c61faee82855eca1ed9bb3a9a7ce3b0b2) | 744 | 40 | BF16 | 282 | 1507.74 | 1507.76 | 2808.42 | 1688 | mit |
| [Kimi-K3](https://huggingface.co/moonshotai/Kimi-K3/tree/0352df43ab9ad7b90c37b473adbcdda2d4a7a66b) | 2800 | 104 | MXFP4 | 96 | 1560.94 | 1561.00 | 2907.59 | 1747 | other |
| [Kimi-K3.1-Pro](https://huggingface.co/moonshotai/Kimi-K3.1-Pro/tree/c51ef0766d2cef8b78c972f97710245f9866c939) | 2800 | 104 | MXFP4 | 96 | 1561.29 | 1561.36 | 2908.25 | 1747 | other |
| [Qwen3.8-2.4T-A95B-FP8](https://huggingface.co/Qwen/Qwen3.8-2.4T-A95B-FP8/tree/20eb193648df645e73f4572dbf53df50cb4d9fdd) | 2400 | 95 | FP8 | 213 | 2496.10 | 2496.15 | 4649.44 | 2792 | other |

## Verification and deployment

File sizes use siblings.size from [Hugging Face metadata](https://huggingface.co/api/models/deepseek-ai/DeepSeek-V4.1-Flash-1214?blobs=true). We matched 40 checkpoints against shard indexes and checked consecutive shard numbers for three Mistral Large checkpoints. Six single-file models and two gated Llama repositories use public file lists. Ollama sums config and layers by distinct digest from each [manifest](https://registry.ollama.ai/v2/library/qwen3.5/manifests/2b). Tags can move. Check the manifest digest in the CSV.

See the [deployment guide](../deploy/compose/README.md) and [model catalogue](../deploy/compose/models.json). Sum the requirements of simultaneously resident models. OPC defaults to CPU. Check the OLLAMA_MEMORY container limit as well as host RAM. Inclusion does not establish runtime support.
