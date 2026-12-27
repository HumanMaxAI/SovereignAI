# LLMOps

Layers 1 and 2 provide the shared model-serving foundation.

- `inference/vllm/`: enterprise inference integration.
- `inference/ollama/`: individual and OPC inference integration.
- `routing/litellm/`: unified model access and routing integration.

The Compose implementation runs LiteLLM with a shared CPU Ollama server for OPC or a dedicated NVIDIA GPU vLLM worker per enterprise model. See the [model catalogue](../deploy/compose/README.md#model-catalogue). Inference, LiteLLM, Redis and supporting services use digest-pinned official public images by default (anonymous pulls, no registry login) and strongly recommended Docker Hardened Images when `SOVEREIGNAI_IMAGES=dhi`. Redis coordinates gateway rate limits. PostgreSQL uses the pinned Docker Official Image in both sets. PostgreSQL provides persistent gateway state; separate one-shot containers initialize the application role and migrate the schema.

Start with the [deployment guide](../deploy/compose/README.md). `stack.sh` assembles the Compose files; it runs no host inference process. `scripts/smoke.py` runs inside the gateway container to check authentication, routing, and a real model completion.

Deployment topology belongs in `deploy/`; image selection follows [the image inventory](../deploy/compose/IMAGES.md).

See [operator commands and CI](../docs/llmops-operations.md) for `doctor`, `smoke`, private database backups, restore rehearsals, and independent project names.
