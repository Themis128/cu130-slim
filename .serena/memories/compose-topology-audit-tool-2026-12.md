# compose_topology_audit.py — wrong-project runtime detector (PR #3384)

Tool in `social-stack-ops` skill (`.devin` + `.cursor` mirrors): `scripts/compose_topology_audit.py`. Exit 1 on FAIL.

## What it catches
The 2026-12-10 incident class: running `docker compose up <svc>` from the repo root creates runtime containers under project `cu130-slim`/`dev` instead of `socialauto-standalone` — a second celery-beat was dispatching all ~145 beat schedules in parallel with the real one.

## Rules
- FAIL: critical service (celery-beat, social-api, social-worker-*, n8n, n8n-task-runner) running under any project != `socialauto-standalone`, OR same critical service in 2+ projects (duplicate dispatch).
- WARN: other runtime services outside standalone — usually INTENTIONAL dev-profile duplicates.
- Runtime service list read live from `deploy/socialauto-standalone/docker-compose.yml` (27 services); zero-dep python3, yaml optional with naive-parse fallback.

## Topology facts learned
- Repo-root compose gates its runtime definitions behind `profiles: ["dev"]` — but `docker compose up <svc>` BYPASSES profiles when the service is named explicitly. That's exactly how dev-celery-beat got created.
- Intentional dev duplicates currently live: dev-postgres, dev-linkedin-browser-sidecar, dev-social-api-gateway, dev-social-media-comfyui-gpu (all `container_name: dev-*` in root compose).
- Live verdict 2026-12-10: PASS with 4 expected WARNs.
- Run after: any repo-root compose command, compose-healer storms, or when beat/workers misbehave mysteriously (double dispatch symptoms).

## Workflow lesson (cost me twice today)
The shared `/home/tbaltzakis/cu130-slim` checkout auto-syncs to origin/master and REVERTS uncommitted work without warning — scripts + SKILL.md edits written there were wiped mid-session. ALWAYS do repo work in a `git worktree` off `origin/master` (`git worktree add /tmp/x origin/master --detach`), commit+push from there, then remove. Never trust the main checkout to hold uncommitted changes.
