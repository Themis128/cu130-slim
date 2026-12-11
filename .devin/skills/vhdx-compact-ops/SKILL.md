---
name: vhdx-compact-ops
description: >
  Physical VHDX compaction for the WSL2 disks on OFFICE — ext4.vhdx
  (C:\WSL\Ubuntu-24.04) and docker_data.vhdx (Docker Desktop engine). Covers
  the Devin-respawn gate that makes set-sparse/Optimize-VHD impossible while
  Devin Desktop runs, the nightly lane that handles it, and sparse-flag status
  checks. Use when a vhdx's physical size far exceeds its fs usage.
---

# vhdx-compact-ops

Tools: `scripts/request-compact.ps1`, `scripts/vhdx-sparse-status.ps1` (Windows side).

## The 2026-12-11 truths

1. **Ubuntu-24.04 respawns in <6 s while Devin Desktop runs** — the
   Windows-side watcher relaunches the in-distro devin-server. Verified by
   killing every in-distro devin proc: still respawns. `--manage --set-sparse`
   and `Optimize-VHD` therefore CANNOT run in any session where Devin is open.
2. The elevated nightly task `Nightly-Vhdx-Compact` (03:45,
   `Invoke-VhdxCompaction.ps1`) already self-defers while Devin.exe runs and
   retries every night — the ONLY fix is user closing Devin once at night.
3. `docker_data.vhdx` is already sparse — it auto-releases on engine restart
   (135→110 GB on 2026-12-11 with no manual compact). ext4.vhdx needs the
   offline flag + Optimize-VHD.
4. Pre-work for a real compact: in-distro `fstrim -av` (released 874 GiB of
   discardable blocks on 2026-12-11) — without it freed fs blocks stay
   phantom-allocated in the vhdx.
5. `wsl --shutdown` is policy-blocked in agent shells; `wsl --terminate <distro>`
   works per-distro but Ubuntu respawns (see 1). docker-desktop distro stays
   down — engine must be relaunched after a terminate.

## Lanes

- `request-compact.ps1` — detects whether Devin is running; if not, fires
  `Nightly-Vhdx-Compact` immediately and reports; if yes, prints the exact
  defer lane (close Devin before 03:45). Safe to run any time.
- `vhdx-sparse-status.ps1` — per-vhdx: physical GB, sparse flag, ext4 fs usage
  (via `wsl df`), phantom GB = physical minus used. The triage view.

## Numbers (2026-12-11 post-cleanup)

- ext4.vhdx: 198.7 GB physical vs ~106 GB used → ~92 GB phantom, pending
  nightly compact once Devin is closed.
- docker_data.vhdx: 111.7 GB physical, sparse, self-managing.

## Related

- `wsl-disk-ops` — frees the in-distro space that makes compaction worthwhile.
- `wsl-resilience-ops` (host skills dir) — respawn/watchdog mechanics.
