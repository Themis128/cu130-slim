---
name: wsl-disk-ops
description: >
  Audit and safely clean disk space inside the Ubuntu-24.04 WSL distro on the
  OFFICE host — stray copies of Windows dirs inside the vhdx, GH-runner _work
  debris, pnpm/npm caches, journal bloat, dead venvs, orphaned docker data.
  Companion to docker-disk-ops (which covers the volume-prune lane) — this one
  covers the distro filesystem + full audit. Use when C: pressure builds, after
  big cleanup ops, or before any vhdx compaction.
---

# wsl-disk-ops

Tool: `scripts/wsl-disk-audit.sh`, `scripts/wsl-disk-clean.sh`,
`scripts/wsl-vhdx-report.ps1` (all run from the repo in WSL; .ps1 from Windows).

## The 2026-12-11 truths

1. Live stack runs from `~/cu130-slim-deploy` (79MB thin checkout), NOT the dev
   repo — bind mounts resolve against the deploy working_dir. See serena
   memory `wsl-stack-runtime-topology`.
2. Stray `/c/...` trees inside the vhdx are a known artifact — Dec-7 migration
   left `/c/Users/.../wsl-migrated` at 23 GB. Audit finds them by probing
   `/c/Users` and `/mnt/c/Users` for paths that exist nowhere on Windows.
3. Runner `_work` dirs: `~/actions-runners/*/_work` can hold ~25 GB of CI
   workspaces. Only safe to delete when NO `Runner.Worker` process is alive —
   audit/clean both check this gate.
4. pnpm store `~/.local/share/pnpm/store` is pure re-downloadable cache —
   up to 14 GB. `.npm`, `.cache` likewise. `.devin-server` + devin cli (~14 GB)
   is auto-reprovisioned by Devin Desktop — deleting just re-downloads.
5. Named docker volumes are NEVER junk: `docker-model-runner-models` = live
   DMR weights, `cu130-slim_*_data*` = old-gen data snapshots, `*_browser_data`
   = live logins (docker-disk-ops skill). Only hex-anonymous orphans go.
6. Worktrees `~/cu130-slim-wt-*` and `~/worktrees/` are agent scratch — audit
   reports them but clean leaves them alone (may hold open branches).

## Lanes

- `wsl-disk-audit.sh` — read-only report: fs/docker df, stray windows-dir
  copies, runner _work + job gate, home top-20 hogs, caches, journal, volumes.
- `wsl-disk-clean.sh` — dry-run default. `--fix` = safe tier (journal vacuum,
  apt clean, pnpm/npm/cacache, `_work` when gate passes, dead venvs). `--deep`
  adds `docker system prune -af`, dangling anon volumes, pnpm store purge.
  Hard keep-list enforced in script — named volumes + .devin-server + data dirs.
- `wsl-vhdx-report.ps1` — Windows-side: physical GB + sparse flag per vhdx
  (ext4 at C:\WSL\Ubuntu-24.04, docker_data at %LOCALAPPDATA%\Docker\wsl\disk).

## Related

- `docker-disk-ops` — the orphan-volume prune + session-backup lanes (keep-list source).
- `vhdx-compact-ops` — physical vhdx reclaim after clean (the Devin gate).
- `compose-mount-doctor` — scans mounts that drift EMPTY after cleanups.
