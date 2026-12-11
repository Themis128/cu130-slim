# WSL stack runtime topology + 2026-12-11 cleanup (verified)

## Dual checkout topology
- `~/cu130-slim` = dev/master checkout (27 GB incl. 23 GB `storage-models/` ComfyUI weights)
- `~/cu130-slim-deploy` = thin DEPLOY checkout (79 MB, detached HEAD). The running stack's compose working_dir is `cu130-slim-deploy/deploy/socialauto-standalone` — relative bind mounts resolve against DEPLOY, not the dev repo.
- Agent worktrees: `~/cu130-slim-wt-*`, `~/worktrees/`.

## comfyui model-mount heal
- `social-media-comfyui-gpu` mounted `deploy/storage-models/models` which was EMPTY (weights live only in dev checkout) — caused standing `unhealthy`. Fixed via symlink `cu130-slim-deploy/storage-models/models -> ../../cu130-slim/storage-models/models`.

## 2026-12-11 disk cleanup
- Freed in-distro ~59 GB: `/c/Users/.../wsl-migrated` stale copy 23 GB, runner `_work` dirs ~25 GB, pnpm store 14 GB, caches/journal ~3 GB. Distro usage 165→106 GB of 1 TB.
- `docker system prune -af` reclaimed 15.6 GB. Volumes NOT pruned (data risk).
- Physical: `docker_data.vhdx` 135→110 GB (already sparse, auto-release on restart). `ext4.vhdx` still 198.7 GB physical — `--set-sparse`/`Optimize-VHD` impossible from agent shells: distro respawns <1 s while Devin Desktop runs (Devin holds the WSL devin-server). Deferred to Devin-gated `Nightly-Vhdx-Compact` 03:45.
- `.devin-server` + `.local/share/devin` (~14 GB, incl. 9.1 GB sessions.db) left in place — a live `devin acp` agent runs inside WSL.

## Fleet ceiling re-verified
- omv/github-omv (aarch64, 4c, 7GB ~85% used by own k3s, load ~4), omv-ha (aarch64, <1GB), kube-0 unreachable → cannot host the stack (x86-only images, >20GB RSS, no GPU). WSL2 on OFFICE stays the headless production runtime; user works interactively on Win11 only. PR #3535 stamps the migration plan.
