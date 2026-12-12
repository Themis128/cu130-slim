# Reporting orchestration — meta-brain standing item

**Scope.** The out-of-stack meta-brain (`.devin/skills/meta-brain-ops`,
Windows `MetaBrainTick` schtasks every 2h + WSL cron backup) OWNS
reporting orchestration as the standing ledger item
`reporting-estate-orchestration` (state: actionable). Owner directives
2026-12-12: the brain *orchestrates and delegates* reporting — it never
writes reports itself — and every report's insights must come through the
cloudless.gr datalake pipelines. Skill: `report-orchestration-ops`.

## Per-tick verification

```bash
python .devin/skills/report-orchestration-ops/scripts/report_estate_check.py [--json]
```

Read-only status table; each FAIL names the owning lane for the
delegation prompt. Exit 0 clean / 1 degraded / 2 unverifiable.

| Check | Proves | Lane on failure |
|---|---|---|
| `BEAT` | celery-beat up, canonically named, dispatching due tasks | celery-beat-ops / wsl-docker-doctor |
| `WORKERS` | social-worker-reports + social-worker-default healthy | social-stack-ops |
| `DELIVERY` | `report_delivery_watch` last pass <26h and rc=0 | report-delivery-ops |
| `SERENA` | `.serena/memories` Windows/WSL parity plus guarded git propagation | meta-brain-ops |

## Verify set

- **Funnel report beats** — `run_exec_digest` (daily 07:45 Athens),
  `run_content_weekly` (Mon 08:30), `run_funnel_monthly` (1st 09:00),
  `inbox_snapshot.run_inbox_snapshot` (6h :15) → `funnel-reports-ops`.
- **Delivery** — `report_delivery_watch.py` cron 45 10,14,20 EET already
  auto-resends once/day and alerts #ops on persistent misses; verify it
  runs, never duplicate resends → `report-delivery-ops`.
- **Judgment lanes** — `daily-report-triage` (mailbox batch),
  `strategy-brief-triage` (brief audit) — delegated only when a judgment
  pass is needed.
- **Surfaces** (`reporting-via-cloudless`) — findings land on platform
  surfaces (company_brain + report lanes); session-log-only is not
  reporting.

## Datalake gate

Every report's data must flow through:

```
devapps-sync (6h :05) → export-datalake (6h :10)
  → datalake-insights-sweep (6h :20) → site materialize-datalake-snapshots
  → devapp-channel-actions (6h :30) → schedule_report_actions
```

A report carrying non-lake numbers is a finding to delegate; a stale
stage stalls every downstream report. Metrics are never fabricated.

## Serena memory store parity

The serena MCP `write_memory` non-deterministically lands in either the
Windows store (`C:\Users\tbaltzakis\cu130-slim\.serena\memories`) or the
WSL store (`~/cu130-slim/.serena/memories`) — they are separate
directories, not one file. `serena_mem_sync.py`
(`scripts/serena_mem_sync.py` in meta-brain-ops, deployed to
`C:\Users\tbaltzakis\scripts`) runs every 30 min via schtasks
`SerenaMemSync`: union-sync, newest-mtime-wins conflicts, no deletions.
Drift persisting across two sync passes is a finding on the
meta-brain-ops lane.

File parity is not git synchronization. The WSL store is also the canonical
operational git store, so a second lane,
`.devin/skills/meta-brain-ops/scripts/serena_memory_git_sync.py`, runs from
WSL cron at `9,39 * * * *` with `--reconcile` against the deployed
`~/scripts/serena_memory_git_sync.py` copy. It buffers memory-only dirt
in the shared checkout with path-limited commits, three-way-merges the local memory state into a fresh upstream worktree branch
without clobbering upstream memory changes (`serena/memory-git-sync-*`), reuses one open batched PR, verifies pushes with
`git ls-remote`, and arms squash auto-merge pinned to the verified head.
Memory deletions, plaintext-secret scanner findings, and conflicting simultaneous edits of the same memory region are hard stops.
Non-memory dirty paths are logged and left untouched by propagation, while
reconciliation still requires a clean tree; the lane never pushes master and
never deletes memories.

Health commands:

```bash
python3 .devin/skills/meta-brain-ops/scripts/serena_memory_git_sync.py --status
python3 .devin/skills/meta-brain-ops/scripts/serena_memory_git_sync.py --dry-run
tail -20 ~/logs/serena-memory-git-sync.log
```

After a memory PR merges, local master reconciliation is only the script's
guarded `--reconcile` path: ff-only when possible, otherwise the documented
empty-range rebase with a backup branch and repeated clean-tree verification.
Manual `git pull`, `git reset --hard`, or branch reuse after squash merge is
not the lane.

## Delegation contract

Delegate ONLY on a confirmed stale/missing/wrong finding. Prompts name
the lane (`.devin/skills/<lane>`), budget, done-evidence, report-back
contract. P3 TG on repairs, P2 only for owner gates, silent when healthy.

## Gotchas seen live

- Recreate-race hash names (`1deb…_celery-beat`) break name-keyed
  watchers: `docker rename` heals without a restart.
- `expires: 3300` on the datalake beats drops queued runs after a beat
  outage — a down window during :05–:30 costs exactly one 6h pass.
