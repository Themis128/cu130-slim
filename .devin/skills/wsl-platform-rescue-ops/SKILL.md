# WSL Platform Rescue Ops

Rescue lanes for the Docker Desktop / WSL platform-level failure classes on the
OFFICE Windows 11 host, verified live 2026-12-11/12. Companion to
`wsl-docker-doctor` (interop classes), `wsl-fsbridge-ops` (empty-bind class) and
`docker-engine-ops` (wrong-daemon guard). Use when Docker Desktop refuses to
start, WSL itself errors at the service level, or the engine VM stays Stopped.

## Failure class 1 — lingering-process startup block

**Signature**: Docker Desktop error dialog "Lingering processes detected —
one or more running processes can prevent Docker Desktop startup" naming
`Docker Desktop.exe`, `docker-mcp.exe`, `docker-offload.exe` with pids.

**Cause**: unclean shutdown leaves orphan helper processes; the backend
refuses to boot while they live.

**Fix** (no UAC needed):
```powershell
Get-Process docker-mcp,docker-offload,'Docker Desktop' -ErrorAction SilentlyContinue |
  Stop-Process -Force
# or targeted: Stop-Process -Id <pid> -Force
```
Then relaunch `C:\Program Files\Docker\Docker\Docker Desktop.exe`.
`scripts/dd_zombie_sweep.ps1` does this end-to-end.

## Failure class 2 — WSL service disabled/broken (ERROR_SERVICE_DISABLED)

**Signature**: `The WSL service could not be started ... Wsl/ERROR_SERVICE_DISABLED`
surfacing via docker (`wsl.exe --terminate docker-desktop: exit status 0xffffffff`).

**Diagnosis**:
```powershell
Get-Service WslService            # MSIX WSL (3.x) service — LxssManager is the legacy in-box name
Get-AppxPackage -Name '*SubsystemforLinux*'   # MSIX registration — Status should be Ok
wsl.exe -l -v                     # distro states; engine VM shows as docker-desktop
```

**Recovery ladder** (in order — stop at the first rung that boots):
1. `wsl.exe --shutdown` then `wsl.exe -d Ubuntu-24.04 -- echo ok` — resets
   service-adjacent state, no elevation. Verified sufficient 2026-12-12 when the
   service recovered mid-flap on its own.
2. `Restart-Service WslService -Force` — needs elevation; non-elevated fails
   with "cannot be stopped". Use an elevated scheduled-task lane, never a
   visible console (popup-free-host rules).
3. MSIX repair lane: re-register/reinstall the package
   (`Get-AppxPackage ... | Reset-AppxPackage` or reinstall the same-version
   MSIX). This is the lane of last resort — by-the-book per Microsoft docs for
   MSIX-registered WSL (v2.4.4+ installs are MSIX, the old MSI lane does NOT
   apply — running the MSI inplace-upgrade errors out harmlessly but pointlessly).

## Failure class 3 — engine VM Stopped while backend alive

**Signature**: Docker Desktop processes running (5-6), but
`docker ps` → `npipe ... dockerDesktopLinuxEngine: file not found`, and
`wsl.exe -l -v` shows `docker-desktop  Stopped`.

**Fix**: full clean restart cycle — kill ALL `*docker*`/`com.docker*`
processes, wait 3-4s (one often lingers — sweep again), relaunch Docker
Desktop, wait 60-90s for the VM boot. Verify: `docker-desktop Running` in
`wsl -l -v` plus `docker ps` answering. Containers with
`restart: unless-stopped` come back on their own — the fleet self-heals.

## Verified recovery facts (2026-12-11/12)

- The zombies recur because Docker Desktop's shutdown is racy during WSL
  instability — expect them after every forced restart; sweep BEFORE relaunch.
- The engine VM boot after a full kill cycle takes ~90s — probing earlier
  reads as failure but is just boot.
- Production containers auto-return: 58/64 running within minutes of engine
  recovery with zero manual starts.
- `wsl.exe -l -v` output is UTF-16 on some builds — pipe through `tr -d '\0'`
  in Git-bash lanes.

## Scripts

- `scripts/dd_zombie_sweep.ps1` — kill lingering docker processes, relaunch
  Docker Desktop, wait for engine, report state. Idempotent; safe to run
  whenever startup is blocked.
