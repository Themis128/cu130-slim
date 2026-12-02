# Funnel Brain Architecture (2026-12-01, PR #2962)

Autonomic decision loop over the marketing funnel. Complements
`docs/funnel-media-architecture.md` (which covers the lead-in spine:
survey → lead → EspoCRM → nurture). This doc covers the **brain** that
watches the whole funnel and decides what to do next.

## Pattern lineage

The brain is a **MAPE-K autonomic loop** (IBM, 2003) wrapped around a
**CQRS read projection**:

| MAPE-K | Implementation |
|---|---|
| Monitor | `funnel_state.rebuild()` — hourly projection of `funnel_persons` + `funnel_stage_snapshots` inside `funnel-sync` |
| Analyze | `funnel_brain.collect()` — cohort queries over the projection |
| Plan | `funnel_brain.decide()` — pure rule engine, caps, dedupe |
| Execute | `_dispatch_*` — reversible kinds only, routed through existing gated executors |
| Measure | `funnel_brain.collect()` rolls up 14d `funnel_decisions` outcomes into `decision_stats`; `funnel_persons.score_tier` bands the projection |
| Learn | `decide()` escalates a cohort instead of re-dispatching a kind after ≥3 dispatches with zero measured effect |
| Knowledge | `company_brain.remember()` journal + `funnel_decisions` rows + stage snapshots |

Governance follows the **agentic-BPM** contract (Vu et al., arXiv:2504.03693;
`.devin/skills/agentic-bpm/`): deterministic sweeps run autonomously,
irreversible/external-send decisions stay `proposed` for a human. No LLM in
the loop — every decision is auditable rules + data.

## Data model (Phase 0 — `f0a1b2c3d4e5`)

EspoCRM / Postgres / Polar stay authoritative; these tables only project.

- `funnel_persons` — one row per resolved human per team.
  `person_key` dedupe: email > espo_lead > handle. Columns: `stage`
  (highest-wins), `lane`, `score_tier`, `email_status`, `is_test`,
  `is_owner`, `do_not_contact`, `local_lead_id`, `nurture_next_due`,
  `last_inbound_at`, `espo_lead_id`, …
- `funnel_stage_snapshots` — daily headcount per stage (unique
  `team_id+snapshot_date+stage`) → week-over-week deltas, conv rates.
- `funnel_decisions` — decision log; one row per `(kind, cohort, sweep_day)`
  after dedupe. `status`: proposed → approved/rejected → done/failed;
  `requires_approval`, `priority`, `est_sends`, `payload`, `outcome`.

## SENSE → PLAN (`app/services/funnel_brain.py`)

`collect()` builds a `FunnelSnapshot` with cohorts:

| Cohort | Meaning |
|---|---|
| `nurture_due` | `lead_nurtured`/`engaged` persons past `nurture_next_due` |
| `nurture_unenrolled` | funnel persons with no `leads` row → unreachable by `nurture_sweep` |
| `linkedin_only` | leads reachable only via LinkedIn (no email) |
| `proposal_stuck` | `AgencyProposal` drafts >48h |
| `audit_stuck` | `AgencyAudit` pending/running too long |
| `survey_pending` | survey leads never converted |
| `unsub_bounce_spike` | spike in bounced/complained/unsub email status |
| `send_silence` | nurture recipients pending but nothing sent |
| `won_lifecycle` | `won` persons needing lifecycle follow-up |

`decide()` is a pure function over the snapshot:

- **Caps**: `MAX_DISPATCHES=10`, `MAX_EST_SENDS=80` per sweep.
- **Dedupe**: skips (kind, cohort) already logged today in
  `funnel_decisions`.
- **Guardrails at collection**: `is_test`, `is_owner`, `do_not_contact`,
  suppressed/bounced filtered before a person can enter a cohort.
- **Approval split**: `requires_approval=True` for `nurture_enroll`,
  `human_gate`, `escalate` (new audiences / irreversible); `False` for
  `nurture_wave`, `suppression_add`, `segment_sync`.

## DISPATCH (Phase 3)

Reversible kinds auto-dispatch through existing gated executors
(`dispatch_enabled` setting gates the whole lane; observe mode logs
`mode="observe"` outcomes instead):

| Kind | Executor |
|---|---|
| `nurture_wave` | `nurture_sweep` for the cohort's due persons |
| `suppression_add` | `email_suppressions` for bounced persons |
| `segment_sync` | Mautic segment sync |
| `nurture_enroll` | creates `leads` rows (`form=funnel_enroll`) — **approval-gated** |

## Approval lane (Phase 4)

`proposed` decisions are surfaced on three channels, all converging on
`resolve_decision()` in `app/services/funnel_brain.py`:

- **Telegram**: inline keyboard `fd:<decision_id>:<a|r>` via
  `approval_markup()` → `app/api/telegram.py` callback handler.
