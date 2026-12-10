# LinkedIn sidecar topology + image state (verified 2026-12-10 evening)

## Traffic topology — which container the lanes actually hit

- Batch/worker traffic runs inside social-worker on the `cu130-backend` network. `linkedin-browser-sidecar` DNS-resolves to 172.18.0.5 = **dev-linkedin-browser-sidecar** (the cu130-slim compose `dev`-profile copy). THIS is the live lane for connections/newsletter nurture batches.
- The bare `linkedin-browser-sidecar` container belongs to `deploy/socialauto-standalone` (separate compose project/network `socialauto-standalone_default`) — a recovery/remote-node lane. It is invisible to cu130-network DNS and does NOT serve batch traffic on this host. It was found exited(0); no action needed — it's not the live path.
- Sidecar images are NOT published to GHCR — built locally on each host. Image tag: `cu130-slim-linkedin-browser-sidecar:latest`.

## Fix persistence chain (all verified green 2026-12-10)

- master has the ctx-destroyed fix: PR #3505 merged 19:29 UTC (+ PR #3496 nurture-lane resilience merged).
- Running dev container: `_withCtxRetry` present (hot-deployed copy).
- Freshly rebuilt image `cu130-slim-linkedin-browser-sidecar:latest`: fix baked in — recreation-safe. Rebuild lane: `docker build -t cu130-slim-linkedin-browser-sidecar:latest ./linkedin-browser-sidecar` from repo root (deploy-lock protocol).

## Open watch item: identity API 403 / navigation stalls

- Dry-run probes post-restart: first run reached `_resolveMember` and got `identity API 403` (proper JSON error — proves phased-evaluate path works, no ctx-destroyed). Later probes TIMED OUT in navigation (socket hang up, health stays green, zero error logs).
- Likely environmental: dev sidecar egresses via phone microsocks — if the phone proxy flaps, page.goto stalls indefinitely. NOT a code regression signature.
- Verification gate: tomorrow's 08:45/12:45/16:45 connections-nurture batches. Green = sends land. If `identity API 403` recurs in batch logs → session-refresh lane needed (separate issue). If timeouts recur → check phone microsocks egress first.

## Process note

Composing `docker compose up` for the sidecar from repo root BYPASSES the dev profile gate and steals the prod container_name — documented hazard in docker-compose.yml comments (2026-12-09 incident). Never `compose up -d linkedin-browser-sidecar` unprofiled.
