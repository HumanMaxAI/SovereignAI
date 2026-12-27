# Ollama integration

Layer 1 inference workload for OPCs, implemented in [the OPC Compose file](../../../deploy/compose/compose.yaml). It runs alongside LiteLLM on one local machine without publishing its API port.

Uses a digest-pinned CPU image: `docker.io/ollama/ollama:0.40.13` by default (anonymous pull) or `dhi.io/ollama:0.40.13-debian13` when `SOVEREIGNAI_IMAGES=dhi` (requires `docker login dhi.io`; DHI is strongly recommended). Persist `/home/ollama`, including downloaded models and registry keys. Both modes run as UID/GID 65532; the official image has no `/home/ollama` directory, so the launcher creates the named volume and assigns it to 65532 before starting the non-root container. Health checks and provisioning use the bundled `/usr/bin/ollama` binary without requiring a shell or curl. See the [deployment guide](../../../deploy/compose/README.md). Mac GPU acceleration is not provided by this Linux container profile.
