# Control plane

[L3 acceptance results and screenshots](../docs/evidence/l3/README.md)

Layer 3 manages identities, policy revisions, guardrail configuration, tool and MCP registrations, permissions, and approval workflows. Runtime enforcement belongs to the Trust Engine and the protected execution boundaries.

Add independently deployable API, UI, or worker directories when needed. Each runtime workload runs in a container. Shared interfaces belong in `contracts/`; deployment topology belongs in `deploy/`. The [local ticket service](tasks/README.md) combines management endpoints and an enforced MCP ledger in one container. Run `./llmops/stack.sh l3-check` for the offline scenario.

[Guardrails](guardrails/README.md) contains opt-in LiteLLM credential rules and an Agent- and destination-based policy for customer data. Run `./llmops/stack.sh guardrails-check` for the isolated proxy check.

Run `./llmops/stack.sh kya-check` for database-backed Agent registration, scoped virtual keys and revocation. See the [KYA assessment for 2027](../docs/kya-2027.zh-CN.md).

The [ticket service](tasks/README.md) can optionally check a read-only LiteLLM registry view before executing approved actions. Deleting a bound gateway key stops subsequent ticket operations. Local revocation remains independent.

The optional `invoke_resource` MCP tool forwards explicitly delegated requests through a scoped LiteLLM credential. The [resource policy example](tasks/README.md) binds the owner, Agent, server, tool and exact arguments.

The [delegation workflow](tasks/README.md) supports up to four Agents per chain. Downstream grants are opt-in. The ledger checks ancestor identities and remaining limits on each execution.

[Preview policy changes](../docs/evidence/l3/README.md#policy-preview) to count affected grants and approvals and compare sample delegation requests before publishing.
