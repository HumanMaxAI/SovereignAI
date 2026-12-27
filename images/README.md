# Container image policy

Docker Hardened Images (DHI) are strongly recommended wherever compatible, for both first-party workload bases and supporting services, especially for production and internet-connected hosts. The default deployment uses each project's official public images so a new installation can start without any registry login. `SOVEREIGNAI_IMAGES=dhi` switches the entire stack to DHI after `docker login dhi.io`.

## Selection rules

1. Verify the required runtime, libraries, architecture, and accelerator support against an actual image before choosing it. DHI is a recommendation, not a claim that official images are known-insecure or that DHI has no vulnerabilities; check current manifests, provenance and scan results.
2. Default to pinned official public images from each upstream project when login-free installation is required. Do not use floating `latest` tags or third-party converted images. Pin a version tag and a multi-platform OCI index digest covering linux/amd64 and linux/arm64; if a project cannot meet this (for example MinIO's rolling-only tags), record the reason and refresh policy in the deployment image inventory.
3. Offer DHI as an explicit option (`SOVEREIGNAI_IMAGES=dhi`) with an authenticated-pull check. Keep the same non-root, capability-drop, no-new-privileges, read-only and network-isolation controls in both sets; adapt UID and runtime paths explicitly instead of silently relaxing them. Record any official image that cannot preserve a control.
4. Existing installations must not silently change images: when an environment file has no recorded image selection, keep the previous DHI set and tell the operator how to record or switch it. Never rewrite or delete existing data volumes; document UID and cache-path incompatibilities that block direct switching.
5. Use multi-stage builds for first-party images. Keep build tools in a compatible development stage and use a minimal runtime image. Account for runtime variants without a shell or package manager. Select base images through the same official/DHI option.
6. Pin deployed images and build bases to verified immutable digests. Update them through reviewed changes rather than using floating tags.
7. Where no suitable DHI exists, use a verified upstream image and record the reason, provenance, digest, supported architecture, and update approach in the deployment image inventory. GPU compatibility is a valid exception when demonstrated.
8. Generate an SBOM and scan the completed workload image; the base image alone does not cover added dependencies. Verify available signatures and attestations before promotion.
9. Keep secrets, weights, and durable runtime data outside images. Supply registry credentials through deployment secrets or the operator's credential store.

Shared Dockerfile fragments may be added here only when there is a real reuse need. Service Dockerfiles belong beside the services they build. Current LLMOps selections, runtime contracts, multi-platform digests, switching rules and volume compatibility are recorded in the [deployment inventory](../deploy/compose/IMAGES.md) and its lock file. The optional Moonshot connector uses a dedicated [Dockerfile](../evaluation/moonshot/Dockerfile).

## Registry access

Docker's documentation requires authentication to pull community DHI images from `dhi.io`; Kubernetes installations using DHI need appropriate image pull credentials. The default official public images pull anonymously from Docker Hub, so installing and running the default stack needs no registry login. DHI remains the recommended production choice after `docker login dhi.io` (or an equivalent credential setup); restricted installations should use an approved internal mirror and preserve artifact provenance.

The two sets differ in base distribution, default users, Python/binary paths and cache directories. The deployment inventory records each component's UID, paths, data-volume compatibility and the explicit adjustments used when an official image's defaults differ from its DHI counterpart.

Sources: [Use a Docker Hardened Image](https://docs.docker.com/dhi/how-to/use/) and [DHI catalog](https://hub.docker.com/hardened-images/catalog).
