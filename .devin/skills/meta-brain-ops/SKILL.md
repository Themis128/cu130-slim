---
name: meta-brain-ops
description: The meta-brain — the standing 24/7 orchestrator that closes the delegation-model loop without an open session. A scheduler-spawned headless Devin tick every 2h (Windows schtasks primary, WSL cron backup, cross-lane slot claim) reads the serena-memory ledger (meta-brain-ledger), triages all outstanding items (actionable / waiting / human-gate / done), delegates actionable work to parallel free-model subagents on the specialist skill lanes, verifies watchers on waiting items, writes findings back to serena memories (the C2 loop), and escalates human gates to Telegram severity channels. Covers meta_brain_tick_win.py, meta_brain_tick.sh, meta_brain_tick.prompt.md (the brain), meta_brain_status.py (health), the quota circuit breaker, and the output contract. Use when asking "is the meta-brain alive", "what is the orchestrator doing", when ticks stop firing, or when adding items to the orchestrator's plate.
---

# meta-brain ops

The meta-brain is the always-on half of the delegation model (serena memory
`delegation-model`): serena memories are the C2 store, the tick session is
the reasoning brain, subagents + skill lanes are the hands. It exists so
orchestration continues when no interactive session is open.

## Position vs the in-stack brains (read before triaging)

