# WSL stack runtime topology + 2026-12-11 cleanup (verified)

## Dual checkout topology
- `~/cu130-slim` = dev/master checkout (27 GB incl. 23 GB `storage-models/` ComfyUI weights)
- `~/cu130-slim-deploy` = thin DEPLOY checkout (79 MB, detached HEAD). The running stack's compose working_dir is `cu130-slim-deploy/deploy/socialauto-standalone` — relative bind mounts resolve against DEPLOY, not the dev repo. Runtime sed-fixes to the deploy checkout's compose do NOT survive refresh — always fix the tracked copy in the repo too.
- `deploy/storage-models` is a symlink -> `../../cu130-slim/storage-models` (comfyui model-mount heal).
- Agent worktrees: `~/cu130-slim-wt-*`, `~/worktrees/`.

## Engine placement (who runs what)
- Containers + dockerd run in the `docker-desktop` WSL2 distro (utility VM), NOT inside Ubuntu-24.04. Ubuntu is the data plane (checkout + bind sources + devin-server + GH runners) and CLI view via dd-user-distro-proxy. DD on Win11 is the manager only. GPU reaches containers via WSL2 paravirtualized NVIDIA (/dev/dxg).

## stack-ops sleep-manager — intentional exits, NOT crashes (verified 2026-12-11)
- `stack-ops` container deliberately `docker stop`s idle services to keep RAM/VRAM headroom on the 12 GB VM: log lines `[stack-ops] slept <svc>` / `waking <svc> (was stopped)`. Observed slept: metabase, portainer, flower, airbyte-mcp-server, env-manager-backend, tiktok/linkedin-browser-sidecar (engagement lanes sleep outside their windows). It also WAKES stopped services on demand (woke comfyui 14:35). Fleet "up" count legitimately oscillates 55–59. Clean SIGTERM (exit 0/143). Do NOT "recover" slept containers en masse — check `docker logs stack-ops | grep slept` before treating any Exited as a casualty.

## GPU estate (RTX 3070, 8 GB) — what is actually bound
- `social-media-comfyui-gpu`: ONLY live container with a `driver: nvidia` device reservation (standalone compose ~line 648). Hard host-bound.
- `local-diffusers`: dormant compose profile in root docker-compose.yml (`runtime: nvidia`, LOAD_ON_STARTUP=false) — not running; when started, this host only.
- **DMR (Docker Model Runner)**: DD-native (NOT a docker ps container). 8 models ~9 GB (gemma3:4b, qwen3-4b/8b, qwen3-embedding-0.6b, llama3.2, nomic-embed, smollm2/3). Manage ONLY via Windows-side `docker.exe model ...`. Reachable from containers via `dmr-lan-proxy:12436` (plain TCP forwarder -> host.docker.internal:12435; joined to `cu130-backend` via compose networks:[backend] — committed; also published host :12436). Verified: n8n fetches /v1/models (8 models) through it.
- **ollama RETIRED + REMOVED 2026-12-11**: was CPU-only the whole time; zero API traffic ever. `docker rm -f` — because social-stack-watchdog auto-restarts any Exited compose-labeled container, `docker stop` is NOT a durable retire. `OLLAMA_*` env stripped from all 4 live .env files; `N8N_INSTANCE_AI_MODEL_URL=http://dmr-lan-proxy:12436/v1` (n8n recreated, verified). Fallback chain: CF → Groq → Together → HF → DMR.
- DD MCP toolkit (`docker mcp gateway run`): DD-native, host-bound.

## .wslconfig = incident-tuned optimum — DO NOT re-tune (audited 2026-12-11)
Host 32 GB RAM / 20 logical cores. Every knob carries a reverted-experiment history: memory=12GB (20GB pinned 20.7GB host → starvation), swap=48GB on D:\wsl-sys\swap.vhdx (Committed_AS peaked 47GB), processors=8, NAT kept (mirrored broke DD port-forwarding), virtiofs REMOVED (breaks DD bootstrap), dropCache → gradual (dropCache crashed VM), vmIdleTimeout=-1, guiApplications=false, sparseVhd=true, localhostForwarding=true. Changing any of these re-risks a documented incident — audit FIRST.
- 2026-12-11 deltas: DD `autoStart` false→true; journald drop-in `SystemMaxUse=250M`/`MaxRetentionSec=14day` (`/etc/systemd/journald.conf.d/99-caps.conf`).

## fsbridge — both casualty classes verified today
- EMPTY mount inside running container (social-metrics nginx.conf): restart does NOT heal; `compose up -d --force-recreate` does.
- MISSING hash record after engine restart (comfyui, env-manager-backend): `docker start` fails `mount src=...bind-mounts/<distro>/<sha256>... no such file or directory` — same heal, force-recreate. Both documented in wsl-fsbridge-ops SKILL.md.

## 2026-12-11 disk cleanup + PR state
- Freed in-distro ~59 GB; `docker system prune -af` 15.6 GB; 22 anon volumes pruned. `docker_data.vhdx` 135→110 GB (sparse). `ext4.vhdx` 198.7 GB physical — `Nightly-Vhdx-Compact` 03:45 once Devin closed.
- PR sweep done 2026-12-11: #3531-3535 ALL MERGED (order: #3534 GHA-checks fix first → rebase → checks pass). Open PRs: 0. Remote branches: master + 2 wip/auto-* recovery snapshots only.
- `.devin-server` + devin cli (~14 GB) auto-reprovisioned — leave alone.

## Fleet ceiling re-verified
- omv/github-omv (aarch64, 4c, 7GB saturated), omv-ha (<1GB), kube-0 unreachable → cannot host the stack. WSL2 on OFFICE stays the production runtime; Ubuntu-24.04 CANNOT be removed (bind-mount data plane).

## Battle-test closeout 2026-12-11 (all green)
- Final fleet: 59 up / 0 unhealthy / 0 restarting / 0 exited — sleep-manager woke its parked set on its own. social-api :8083/health=200; comfyui healthy + :8000/system_stats=200.
- n8n → DMR verified end-to-end AGAIN post-merge: GET dmr-lan-proxy:12436/v1/models → real 8-model catalog. dmr-watchdog all-`watching` (earlier `health check failed (1/3)` was transient).
- journald cap holding (249.5M of 250M). C: 164.9 GB free.
- ALL 6 PRs merged incl. #3536 (sleep-manager memory). Open PRs: 0. Local master clean @ f822010b9.
- ONLY remaining item: ext4.vhdx ~92GB phantom — Nightly-Vhdx-Compact 03:45 needs Devin Desktop closed ONCE to win the respawn gate. Everything else self-maintaining.