- **ntfy push**: `approval_ntfy_actions()` — ≤3 http actions with HMAC
  tokens (`make_decision_action_token`, TTL `ACTION_TOKEN_TTL_S`, secret
  `FUNNEL_DECISION_ACTION_SECRET` falling back to `JWT_SECRET_KEY`).
- **Admin API**: `GET/POST /api/v1/funnel/decisions*` +
  `GET /api/v1/funnel/decision-actions/{token}` in `app/api/funnel.py`.

`resolve_decision()` refuses already-resolved rows; reject → `rejected`,
approve → dispatch or `done`/`acknowledged` for `human_gate`.

## Score + measure/learn (Phase 5)

- `funnel_state._score_tier()` assigns every projected person a
  deterministic `hot`/`warm`/`cold` band (stage base + recency, touch,
  reachability and attribution signals; hot ≥65, warm ≥35 — same cut-offs
  as `crm_lifecycle`). `funnel-sync` upserts it hourly.
- `funnel_brain.collect()` adds `score_counts` and `decision_stats`: a
  14-day rollup per `kind:cohort` of decisions, dispatches, effective
  outcomes, failures and awaiting-approval rows.
- `_outcome_effective()` defines "effective" per kind — e.g. `nurture_wave`
  needs `sent > 0`, `suppression_add` needs `added > 0`, `segment_sync`
  needs `rc == 0`, `nurture_enroll` needs `linked > 0`.
- `decide()` learns: after ≥3 dispatches with zero effective outcomes for
  the same `kind:cohort`, the sweep emits an `escalate` decision instead of
  blindly re-dispatching (`suppression_add`, `segment_sync`).
  `nurture_wave` aggregates its cohorts because one sweep serves all of
  them, then escalates each still-due cohort instead of re-dispatching.
  The journal records `Prior decisions (14d): x/y dispatches effective`.

## Schedule (`app/worker/celery_app.py`)

- `funnel-sync` — hourly `:20`; rebuilds projection + stage snapshots.
- `funnel-score` — hourly `:15`.
- `funnel-brain-daily` — `FUNNEL_BRAIN_HOUR:FUNNEL_BRAIN_MINUTE` (06:45
  Athens default), after `central-brain-daily` (06:30).
- `funnel-audit` — Wed 08:00, weakest-link report to Slack.
- Channel: Slack `Cloudless Funnel` ("Funnel channel online" post on first
  run) + ntfy pushes for approval requests.

## Ops notes

- Deploy: backend image build → `deploy/socialauto-standalone` compose.
  The brain is absent from older images — check `funnel_brain.py` exists
  in the running container before assuming sweeps run.
- Verify a sweep: `funnel_decisions` rows for today's `sweep_day`,
  `company_brain` journal entries, Slack channel post.
- Battle-tested 2026-12-01 against live DB (observe-safe): collect →
  decide → dedupe → dispatchers → token sign/verify → resolve — all green.
- Known-live proposed decisions at merge time: `proposal_stuck`
  (2 drafts >48h), `linkedin_only` (179 leads) — actionable via the new
  approval lane once deployed.

## Operator tooling (2026-12-02)

Two repo-local doctors now separate brain/projection health from integration
failure:

```bash
python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py
python3 .devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py
```

- `funnel-brain-ops` is read-only: container/API-route/projection freshness,
  Celery registration + beat entries, recent per-leg sync evidence, approval
  secret presence (values never printed), and an optional pure
  `collect()+decide()` preview. It never queues `run_funnel_brain`.
- `mautic-doctor-ops` diagnoses the installer-redirect/config-volume failure
  class. Default mode is read-only; `--fix-config` is an explicit repair mode
  that backs up `local.php` before writing a minimal config.

First live baseline (2026-12-02): brain wiring green (785 projected persons,
same-day snapshots, all funnel tasks/beat entries registered, approval signing
configured), but the loop was not yet proven end-to-end because the deploy
happened after the 06:45 Athens sweep and the Mautic leg was down. Read-only
preview produced four decisions (two approval-gated); it was not executed
because two `nurture_wave` candidates would have produced real sends.

Operational rule: `funnel_state_rc=0` plus a healthy projection does **not**
mean the monetization loop is healthy if `mautic_rc!=0`. Treat each sync leg
as its own service-level indicator.

Resolution note: later on 2026-12-02 the Mautic config repair was executed
with `mautic_doctor.py --fix-config`; API probes returned 200, and the 20:20
UTC hourly sync then proved all legs green (`mautic_rc=0`, `lake_rc=0`,
`dbt_rc=0`, `funnel_state_rc=0`). The incident root cause was not Mautic
itself but volume topology: docker-mautic declares config/logs/media as image
volumes, so compose must mount explicit named volumes over those paths or a
container recreate can silently replace `local.php` with the stock installer
template. `mautic-doctor-ops` now includes a `volume_persistence` check for
that regression class.

A related data-quality boundary: the first green sync read 726 EspoCRM leads
but only 21 were email-bearing and syncable; 700 leads have no email address.
Mautic contact count is therefore a measure of the emailable CRM subset, not
total funnel demand.
