# WSL stack runtime topology + 2026-12-11 cleanup (verified)

## Dual checkout topology
- `~/cu130-slim` = dev/master checkout (27 GB incl. 23 GB `storage-models/` ComfyUI weights)
- `~/cu130-slim-deploy` = thin DEPLOY checkout (79 MB, detached HEAD). The running stack's compose working_dir is `cu130-slim-deploy/deploy/socialauto-standalone` — relative bind mounts resolve against DEPLOY, not the dev repo.
- `deploy/storage-models` is a symlink -> `../../cu130-slim/storage-models` (comfyui model-mount heal).
- Agent worktrees: `~/cu130-slim-wt-*`, `~/worktrees/`.

## Engine placement (who runs what)
- Containers + dockerd run in the `docker-desktop` WSL2 distro (utility VM), NOT inside Ubuntu-24.04. Ubuntu is the data plane (checkout + bind sources + devin-server + GH runners) and CLI view via dd-user-distro-proxy. DD on Win11 is the manager only. GPU reaches containers via WSL2 paravirtualized NVIDIA (/dev/dxg).

## GPU estate (RTX 3070, 8 GB) — what is actually bound
- `social-media-comfyui-gpu`: ONLY live container with a `driver: nvidia` device reservation (standalone compose ~line 648). Hard host-bound.
- `local-diffusers`: dormant compose profile in root docker-compose.yml (`runtime: nvidia`, LOAD_ON_STARTUP=false) — not running; when started, this host only.
- **DMR (Docker Model Runner)**: DD-native (NOT a docker ps container). 8 models ~9 GB (gemma3:4b, qwen3-4b/8b, qwen3-embedding-0.6b, llama3.2, nomic-embed, smollm2/3). Manage ONLY via Windows-side `docker.exe model ...` — the in-WSL CLI hits 127.0.0.1:12435 refused; reachable from containers as `dmr-lan-proxy:11434` (healthy) or host:12436. Uses GPU via WSL2 paravirtualization.
- **ollama RETIRED 2026-12-11**: was CPU-only the whole time (no device request, `inference compute=cpu`, 0 VRAM, no driver libs — stale NVIDIA_* env). Zero API traffic ever. `docker stop`ped, image+models kept for rollback. `OLLAMA_*` + `N8N_INSTANCE_AI_MODEL_URL` stripped from all 4 live .env files — n8n now hits compose default `dmr-lan-proxy:11434/v1`. Fallback chain: CF → Groq → Together → HF → DMR.
- DD MCP toolkit (`docker mcp gateway run`): DD-native, host-bound.

## .wslconfig = incident-tuned optimum — DO NOT re-tune (audited 2026-12-11)
Host 32 GB RAM / 20 logical cores. Every knob carries a reverted-experiment history: memory=12GB (20GB pinned 20.7GB host → starvation; 9-10GB caused commit pressure), swap=48GB on D:\wsl-sys\swap.vhdx (Committed_AS peaked 47GB; backslashes MUST be escaped), processors=8, NAT kept (mirrored broke DD port-forwarding), virtiofs REMOVED (breaks DD bootstrap), dropCache → gradual (dropCache crashed VM), vmIdleTimeout=-1, guiApplications=false, sparseVhd=true, localhostForwarding=true. Changing any of these re-risks a documented incident — audit FIRST.
- 2026-12-11 deltas (no-regret only): DD `autoStart` false→true (production engine should not depend on watchdog bring-up; backup settings-store.json.bak-autostart-20261211); journald drop-in `SystemMaxUse=250M`/`MaxRetentionSec=14day` (`/etc/systemd/journald.conf.d/99-caps.conf`) — journal was uncapped, regrew 150→476M same-day.

## 2026-12-11 disk cleanup
- Freed in-distro ~59 GB: `/c/Users/.../wsl-migrated` stale copy 23 GB, runner `_work` dirs ~25 GB, pnpm store 14 GB, caches/journal ~3 GB. Distro usage 165→106 GB of 1 TB.
- `docker system prune -af` reclaimed 15.6 GB. 22 anonymous dangling volumes pruned; named volumes kept (docker-model-runner-models, cu130-slim_*_data*, *_browser_data).
- Physical: `docker_data.vhdx` 135→110 GB (already sparse, auto-release on restart). `ext4.vhdx` still 198.7 GB physical — `--set-sparse`/`Optimize-VHD` impossible from agent shells: distro respawns <6 s while Devin Desktop runs. Deferred to Devin-gated `Nightly-Vhdx-Compact` 03:45.
- `.devin-server` + `.local/share/devin` (~14 GB) auto-reprovisioned — leave alone.

## Fleet ceiling re-verified
- omv/github-omv (aarch64, 4c, 7GB ~85% used by own k3s, load ~4), omv-ha (aarch64, <1GB), kube-0 unreachable → cannot host the stack (x86-only images, >20GB RSS, no GPU). WSL2 on OFFICE stays the headless production runtime; user works interactively on Win11 only. Ubuntu-24.04 CANNOT be removed — it is the bind-mount data plane; deleting it crash-loops the whole fleet.
