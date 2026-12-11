# New ops skills created 2026-12-11 (host-level, Devin skills dir)

Located at `C:\Users\tbaltzakis\AppData\Roaming\devin\skills\` — registered, verified live against the fleet.

## wsl-disk-ops
- `scripts/wsl-disk-audit.sh` — full report (df/du/docker df/stray Windows-path dirs in vhdx root/runner _work/dev caches/journal/named dangling volumes)
- `scripts/wsl-disk-clean.sh [--fix|--deep]` — dry-run default; safe tier (journal, apt, caches, _work only when no Runner.Worker); deep adds docker prune -af + pnpm store. NEVER touches named volumes/repos/backups.
- `scripts/wsl-vhdx-report.ps1` — physical GB + sparse attr per vhdx.
- Keep-list: docker-model-runner-models vol, named cu130-slim_* dangling vols, .devin-server (auto-reprovisions), devin-backup, backups/.

## vhdx-compact-ops
- `request-compact.ps1 [-StatusOnly]` — checks Devin gate, fires Nightly-Vhdx-Compact when Devin closed.
- `vhdx-sparse-status.ps1` — per-vhdx sparse + physical size.
- Key fact: Ubuntu-24.04 respawns <6s while Devin Desktop runs → set-sparse/Optimize-VHD impossible from agent shells; Devin-gated elevated lanes only.

## compose-mount-doctor
- `scripts/mount-doctor.sh` — fleet scan: MISSING/EMPTY bind-mount sources + NOBIN/DEADPORT healthchecks.
- Battle-tested: caught social-metrics crash-loop (fsbridge-poisoned nginx.conf mount — recreate healed, restart does NOT) + comfyui EMPTY mount class.
- Scope: /home + /opt bind sources only (engine-side /var/lib/docker skipped); CMD-SHELL checks only; exec-fail → INCONCLUSIVE.

## fsbridge poison signature
Container sees stale/empty bind-mount content while the same path mounts correctly for fresh containers. Heal = RECREATE (`docker compose up -d`), never restart. social-metrics nginx 'no events section' 2026-12-11.
