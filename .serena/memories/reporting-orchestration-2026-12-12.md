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

## 2026-12-12T00:35Z meta-brain verification outcome

- `report_estate_check.py` false UNVERIFIED rows were a tooling bug: hardcoded Windows UNC paths when executed in WSL. Fixed platform-aware in PR #3659, merged green. Post-fix estate truth: BEAT 116 due-tasks, workers healthy, delivery 5.7h rc=0, serena parity 121/121.
- Home-ops `report-watch.py` was a real dead watcher (cron entry lost around Dec 5), not obsolete; it complements report-delivery-ops. Cron restored at `*/30` and a manual run returned rc=0.
- report-delivery liveness has a known false-positive overnight window: 600m limit < 20:45→10:45 EET gap. Future small fix: raise to ~16h or heartbeat-touch the state.
