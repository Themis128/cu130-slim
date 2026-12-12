# WSL/Docker full recovery + update automation — 2026-12-12

## What is now automated

- Failure recovery: `C:\Users\tbaltzakis\wsl-restart-recover.ps1` (repo copy `home-ops/windows/scripts/Invoke-WslRecovery.ps1`) probes first, then escalates Docker Desktop restart -> normal `wsl --shutdown` -> forced shutdown -> `wslservice` restart. It deliberately avoids `vmcompute`/`HvHost`, uses a mutex, and is triggered by `WslRestartRecover`, resume heal tasks, and `wsl-vsock-autoheal.sh` only after repeated failure evidence.
- fsbridge/bind-mount poisoning: `fsbridge_rebind.py` keeps the VM-side rebind/stale-container lane; its alert path was fixed in cu130-slim PR #3737.
- Docker Desktop `mounts.data` restore/autount poisoning: `mounts_data_heal.py` acts only on restoreMounts/automount failure signatures and only removes conservative stale/missing/ephemeral entries after backup. Deployed copy is `~/scripts/mounts_data_heal.py`; canonical copies entered cu130-slim through PR #3737.
- Automation self-coverage: `~/scripts/automation_coverage_audit.py --fix --alert` runs every 30 min, verifies required cron entries, Windows tasks, hidden interop shims (`wsl.exe`, `powershell.exe`, `docker.exe`), canonical copies, and log freshness.
- Stable updates: `~/scripts/upstream_update_auto.py auto` runs at 02:50 behind `/tmp/docker-backend-maintenance.lock`. Docker Desktop uses the documented `docker desktop update --check-only` / `--quiet` lane, with fresh-deploy-lock and GitHub-Actions guards plus post-update engine verification. WSL stable uses `wsl.exe --update --web-download`. Because this host intentionally runs the 3.1.x prerelease lane for the VMBus fixes, the script keeps that lane current with `wsl.exe --update --pre-release` only when already ahead of stable and after a 48h public soak; it never moves a stable install onto prerelease and never downgrades prerelease to stable. Kernel activation is covered by the existing Sunday `WSL-Weekly-Bounce`.
- The 03:20 Docker backend restart now shares the same maintenance lock, so it cannot collide with a running updater.

## Verification evidence

- Audit after repair: `ok`; it restored the missing hidden `docker.exe` shim and found no remaining coverage failures.
- `upstream_update_auto.py status`: WSL 3.1.0.0 vs latest stable 3.0.5; Docker Desktop 4.102.0.247973 already latest; engine 29.10.1.
- Guarded live `auto` pass before the prerelease-lane enhancement: no action because both channels were current.
- mounts healer cron is live and correctly no-ops with `no conservative stale mounts.data candidates`.
- Required Windows tasks were present/ready: `WslRestartRecover`, `WSL Resume Vsock Heal`, `WSL-Resume-Watch`, `WSL-Weekly-Bounce`, `WSL-Service-Doctor`, `Docker WSL Integration Watchdog`, `DockerDesktop-Keepalive`, `DevOptimizer-WSL-Repair`.
- cu130-slim PR #3737 merged the healer/rebind/skill guidance. PR #3743 merged the prerelease-lane documentation correction.

## Residual truth / caution

- WSL 3.1.0 kernel 6.18.64.2-1 is active after the 15:23 EET VM restart. Nevertheless `wsl-vsock-autoheal` saw intermittent fresh-exec timeouts at 15:40/15:50 EET while interactive probes were often healthy. This may be startup/load noise or a remaining upstream recurrence class. The existing autoheal ladder is the correct owner: 3 consecutive proxy-dead checks trigger proxy respawn, 6 trigger bounded full recovery. Do not casually run `wsl --terminate`.
- Home-ops uses its standing direct-to-main autocommit lane. The local branch was rebased non-destructively over incoming skill-sync commits so the lane can push again; no force-push/reset was used.
- The shared cu130 checkout remains ahead/behind because serena-memory sync plus hot-lane WIP are converging. Do not reset it. Let the guarded serena-memory/pr-land lanes reconcile now that PR #3737/#3743 content is upstream.

Written: 2026-12-12T13:58:04Z.

## Home-ops git automation hardening (14:05Z)

`homeops_autocommit.sh` was committing locally but repeatedly failing non-fast-forward pushes because skill-sync PRs keep advancing `origin/main`. The lane now fetches every pass, rebases only committed state (never autostashing active tracked WIP), pushes pre-existing ahead commits even when no new commit is created, and logs the real push error. `automation_coverage_audit.py` now covers that cron lane and script as part of the self-healing lattice. Validation: `bash -n` clean; audit compile clean. The first push may wait one quiescence cycle because the hardening edit itself is active WIP — that is deliberate, not a failure.
