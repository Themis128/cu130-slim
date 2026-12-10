# Win11 host health directive (owner directive 2026-12-09)

The OFFICE Win11 host must be kept optimal:
1. C: drive usage UNDER 70% at all times — when scans find it above, propose/execute
   cleanup (safe lanes: temp files, windows update cache, old docker artifacts per the
   existing docker-cleanup discipline, large-file audit before deleting anything user-owned)
2. Win11 OS kept optimal — lean startup surface, no popup flashes (popup-free-host rule),
   memory pressure managed (caps already enforced on docker estate), WSL vhdx hygiene.
Scan lanes: host_gates_check.py + windows-host-ops skill. Report violations through the
serena C2 loop — findings written back to serena memories.

## Extended scope (owner directive 2026-12-09, same message thread)

Serena's host-control domain ALSO covers:
1. The WSL2 environment (Ubuntu-24.04 distro) — distro health, vhdx sizing/hygiene,
   memory/CPU allocation (.wslconfig governance), interop quietness (win-interop-quiet),
   fsbridge health (wsl-fsbridge-ops), never networkingMode=mirrored, never autoMemoryReclaim=dropCache
2. Docker Desktop (DD) — engine health (docker-engine-ops: correct daemon topology),
   resource footprint, image/cache hygiene within the no-new-containers + caps discipline,
   Docker Model Runner serving layer (dmr-ops)
Scan/repair lanes: wsl-docker-doctor, wsl-fsbridge-ops, docker-engine-ops, docker-desktop-upgrade-ops,
dmr-ops, host-gates-ops. All findings write back into serena memories (C2 loop).
