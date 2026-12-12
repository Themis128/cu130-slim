# Docker/WSL outage online research — 2026-12-12

Research triggered by owner instruction "check online for solutions" during meta-brain overlap. Live estate state at research time: Docker guard all ok, docker.exe engine 29.10.1, Docker Desktop CLI 4.102.0, WSL 3.0.5.0, host gates ok, fsbridge 21/47 hashed dirs empty but 0 stuck containers.

## Findings

1. `dockerDesktopLinuxEngine` pipe missing means the Windows backend/engine never created the engine pipe. Docker for-win #14805 confirms this class; some backend crashes were fixed in Docker Desktop 4.41/4.42, but the generic fix is update + restart backend, not CLI repair.
2. WSL 3.0.3-era `WSAETIMEDOUT` / `UtilAcceptVsock accept4 failed 110` / `WSAENOBUFS` is a known VMBus/hvsocket failure after Modern Standby or heavy session counts (microsoft/WSL #42006, #42029, #41777). WSL 3.0.5 ships kernel 6.18.58.1 with the HV channel offer/rescind race fix (microsoft/WSL PR #42084). Host is already on WSL 3.0.5.0, so recurrence after 2026-12-12 is not the old fixed bug by default; collect hvsocket logs before/instead of blind resets.
3. Docker Desktop 4.101/4.102 is current (4.102 released 2026-12-07). It fixes WSL error parsing for WSL 3.0.x and older WSL automount integration bugs were fixed in 4.94/4.95. No evidence that 4.102 fixes the bind-mount relay rehydration defect.
4. `docker-desktop-bind-mounts` empty/missing hashed relay dirs are a known unresolved upstream failure after Windows/WSL/Docker restart (docker/for-win #14924, microsoft/WSL #9601). Docker persists references to internal WSL relay paths but does not reliably rehydrate them. Practical upstream workarounds: controlled `wsl --shutdown` window, recreate affected compose containers/volumes, or avoid bind mounts for persistent state by using Docker named volumes.
5. A related but distinct empty-bind-mount bug occurs when bind-mounting direct `/mnt/wsl/...` mountpoints or realpaths rather than normal distro-home/symlinked paths (docker/for-win #14380). Do not use `/mnt/wsl/...` as compose source paths; keep sources under `/home/...` in Ubuntu-24.04.
6. Docker VMM is now GA in Docker Desktop 4.101+ (Docker blog 2026-12-01) and is a supported Windows x86 alternative to WSL2 with better memory reclaim and a real VM boundary. Caveat: each VMM backend has its own disk image; switching starts with an empty engine (images/containers/volumes do not migrate automatically). This is a strategic owner decision, not an unattended mesh action.
7. Stale entries in `/var/lib/docker-desktop/mounts.data` can block startup with "timed out waiting for ... to be automounted"; docker/desktop-feedback #695 documents surgical removal of only stale lines as a workaround. Treat as high-risk mesh/host surgery, not routine meta-brain action.

## Operational guidance

- Current host already has the two most important updates: WSL 3.0.5.0 and Docker Desktop 4.102.0. Do not downgrade.
- If `WSAETIMEDOUT`/`accept4 failed 110` recurs on WSL 3.0.5, capture `collect-wsl-logs.ps1 -LogProfile hvsocket` evidence before recovery; then use a controlled shutdown window. Report recurrence upstream because the known race was supposedly fixed.
- For fsbridge poison recurrence, prefer least-destructive ordering: identify stuck containers; recreate only affected compose services if the mesh already owns that; controlled WSL shutdown only as a scheduled/host-gated window. Never prune broadly.
- Long-term mitigation options for owner/mesh planning: reduce bind-mount dependency for persistent service data, and evaluate Docker VMM in a maintenance window with migration/backout plan.
