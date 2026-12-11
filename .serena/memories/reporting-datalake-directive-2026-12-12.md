# Reporting must use the cloudless.gr datalake pipelines — owner directive 2026-12-12

ALL reports must source their data-driven insights through the cloudless.gr
datalake pipelines — not ad-hoc queries, not static heuristics. Pairs with
`mem:reporting-via-cloudless` (surfaces) and `mem:reporting-orchestration-2026-12-12`
(meta-brain owns orchestration).

## The canonical chain (celery beats, Athens cadence)

1. `devapps-sync` (6h :05) — live dev-app health/insights/demographics/quota
   → `analytics_events`.
2. Swetrix site-traffic ingest (~6h :08) — cookieless top-of-funnel →
   `lake/site-traffic/`.
3. `export-datalake` (6h :10) — Postgres → R2 snapshots
   (`lake/socialauto-devapps/*`, `socialauto-channel-actions/*`).
4. `datalake-insights-sweep` (6h :20) — `build_signals`/`apply_signals`
   persist `AnalyticsEvent(type="datalake_signals")` that ride the next
   export into the gold layer.
5. Site ETL `materialize-datalake-snapshots` (cloudless.gr) — gold report
   sections.
6. `devapp-channel-actions` (6h :30) → `schedule_report_actions` — actions
   and per-channel posts derived FROM the lake.
7. `datalake_executor.execute_actions` + `datalake_reward_sweep` —
   action/reward loop.

## The gate this creates

- A report whose numbers did NOT come through this chain is a finding:
  delegate to `funnel-reports-ops` (report builders) or the
  `datalake-insights` lane to rewire the section onto lake data.
- Never fabricate metrics; an unhealthy/stale stage produces a
  health/remediation line, not invented numbers.
- Meta-brain per-tick: verify the 6h chain fires (a stale stage stalls
  every downstream report) and that report sections trace to lake data.
