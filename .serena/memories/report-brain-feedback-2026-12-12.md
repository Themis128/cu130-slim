# Report → brain feedback loop closed (2026-12-12)

Owner directive: all brains must be updated via all reports (daily, weekly,
monthly). Implemented in `app/worker/tasks/funnel_reports.py` — new
`_journal_report(key, report)` runs inside `send=True` report executions
(after `_send`, alongside the Nextcloud archive + Slack/TG mirrors) and
writes one `company_brain.remember()` doc per team:

- doc_id: `funnel-report-<key>-<Athens-day>` — upserts, same-day reruns
  replace instead of stacking
- metadata: `kind=funnel_report`, `report=<key>`, `day`, `emailed`
- body: report.to_text() capped at 6000 chars (remember's embed bound)
- best-effort: journal failure never breaks report delivery; gated by
  `company_brain_enabled()`

Coverage: every BUILDERS key — exec_digest (daily 07:45), lead_pulse,
attribution (on-demand), content_weekly (Mon), funnel_monthly (1st).
Consumers: central_brain daily plan + funnel_brain sweeps + any
company_brain.recall caller now see the latest report state.

PR: #3658. Tests: test_run_report_journals_each_team_brain +
journal-failure no-break test in test_funnel_reports_cov.py (3 passed).
Skill doc updated: funnel-reports-ops (.devin + new .cursor mirror).
