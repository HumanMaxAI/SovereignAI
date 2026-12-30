# Stack validation

Module tests belong beside their implementation. This directory is reserved for cross-module contract, integration, and end-to-end acceptance tests executed against container workloads.

Run LLMOps checks with `python3 -m unittest discover -s tests -p 'test_llmops*.py' -v`. They cover rendered Compose contracts, image-set selection and legacy-environment switching, runtime path adaptation, credential initialization/upgrade, database isolation and migration startup gates, backend routing, opt-in provisioning egress, virtual-key cleanup, and acceptance-probe behavior using local HTTP fixtures. They require the Compose CLI but no running Docker daemon.

The [deployment guide](../deploy/compose/README.md) provides live, in-container acceptance commands to verify gateway authentication and actual inference on the target hardware. Future upper-layer coverage should exercise governed tool/MCP execution, allow/approval/deny outcomes, bypass prevention, and correlated decision evidence.

`test_l3_stack.py`, `test_l3_slow_connections.py` and `test_l3_floods.py` start real L3 containers with their own volumes and ports, and remove them. They need a running Docker daemon and the locked images: without Docker they are skipped locally and fail when `CI` is set. `SOVEREIGNAI_IMAGES=dhi` runs them on the DHI set. Run `test_l3_floods.py` on an otherwise idle machine, because it measures latency.

Operations tests also cover private/no-overwrite backup publication, failed export cleanup, restoration into temporary databases, and failure cleanup. PR CI runs the same suite without registry secrets. An explicit manual workflow provides full DHI container acceptance; see [operations](../docs/llmops-operations.md).
