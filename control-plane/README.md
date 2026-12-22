# Control plane

Layer 3 manages identities, policy revisions, guardrail configuration, tool and MCP registrations, permissions, and approval workflows. Runtime enforcement belongs to the Trust Engine and the protected execution boundaries.

Add independently deployable API, UI, or worker directories when needed. Each runtime workload runs in a container. Shared interfaces belong in `contracts/`; deployment topology belongs in `deploy/`. The [local ticket service](tasks/README.md) combines management endpoints and an enforced MCP ledger in one container. Run `./llmops/stack.sh l3-check` for the offline scenario.

[Guardrails](guardrails/README.md) contains opt-in LiteLLM credential rules and an Agent- and destination-based policy for customer data. Run `./llmops/stack.sh guardrails-check` for the isolated proxy check.

Run `./llmops/stack.sh kya-check` for database-backed Agent registration, scoped virtual keys and revocation. See the [KYA assessment for 2027](../docs/kya-2027.zh-CN.md).
