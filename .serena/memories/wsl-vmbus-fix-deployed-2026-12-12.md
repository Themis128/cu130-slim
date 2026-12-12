# WSL 3.1.0 VMBus fix DEPLOYED + fsbridge healed (2026-12-12)

Completion record for `wsl-vmbus-deadlock-online-research-2026-12-12`.

## Done this session

1. **WSL 3.1.0.0 pre-release installed** via `wsl.exe --update --pre-release`
   (downloaded ~15:10Z, heavy VMBus bugfix batch per upstream). The utility VM
   relaunched onto kernel **6.18.64.2** — verified `wsl --version` 3.1.0.0 and
   `uname -r` 6.18.64.2-microsoft-standard-WSL2. The VM relaunch effectively
   delivered the mesh-recommended `wsl --shutdown` window in the same stroke.
2. **fsbridge poison HEALED**: post-restart probe `docker run -v /etc/hostname
   alpine test -s` OK, 62 containers up/healthy, only n8n-sandbox Exited(0)
   (clean idle). social-api /health 200. The fsbridge ledger item can be
   closed next tick unless recurrence appears.
3. **Skill docs updated** (both .devin + .cursor mirrors):
   wsl-fsbridge-ops gained the "Upstream root cause — VMBus offer/rescind
   deadlock" section; docker-desktop-upgrade-ops now warns that
   `wsl --terminate` can INDUCE the deadlock (microsoft/WSL#41286) and
   documents the 3.1.0 upgrade path.
4. **collect-wsl-logs.ps1 staged** at `C:\Users\tbaltzakis\scripts\`
   (upstream diagnostics script). NOTE: `#Requires -RunAsAdministrator` —
   capture via the DevOptimizer elevated lane or one UAC click next wedge,
   THEN report to microsoft/WSL#42029.

## Findings that did NOT apply

- **Networking-in-standby powercfg mitigation: N/A on this host.** Firmware
  is S3-only (`powercfg /a` — S0 Low Power Idle unsupported), the setting
  GUID does not exist, and AC sleep is already never (DC 10min). The S3
  resume churn remains a theoretical trigger but there is no applicable
  registry/powercfg lever; kernel fix is the real cure.
- **win-hidden.sh lane is NOT broken** — initial empty-output probes were
  invocation errors (powershell positional-arg-as-script-path). Verified:
  execution, file writes, and stdout passthrough all work post-restart.

## Watch item for next ticks

If WSAETIMEDOUT/WSAENOBUFS/fsbridge symptoms recur on 3.1.0, the upstream
fix is incomplete for our signature — capture hvsocket logs and report to
microsoft/WSL#42029 (open issue, maintainer active). Also mass-restart wave
chronicity (38 waves/24h pre-update) should drop measurably if the root
cause was the deadlock; compare flap-verdict counts over coming days.
