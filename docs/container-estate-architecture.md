# Container Estate Architecture (2026-12-09)

The production estate is a **fixed-size, memory-governed, health-monitored** container
fleet on the OFFICE Windows 11 + WSL2 host. Owner rule: **no new containers unless the
owner explicitly approves** — capabilities must fit inside existing services.

## Governance model

- Every service carries `mem_limit` in compose, sized from measured live usage. A leak
  OOM-recycles the container (self-healing via `restart: unless-stopped`) instead of
  draining the 12GB WSL VM. Never strip `mem_limit` lines when editing compose files.
- Every long-running service carries a healthcheck — process-alive floor (`pgrep`) for
  workers/beat/sidecars, HTTP probes for frontend/api/metrics/comfyui. A wedged worker
  is now visible to docker + autoheal.
- The ops control-plane registry (`ops_services` table) must mirror live reality 1:1.
  Ghost rows (enabled entries for dead containers) are resurrection fuel — 216 were
  disabled 2026-12-09. Re-audit after any mass recreate.
- The WSL checkout at `/home/tbaltzakis/cu130-slim` auto-syncs to origin/master —
  manual edits to compose files on the host are REVERTED. All durable config must land
  in master; the sync loop is the propagation lane.

## Memory caps (measured-usage-sized)

| Service | Cap | Role |
|---|---|---|
| social-api | 1g | FastAPI backend, 560 routes |
| social-worker-publishing/media-fast/default/meta/reports | 768m | Celery lane workers |
| social-worker-media | 1g | GPU media worker |
| social-worker-messenger | 512m | Messenger lane worker |
| celery-beat | 256m | Scheduler (19+ tasks/10min) |
| social-postgres | 512m | Platform DB |
| redis | 256m | Queue + cache |
| social-frontend | 512m | Next.js UI |
| social-api-gateway | 128m | Ingress nginx |
| facebook-browser-sidecar | 1536m | Meta browser automation |
| tiktok-browser-sidecar | 768m | TikTok browser automation |
| messenger-sidecar | 512m | Meta webhook sidecar |
| browser-novnc(-adhoc) | 1g | Shared browser bridge :9223 |
| social-media-comfyui-gpu | 4g | FLUX media generation |
| n8n / n8n-task-runner | 768m / 512m | Workflow automation |
| flower | 256m | Celery dashboard |
| social-metrics / n8n-metrics | 256m / 128m | Prometheus exporters |
| instagram-private-api | 384m | instagrapi lane (idle-slept) |
| promtail / docker-socket-proxy / autoheal | 128m | Log shipper / control plane / healer |
| stack-watchers / compose-healer | 256m | Drift watchers / converge healer |

## Pipelines: containers → k3s/omv (verified live 2026-12-09)

| Pipeline | Endpoint | State | Notes |
|---|---|---|---|
| Log shipping | `192.168.1.200:30100` (Loki) | **LIVE** | promtail docker-discovery + api/worker direct push; labels flowing |
| Metrics scrape | k3s Prometheus ← social-metrics/n8n-metrics | LIVE | exporters capped 256m/128m |
| Transactional mail | `192.168.1.130:587` (omv postfix) | **LIVE** | STARTTLS, LAN-mapped via extra_hosts |
| k3s control plane | `192.168.1.200:6443` | LIVE | inventory/ops MCP lane |
| EspoCRM | k3s `:30080` | LIVE 200 | funnel write-back target |
| OTEL traces | `192.168.1.200:4318` (Tempo) | DORMANT | `OTEL_ENABLED=false` by default; endpoint dead but config inert — enable only after deploying a collector on k3s |

## Inventory classes (what may exist and why)

