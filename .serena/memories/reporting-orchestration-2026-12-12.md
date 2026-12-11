# Reporting orchestration directive — 2026-12-12 (interactive Devin session, owner-requested)

Owner directive: the meta-brain must **orchestrate and delegate** reporting,
not just watch it passively. Added as standing ledger item
`reporting-estate-orchestration` (state: actionable, standing) in
`mem:meta-brain-ledger`.

## What this means in practice

- **Orchestrate**: each tick verifies the whole report estate — funnel
  report beats (`run_exec_digest` 07:45 Athens, `run_content_weekly`
  Mon 08:30, `run_funnel_monthly` 1st 09:00, `inbox_snapshot` 6h :15),
  the delivery watcher (`report_delivery_watch.py` cron 45 10,14,20 EET),
  and that reports actually reach their surfaces.
- **Delegate**: repairs and judgment work go to the owning lane, never
  done by the brain itself — `funnel-reports-ops` (missing/stale/wrong
  reports), `report-delivery-ops` (delivery gaps — it already auto-resends
  once/day, verify don't duplicate), `daily-report-triage` (mailbox batch
  classification), `strategy-brief-triage` (brief trustworthiness).
- **Report**: per `mem:reporting-via-cloudless`, findings land on platform
  surfaces (company_brain + platform report lanes); P3 TG on repairs,
  P2 only for owner gates. Delegation prompts follow the feedback
  contract (lane + budget + done-evidence + compact report-back).

## Boundaries

- A stale beat is a dead watcher — verify-only like any waiting item;
  delegation fires ONLY on a confirmed stale/missing/wrong finding.
- The brain orchestrates reporting; it does NOT generate report content —
  that stays with the in-stack beats and builders.
- No cadence change, no extra TG noise: IDLE verification stays silent.
