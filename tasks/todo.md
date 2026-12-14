# LLMOps operations increment

Scope: improve the existing Compose LLMOps assembly. Keep image digests and model routes unchanged; do not implement Agent layers or Kubernetes in this increment.

- [x] Add isolated project names and a read-only `doctor` command. Validate both Compose profiles, reject invalid names, and report unavailable Docker engines without revealing rendered credentials.
- [x] Add database backup and restore rehearsal commands. Backups must be private, verified custom-format archives, and never overwrite an existing path. Restore rehearsals must use a new temporary database and clean it up on success or failure without restoring into the live database.
- [x] Add PR/main CI for the complete unit/Compose suite and shell syntax. Add an explicit manual integration workflow using DHI registry secrets; untrusted PR jobs must not receive those secrets.
- [x] Document commands and limits; run a real isolated PostgreSQL migration, backup, and restore rehearsal. Run the complete checks, review the diff, and commit the completed increment.

Validation: focused failing tests before behavior changes; full unittest suite and shell syntax checks after implementation; live database backup/restore on an isolated project; inspect workflow configuration and use pinned official actions. GPU serving and production disaster recovery remain separate acceptance work.

Live evidence (2026-12-14): Docker Engine 29.10.1 and Compose 5.8.1 on linux/arm64. A fresh isolated project initialized its application role and LiteLLM schema, produced a mode-0600 custom-format backup, restored it through the operator helper, and left zero rehearsal databases. A regression test reproduces and guards the OS descriptor offset when a checked archive is handed to a child process.