- **Compose-managed estate** — the fixed fleet above (socialauto-standalone project + root infra).
- **Docker MCP toolkit servers** — random-named containers (`<adj>_<noun>`) spawned on demand by the DD MCP gateway; they belong to the operator's toolbox and respawn when called. Not junk — do not mass-delete.
- **CI-runner containers** — hash-prefixed (`<hex>_<name>`) redis/postgres on `github_network_*`; owned by live CI jobs. Never touch while CI runs.
- **buildx builders** — image-build infrastructure, recreated automatically per build wave.
- **Retired**: ollama (2026-12-09 — zero models, DMR is the serving layer via dmr-lan-proxy:11434).
- **Resurrected**: linkedin-browser-sidecar (2026-12-09) — the retirement premise was wrong:
  newsletter issues carrying media attachments REQUIRE the sidecar; the bridge fallback refuses
  media (`LinkedInNewsletterBridgeError: newsletter media attachments need the dedicated LinkedIn
  sidecar`). Runs outside the compose projects via `sidecar-standalone.yml` (host-only overlay,
  not committed — the checkout auto-sync would not revert it, but master carries the service in
  the `dev` profile at docker-compose.yml ~line 2123 as the durable definition). Persistent
  chrome profile on the preserved `linkedin_browser_data` volume — session survives
  retire/resurrect cycles. caps: 2048m / 1.0 cpu.

## Sidecar circuit forensics (2026-12-09 incident)

Reading `chrome-error://chromewebdata/` pages correctly — the error text is IN
the DOM (`document.body.innerText` via `/debug/eval`, zero navigation, zero
circuit risk):
- "HTTP ERROR 429" = REAL LinkedIn-side throttle of the session fingerprint —
  respect the cooldown fully; every probe re-trips and extends it. wget/curl
  inside the same container can still return rc=0 because they carry no
  session cookies — a clean wget does NOT disprove a real 429.
- DNS/connection error text = container/engine networking failure — check the
  docker engine first (wedged-engine nights produce exactly this).
- The sidecar's own stdout carries only startup lines; runtime truth lives in
  `/health` fields + the error-page DOM. `page_ok:true` can be stale — trust
  the DOM text over the flag.
- POST /session/clear-rate-limit is legitimate ONLY after the throttle's cause
  is verified gone — clearing while LinkedIn still 429s burns a fresh trip.

## Nextcloud Talk surface (2026-12-09)

- Serena owns ALL Talk infrastructure: HPB signaling (`signal.cloudless.gr`, v2.1.1),
  STUN chain (nextcloud+cloudflare, RFC5389-verified), notify-push, spreed config, the
  omv docker services. Standing gap: no external TURN — symmetric-NAT media fails until
  ISP public IPv4.
- The **talk-bridge is IN-PROCESS** (never a container): `app/services/talk_bridge.py` +
  beat tasks (`talk-bridge-sync`/`talk-call-ingest`/`talk-meeting-notes`) inside the
  existing workers — mirrors FB/IG/LinkedIn DM threads into per-contact Talk rooms.
  Enabled 2026-12-09 via `TALK_BRIDGE_ENABLED=true` in the standalone .env — the
  November deployment had every piece provisioned except the flag (defaults false).
  IntraVox (omv Nextcloud) is the company intranet; Talk is its comms layer.
- Env changes in the standalone project REQUIRE `docker compose up -d` recreate —
  `docker restart` reuses create-time env and silently ignores .env edits.

## Disk governance (2026-12-09 incident + fix)

- The docker vhdx growth on the C: drive is the Docker Desktop crash-loop root cause class:
  vhdx grew 132→142GB in hours on a 96%-full drive; backend dies under disk pressure while the
  WSL VM + containers survive (fast pipe recoveries). Owner directive: **C: under 70% always**.
- Volume orphan accumulation is the growth engine: container recreate waves leak anonymous
  volumes (176 volumes/41GB measured, 26GB orphaned). The safe prune lane deletes ONLY
  hex-anonymous + dead buildx `_state` volumes — NEVER named ones blindly: orphaned session
  volumes (`*_browser_data`, `*_browser_profile*`) carry live login sessions (the linkedin
  resurrection depended on exactly this), `docker-model-runner-models` is DMR's model store
  though invisible to container mount audits, `*_social_*`/`*_redis_*` superseded copies need
  review before deletion.
- `WSL-Sparse-Nightly` (04:00) reclaims vhdx slack — it must run AFTER prune passes to
  materialize host-level savings. Never sparse-convert the vhdx manually.

## Failure modes that are now impossible-by-design

- Memory-drain cascade: uncapped leak eating the WSL VM → capped, self-recycling.
- Invisible wedged worker: no healthcheck → process-alive + HTTP probes everywhere.
- Phantom resurrection: ghost registry rows recreating dead containers → registry audited 1:1.
- Config revert whack-a-mole: host-file edits silently overwritten → master is the only edit surface.
