# Documentation + architecture always current (owner directive 2026-12-09, reinforced)

EVERY change to infra, pipelines, lanes, services, or operational truth must
update the documentation and architecture artifacts in the same motion —
not as a follow-up. Surfaces of record:
- docs/container-estate-architecture.md + docs/ index
- AGENTS.md (operational truths, lanes, gotchas)
- serena memories (.serena/memories/) — orchestration + estate facts
- Nextcloud mirror syncs automatically via sync-nextcloud-docs (6h) once merged
A change that lands without its docs is INCOMPLETE work. When retiring,
resurrecting, or re-routing anything (e.g. the linkedin-browser-sidecar
resurrection 2026-12-09 via sidecar-standalone.yml), the architecture ledger
must reflect it before the task is reported done.
