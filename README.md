# SovereignAI

English | [简体中文](README.zh-CN.md)

[Model deployment index](docs/model-resources.md) · [Parameters, file sizes and memory estimates (CSV)](docs/model-resources.csv)

[L3 management console · React + TypeScript](control-plane/console/README.md)

[L3 local delegation, MCP approvals and audit (中文)](control-plane/tasks/README.md) · `./llmops/stack.sh l3-check`

[L3 verification screenshots · chat masking, KYA and Langfuse](docs/evidence/l3/README.md)

## What is sovereign AI?

Sovereign AI means you can decide where your data is processed, which models you use, and who has access. It also means you can change models or move workloads when your needs change.

**Countries, enterprises, one-person companies (OPCs), and individuals all need this control. Each can start with the equipment and tasks they already manage.** SovereignAI is an open-source stack for running, managing, and evaluating AI models on your own hardware.

## Why does it matter?

If you use AI to organize personal notes, you should be able to decide what leaves your computer. If you run a one-person business, you may need to keep working with client documents during a service outage. If several teams share a model, you need to know who has access, how much they use, and whether another model could do the job.

Making these choices early gives you more room to adapt as your needs change.

## How can you get started?

Run `./llmops/stack.sh` for the [OPC startup menu](deploy/compose/README.md#opc-startup-menu).
All three presets use [one Compose file](deploy/compose/compose.yaml) and share the same multi-model gateway.

| Preset | Services | Start |
| --- | --- | --- |
| Minimal | Ollama, LiteLLM, PostgreSQL and Redis | `./llmops/stack.sh opc minimal` |
| Standard | Minimal plus MCP and the [test agent](apps/mcp-check/README.md) | `./llmops/stack.sh opc standard` |
| Advanced | Standard plus Langfuse | `./llmops/stack.sh opc advanced` |

The launcher creates the local `deploy/compose/.env` on first startup. Standard and Advanced provision a project-specific agent key. Only Advanced loads `.env.langfuse` among the presets. Lens uses a separate optional `.env.lens`. Keep these files private and back them up with the database. The enterprise vLLM override requires Docker Compose 2.24.4 or later.

Default installations pull each project's official public images, pinned by version and multi-platform digest, so no container registry login is needed. **Docker Hardened Images (DHI) are strongly recommended**, especially for production: run `docker login dhi.io` and set `SOVEREIGNAI_IMAGES=dhi` (or record it in the environment file). The option applies to every launcher entry. Default startup prints one non-blocking reminder with the switch method. Existing installations without a recorded choice keep using DHI rather than silently changing images, and data volumes are never removed or migrated automatically. See [Container images](deploy/compose/README.md#container-images) and the [image inventory](deploy/compose/IMAGES.md) for runtime differences and volume-switching limits.

1. **Run one task locally.** Individuals and small teams can start with the [OPC deployment](deploy/compose/README.md) and choose a model that fits their available memory. Once the images and model weights are downloaded, disconnect from the internet and try summarizing a note locally.
2. **Manage access and usage.** Connect models through LiteLLM, issue separate keys for applications or teams, set rate limits, and review usage records.
3. **Test whether you can switch models.** Compare answers on the same tasks, then use [local benchmarks](docs/llmops-benchmark.md) and [evaluation reports](evaluation/README.md) to decide which model fits your hardware and workload.

## Project status

[Architecture diagrams](docs/architecture.md#current-compose-deployment) · [Moonshot dataset catalog](evaluation/moonshot/README.md#dataset-catalog)

LLMOps Compose files are implemented for Ollama + LiteLLM and vLLM + LiteLLM. The OPC CPU profile passed live inference checks, including restart without inference provisioning egress. The vLLM profile still needs NVIDIA target-hardware validation. The [MCP test agent](apps/mcp-check/README.md) exercises identity, tool permissions and tracing through LiteLLM. Full orchestration, runtime trust enforcement and Kubernetes deployment remain planned. See [Lens evaluation export](evaluation/lens/README.md) for optional local evaluation tracking.

**Existing PostgreSQL 18 installations** must [migrate to PostgreSQL 19](docs/postgresql-19.md) before startup.

Start with the [LLMOps deployment guide](deploy/compose/README.md).

Both profiles use Redis for shared rate-limit counters and gateway coordination. Response caching defaults on for OPC and off for enterprise. See [local benchmarks and cache controls](docs/llmops-benchmark.md). Existing installations should run `./llmops/stack.sh init-db` to add the Redis password after updating the checkout.

Both LLMOps profiles include PostgreSQL for LiteLLM virtual keys, user/team state, and usage records. Database initialization and schema migration run as separate container jobs; the database has no published host port.

Run `./llmops/stack.sh opc benchmark` against a running OPC stack to test all models sequentially, under concurrency and with repeated requests.

## Model evaluation

Use `./llmops/stack.sh opc eval --export` to export a key-free [AI Verify Moonshot endpoint](evaluation/moonshot/README.md). Run `./llmops/stack.sh opc eval` for one connector check through LiteLLM. No evaluation suite runs automatically.

See [evaluation reports and history](evaluation/README.md) for input, output and total tokens, cache hits and local HTML reports.

## Architecture

| Layer | Module | Responsibility |
| --- | --- | --- |
| 1. Inference | `llmops/inference/` | vLLM for enterprise; Ollama for individuals and OPCs |
| 2. Model routing | `llmops/routing/` | LiteLLM for unified model access and routing |
| 3. Control plane | `control-plane/` | Manage guardrails, identities, policies, tools, and MCP access |
| 4. Agent orchestration | `orchestration/` | Coordinate agents, workflows, state, and execution |
| 5. Trust Engine | `trust-engine/` | Validate agent actions at runtime and produce decision evidence |
| 6. Agentic applications | `apps/` | Deliver business applications using the shared stack |

Layer numbers describe capabilities. The Trust Engine participates throughout execution rather than running only after orchestration.

## Repository structure

```text
SovereignAI/
├── llmops/                      # Layers 1 and 2
│   ├── inference/
│   │   ├── vllm/                # Enterprise inference integration
│   │   └── ollama/              # Individual / OPC inference integration
│   └── routing/
│       └── litellm/             # Routing integration
├── control-plane/               # Layer 3: policy and access management
├── orchestration/               # Layer 4: agent execution and workflows
├── trust-engine/                # Layer 5: runtime validation and enforcement
├── apps/                        # Layer 6: deployable agentic applications
├── contracts/                   # Versioned interfaces between modules
├── deploy/
│   ├── compose/                 # OPC and enterprise-host LLMOps deployments
│   └── kubernetes/              # Planned enterprise multi-host deployment
├── images/                      # Shared container image policy
├── tests/                       # Cross-module integration and acceptance tests
└── docs/
    └── architecture.md          # Boundaries, layout conventions, and decisions
```

LLMOps includes deployment configuration, an initialization/Compose helper, and an in-container acceptance probe. Other layers currently document their intended roles.

## Deployment principles

- Every runnable component is a container workload, including inference, agents, tools, bundled MCP servers, supporting data services, and observability services.
- OPC and enterprise-host LLMOps profiles both use Docker Compose. Kubernetes is planned for enterprise multi-host deployments.
- The complete OPC runtime fits on one local machine with sufficient RAM, storage, and accelerator capacity for the selected models. Required platform services run locally; external tools and model providers are optional integrations.
- Enterprise deployments separate application access, management, agent execution, tools/MCP, model serving, and data services into network segments with explicit access rules.
- Strongly prefer Docker Hardened Images (DHI) for compatible application bases and supporting services. The default deployment uses pinned official public images so new users can install without any registry login; switch to DHI with `SOVEREIGNAI_IMAGES=dhi`. Record compatibility exceptions, including GPU runtime needs.
- Keep model weights and durable runtime data in volumes or external storage; inject secrets at runtime.
- Integrate upstream vLLM, Ollama, and LiteLLM through configuration and adapters rather than vendoring their source.

Containerization is a deployment baseline. Data location, operator access, network egress, model provenance, and legal requirements still determine the sovereignty of an installation.

See [architecture](docs/architecture.md), [deployment layout](deploy/README.md), and [image policy](images/README.md).

### Evaluation reports

Open `reports/summary/<project>/<profile>/index.en.html` for the English report index. Each run includes English and Chinese HTML pages and a JSON record. The optional [Moonshot CyberSecEval sample](evaluation/moonshot/README.md) checks four prompts for target-word disclosure and reports per-case verdicts and token usage.

## License

SovereignAI is licensed under the [Apache License 2.0](LICENSE). This covers the code and documentation in this repository. Container images, models and datasets that it downloads or references keep their own licenses; for example, the MinIO image used by the optional Langfuse profile is AGPL-3.0. Check those terms before you redistribute them or offer them as a service.
