# virtiofs re-evaluation plan — prepared, owner-gated (2026-12-12)

Researched upstream state for the virtiofs question raised in
`wsl-310-vmbus-cure-verified-2026-12-12`. Verdict: DO NOT enable unattended.

## Upstream state (web-verified 2026-12-12)

- Microsoft direction: virtiofs is the future of Windows-file access in WSL
  (default for WSL containers, opt-in for distros; "2x faster" claim,
  independent benchmarks more measured). Kernel 6.18.64 (running) includes
  `fix/virtiofs-dax-hang` + `fix/virtiofs-clamp-max-pages-dma`, and the
  SWIOTLB perf pool needs >= 6.18.26.3 + 1GB headroom — satisfied.
- WSL PR #40733 (merged): virtiofs bind mounts no longer expose files as
  root-owned in the WSLC/Docker path — one of the historically blocking bugs.
- Known nasty bug #40773: one failing drive share silently skips ALL drive
  automounts (/mnt/c and /mnt/d vanish) — fix status in 3.1.0 unclear.
- The estate's own 2026-11-26 experiment failed DD-side (docker-desktop
  bootstrap read_symlink errors, data disk never attaches). NO upstream
  evidence this specific interaction is fixed — DD 4.102 release notes are
  silent on distro-side virtiofs.

## Why it stays owner-gated

Enabling requires `wsl --shutdown`; if the DD bootstrap conflict recurs the
whole estate is down and the rollback itself needs the exec channel that may
be degraded. Risk is bootstrap failure, gain is 9p performance only — 9p is
slow but correct, and the fsbridge pressure that motivated virtiofs may be
moot now that both root causes are closed. Asymmetry says: human decision.

## If owner approves, exact procedure (maintenance window, NOT the nightly lane)

1. Windows-side FIRST: create a rollback scheduled task that restores the
   current `.wslconfig` (backup exists: virtiofs line is commented with full
   history) and runs `wsl --shutdown` — armed before the trial, independent
   of WSL exec state.
2. Uncomment `virtiofs=true` in `[wsl2]` (own line, strict bool parse).
3. `wsl --shutdown`; boot; verify in order: `findmnt -T /mnt/c` = virtiofs,
   /mnt/c AND /mnt/d both present (#40773 check), docker-desktop distro
   bootstrap clean (`wsl -d docker-desktop -u root ls /docker-desktop*`),
   fsbridge probe (fresh bind non-empty), 5 containers up healthy.
4. Any failure → fire the rollback task. Success → soak 48h watching
   flap-verdict counts; virtiofs should LOWER fsbridge pressure.

## Empirical watch — lane verified armed

`flap-verdict-watch.py` runs 05:55 daily via cron (verified present). Baseline
captured 2026-12-12T15:54Z: 0 container restarts since the 15:23Z VM relaunch,
host RAM 4.8GB free, vmmemWSL 11.8GB without host starvation. Mid-week
comparison of wave counts vs the 38/24h pre-fix baseline is the closing
evidence for both root-cause fixes.
