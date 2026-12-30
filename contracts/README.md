# Shared contracts

This directory will hold versioned schemas for cross-module interfaces: action proposals, validation decisions, policy revisions, approval records, and execution evidence.

Define producer and consumer expectations before implementing an interface. Contracts must bind approvals and decisions to the specific action and policy revision. Include correlation and action identifiers so evidence and retries can be reconciled.

Contracts are build artifacts, not standalone runtime services. The local [ticket workflow v1](../control-plane/tasks/README.md) uses POST JSON for management and MCP Streamable HTTP for tools. The task ID correlates authenticated principals, tenant, resource, validity and policy revision. The action ID references a fixed refund amount and task. Approval and execution accept the reference without mutable payment parameters. The audit sequence orders decisions in this instance.

For ticket API v1, `/v1/subdelegate` takes a parent task and returns a new task bound to the recipient. Policy and task `delegates` lists default to empty. Audit and approval rows include `parent_task` and `root_task`. See [delegation semantics](../control-plane/tasks/README.md).

Administrators can compare a candidate policy with the active revision at `POST /v1/preview`. Pass its `base_revision` as `expected_revision` to `POST /v1/publish` for an atomic version check. A stale revision returns HTTP 409. Simulations evaluate static policy only.