Other "brains" exist INSIDE the docker stack: central-brain (content
decisions), ops-agent (incident first-hour), engineering-brain PR #3542
(incident exhaustion → GitHub issues), and the celery `meta_brain` merged in
PR #3545 (funnel projection/lane/watcher/publish-pipeline supervisor). PR
#3544 proposes a separate infra control-plane policy worker; before landing
it must keep a distinct task/module name because #3545 owns the
`app.worker.tasks.meta_brain` module. Those are celery workers — they die
with the stack and own incidents/infra/content only. THIS meta-brain runs
outside the stack (Windows schtasks primary + WSL cron backup, both devin
CLI), survives stack outages, and owns the cross-estate outstanding-items
ledger: human gates, waiting items, watcher liveness (including the celery
brains' heartbeats), and business/platform work. The treaty section in the
tick prompt keeps these lanes non-intersecting.

## Architecture

```
schtasks MetaBrainTick (Windows, primary, every 2h :23)
cron meta_brain_tick.sh (WSL, backup, every 2h :25)     SCHEDULE
  → cross-lane slot claim (Windows state dir, atomic mkdir)
    → lane wrapper (flock/lockfile)                    GUARD  quota backoff, auth evidence
      → devin --print (swe-2-1-medium, FREE)           BRAIN
          reads/writes serena memories in ~/cu130-slim/.serena/memories/
          → background subagents                       HANDS  bounded tasks on skill lanes
          → tg_alert.py                                VOICE  severity-routed Telegram
  → meta_brain_status.py                               SIGHT  ARMED/STALE/BACKOFF/DEAD
```

Only one lane may run per 2h UTC slot. The claim is a directory named
`cross-lane-claim-<epoch//7200>` under the Windows-hosted
`%USERPROFILE%\.local\state\meta-brain` (visible in WSL as
`/mnt/c/Users/tbaltzakis/.local/state/meta-brain`). It intentionally persists
after the winning tick exits, so a fast IDLE tick is not rerun by the backup
lane two minutes later. Never run both lanes without this arbitration.

## The senses — notify-brain-ops (companion)

The brain does not poll notification surfaces itself. `notify-brain-ops`
(`.devin/skills/notify-brain-ops`, WSL cron `*/30`) is the deterministic
ingest front-end: it sweeps `ops_incidents` (escalated + stale-open),
open ntfy clusters, and watcher-liveness state files, dedupes by
fingerprint (7d TTL), and appends `### notify-*` actionable items to the
ledger. The tick reads `~/.local/state/notify-brain/last-ingest.json`
each run — a `ts` older than ~90 min means the ingest itself is dead and
is a finding. Staged `lane:` fields are ROUTES-table hints; the brain
re-verifies fit before delegating. Verified end-to-end 2026-12-12.

## The ledger — serena memory `meta-brain-ledger`

Single canonical outstanding-items register in the cu130-slim project
memories. Schema per item: `id`, `state` (actionable/waiting/human-gate/done),
`lane` (skill or watcher owning it), `evidence`, `last_reported` (TG dedup).
Plus `last_tick` + `tick_note` top-level. The brain owns this file — humans
and other agents may ADD items but should not rewrite state; write your own
dated memory instead and the brain will merge.

To hand the brain work: write a serena memory or edit the ledger adding an
item with `state: actionable` + a pointer to the relevant skill lane.

## Files

- `scripts/meta_brain_tick_win.py` — deployed to
  `C:\Users\tbaltzakis\scripts\meta_brain_tick_win.py`, spawned by schtasks
  `MetaBrainTick` every 2h at :23. Windows-primary lane: direct
  `node.exe + devin.js` spawn (never the `devin.cmd` batch shim), stdout to a
  file (never PIPEs), hidden process flags, tree-kill timeout, positive-auth
  check, quota breaker, cross-lane slot claim. Never invoke it through a
  visible cmd/PowerShell wrapper.
- `scripts/meta_brain_tick.sh` — deployed to `~/scripts/meta_brain_tick.sh`.
  WSL-backup lane with flock, devin-binary resolution, positive-auth check,
  `timeout 1500`, quota circuit breaker (12h backoff file on out_of_quota),
  cross-lane slot claim, TG on hard failure. Cron: `25 */2 * * *` (two
  minutes after Windows so the primary normally wins the slot claim).
- `scripts/meta_brain_tick.prompt.md` — the brain's standing orders, deployed
  alongside both wrappers. Each wrapper prefers the deployed copy and falls
  back to the repo copy.
- `scripts/meta_brain_status.py` — cross-lane health verdict ARMED / STALE /
  BACKOFF / DEAD, `--json`, `--alert` (TG #ops on real problems). It aggregates
  the Windows-primary schtasks state, WSL-backup cron state, the shared
  Windows-hosted claim/backoff dir, and legacy lane-local logs/output. One
  lane missing or uninspected is a redundancy warning, not estate death, when
  the sibling lane is armed and fresh.
- `scripts/serena_mem_sync.py` — deployed to `C:\Users\tbaltzakis\scripts\`,
  schtasks `SerenaMemSync` every 30 min. Union-syncs the two divergent
  `.serena/memories` stores (Windows vs WSL — serena `write_memory` lands in
  EITHER); newest-mtime-wins conflicts, no deletions. Drift across two sync
  passes = a finding. See `docs/ops/reporting-orchestration.md` § parity.
- `scripts/serena_memory_git_sync.py` — the WSL git-propagation lane for
  the canonical memory store, deployed to `~/scripts/serena_memory_git_sync.py`.
  Cron: `9,39 * * * *` with `--reconcile`, after the Windows↔WSL file-parity
  pass. Serialized by flock; uses path-limited memory staging plus
  `git commit --only` so unrelated non-memory dirt is explicitly left
  untouched, refuses memory deletions, runs the plaintext memory-secret gate,
  buffers memory-only commits locally, three-way-merges the local memory
  state into a fresh detached upstream worktree branch without clobbering
  upstream memory changes (`serena/memory-git-sync-*`; reuses an open sync
  PR; conflicting simultaneous edits hard-stop for review), verifies pushes with
  `git ls-remote`, opens/updates one batched PR, and arms squash auto-merge
  with `--match-head-commit` pinned to the verified head.
  `--status` is read-only; `--dry-run` is non-writing; `--reconcile` performs
  only the guarded post-merge ff-only/empty-range-rebase path with a backup
  branch plus double clean-tree verification. Never deletes memories and never
  pushes master. Log: `~/logs/serena-memory-git-sync.log`.
- Sister lane `report-orchestration-ops` — the standing
  `reporting-estate-orchestration` item's verify tool
  (`report_estate_check.py`), datalake gate, and lane-routing table.

## Operating rules (inherited, absolute)

- correctness-over-speed; FREE models for all delegated tasks; FREE TIER ONLY
  on all platforms; never rotate the Meta password; never push to master
  directly; never reset-hard the shared dirty checkout.
- Human gates (passkey tap, CAPTCHA, filming, money decisions) are never
  hammered — surfaced once per state change with the ONE exact owner action.
- Max 3 delegations per tick, 20min tick budget, subagents <=12min each.

## Verification / debugging

- `python3 ~/scripts/meta_brain_status.py` — aggregated cross-lane verdict;
  don't conclude death from one missing lane, digest, or artifact while the
  sibling lane is armed/fresh (IDLE ticks are silent by design).
- Canonical shared state/log (post-arbitration wrappers):
  `C:\Users\tbaltzakis\.local\state\meta-brain\` visible in WSL as
  `/mnt/c/Users/tbaltzakis/.local/state/meta-brain/` — claims, quota backoff,
  `meta-brain-tick.log`, `last-tick-out.txt`.
- Legacy lane artifacts still counted by status: WSL `~/logs/meta-brain-tick.log`
  + `~/.local/state/meta-brain/last-tick-out.txt`; Windows
  `C:\Users\tbaltzakis\logs\meta-brain-tick.log`; scheduler truth:
  `Get-ScheduledTaskInfo MetaBrainTick`.
- Validate a lane manually only when no tick is active:
  `bash ~/scripts/meta_brain_tick.sh` or
  `pythonw.exe C:\Users\tbaltzakis\scripts\meta_brain_tick_win.py`. The
  cross-lane claim still applies — never bypass it to run concurrent brains.
- Wrappers default to `--permission-mode dangerous` because a headless tick
  cannot answer confirmations; override with `META_BRAIN_PERMISSION_MODE`.
  The prompt treaty is the behavioral boundary (no destructive operations,
  no docker restart ownership, no master pushes).
- If `devin auth` dies in WSL: `devin auth login --force-manual-token-flow`
  one-time. The Windows lane can continue meanwhile; if Windows auth dies,
  repair it with `devin auth login` on the host.

## Cost anatomy

Each tick = one local headless Devin session on a FREE model (swe-2-1-medium, verified against devin models 2026-12-12).
Subagents spawned inside inherit the free-model rule by prompt contract.
ACU consumption is the binding constraint — hence the quota breaker and the
2h cadence; do not tighten cadence without owner sign-off.
