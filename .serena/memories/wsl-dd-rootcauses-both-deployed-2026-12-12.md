# BOTH root-cause lanes for the vsock/fsbridge wedge class now deployed (2026-12-12)

Follow-up research to `wsl-vmbus-fix-deployed-2026-12-12`.

## Discovery: Docker Desktop was a second independent root cause — and is already fixed

DD 4.101.0 release notes (2026-11-30, docker/desktop-feedback#809), Windows section:
"Docker Desktop **no longer disables proactive memory compaction and watermark
boosting in the WSL 2 kernel** that all WSL distros share. Before this,
host-to-guest connections and Windows interop could fail in other distros."

This is exactly the estate's failure class — DD itself was sabotaging the shared
kernel's memory/connection behavior. It also directly explains the host RAM
pressure chain (compaction disabled -> vmmemWSL balloons -> host starvation ->
flap waves -> mass restarts).

**Live-verified: OFFICE already runs DD 4.102.0.247973 / engine 29.10.1**
(upgraded since the 2026-11-15 4.99.0 note in docker-desktop-upgrade-ops —
skill doc version ladder corrected). Combined with WSL 3.1.0.0/kernel 6.18.64.2
(deployed same day), BOTH independent root-cause lanes are now closed:

1. kernel VMBus offer/rescind race — fixed in WSL 3.0.5 partially, heavier
   batch in 3.1.0 (kernel bumps #42342/#42491 by the same maintainer who owns
   #42029/#41777).
2. DD disabling kernel memory compaction/watermark boosting — removed in
   DD 4.101.0+, live here on 4.102.0.

## Empirical watch (next 3-7 days)

Mass-restart waves were 38/24h pre-fix. If both root causes are truly closed,
flap-verdict wave counts should collapse toward zero. Compare via the existing
flap-verdict tooling mid-week; if waves persist at similar cadence, capture
collect-wsl-logs.ps1 -LogProfile hvsocket during the next wedge and report to
microsoft/WSL#42029 (still open, maintainer-active).

## Marginal notes

- DD 4.101+ upgrade carries the containerd image-store migration (4.100.x hid
  images/containers on switch; fixed in 4.101) — since the host is already
  past it with a healthy 62-container estate, migration is proven-tolerated here.
- wslkit remains a useful third-party error-table reference but no adoption need.
