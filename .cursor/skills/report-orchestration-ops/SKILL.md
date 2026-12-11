---
name: report-orchestration-ops
description: The reporting orchestration lane the meta-brain owns — the standing ledger item `reporting-estate-orchestration`, its verification tool `report_estate_check.py`, the datalake-source gate (all reports must draw insights through the cloudless.gr datalake chain), and the lane-routing table for stale/missing/wrong reports. Use when the brain verifies the report estate per tick, when a report beat looks dead, when deciding which lane owns a report finding, or when adding a new report to the estate.
---

# Report orchestration ops

Owner directives (2026-12-12): the meta-brain **orchestrates and delegates**
reporting — it verifies the estate each tick and routes findings to owning
lanes; it never writes reports itself. And **all reports must source
data-driven insights through the cloudless.gr datalake pipelines** — see
memory `reporting-datalake-directive-2026-12-12`.

## One-command verification

```bash
python .devin/skills/report-orchestration-ops/scripts/report_estate_check.py [--json]
```

Prints a status table; each FAIL names the owning lane so a delegation
prompt can route without guessing. Exit 0 clean / 1 degraded / 2 checks
unverifiable. Read-only — never restarts, resends, or delegates.

| Check | What it proves | Lane on failure |
|---|---|---|
| BEAT | celery-beat up, canonically named, dispatching | celery-beat-ops / wsl-docker-doctor (hash name) |
| WORKERS | social-worker-reports + default healthy | social-stack-ops |
| DELIVERY | report-delivery-watch last pass <26h + rc=0 | report-delivery-ops |
| SERENA | .serena/memories parity Windows↔WSL | meta-brain-ops (SerenaMemSync) |

## The verify set the item covers

- **Funnel report beats** — `run_exec_digest` (daily 07:45 Athens),
  `run_content_weekly` (Mon 08:30), `run_funnel_monthly` (1st 09:00),
  `inbox_snapshot.run_inbox_snapshot` (6h :15) → `funnel-reports-ops`.
- **Delivery** — `report_delivery_watch.py` cron 45 10,14,20 EET already
  auto-resends once/day and alerts #ops on persistent misses; verify it
  runs, never duplicate its resends → `report-delivery-ops`.
- **Judgment lanes** — `daily-report-triage` (mailbox batch
  classification), `strategy-brief-triage` (brief trustworthiness).
- **Datalake chain** — `devapps-sync` 6h :05 → `export-datalake` 6h :10 →
  `datalake-insights-sweep` 6h :20 → site `materialize-datalake-snapshots`
  → `devapp-channel-actions` 6h :30 → `schedule_report_actions`. A report
  with non-lake numbers is a finding; a stale stage stalls everything
  downstream → `datalake-insights` / `funnel-reports-ops`.
- **Surface rule** (`reporting-via-cloudless`) — findings land on
  platform surfaces (company_brain + report lanes); session-log-only is
  not reporting.

## Delegation contract

Delegate ONLY on a confirmed stale/missing/wrong finding. Every prompt
names: goal, the lane (`.devin/skills/<lane>`), budget, done-evidence,
and the compact report-back contract. P3 TG on repairs, P2 only for
owner gates, silent when IDLE.

## Gotchas seen live

- Recreate-race hash names (`1deb…_celery-beat`) break name-keyed
  watchers: `docker rename` heals without a restart.
- `expires: 3300` on the datalake beats drops queued runs after a beat
  outage — a missed pass is LOST (next scheduled pass supersedes), so a
  down window during :05–:30 costs exactly one 6h pass, not a pile-up.
