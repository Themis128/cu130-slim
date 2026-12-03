# funnel-brain-ops

Operate the SocialAuto funnel brain as a **controlled self-adaptive system**,
not as a collection of disconnected funnel scripts. This skill is the live
operator layer for the MAPE-K architecture documented in
`docs/funnel-brain-architecture.md` and implemented by PR #2962.

Use it when asking: "is the funnel brain working", "why are there no
decisions", "can I trust the approval lane", "did the projection update", or
before manually touching `run_funnel_brain`.

## Research basis

The operating model is grounded in current self-adaptive-system guidance:

- MAPE-K = Monitor → Analyze → Plan → Execute over shared Knowledge
  (PyMAPE concepts: https://elbowz.github.io/PyMAPE/concepts/).
- Vrije Universiteit Amsterdam's MAPE-K design guidelines emphasize explicit
  sensors, monitoring strategy, historical knowledge, symptoms, plans, and
  controlled actuation rather than opaque one-shot automation
  (https://research.vu.nl/en/publications/mape-k-based-guidelines-fordesigning-reactive-andproactive-self-a/).
- RevOps operational practice adds stage ownership, explicit entry/exit
  criteria, freshness/error SLOs, exception queues, and change control. The
  external baseline examples (event-to-record minutes, attribution freshness)
  informed the checks below; they are references, not blindly imported targets.

## Local MAPE-K map

| MAPE-K component | SocialAuto surface | Evidence to inspect |
|---|---|---|
| Monitor | `funnel-sync` hourly, `funnel-score` hourly, funnel projection writer, cloudless.gr booking/conversion webhooks | worker logs, `funnel_persons.updated_at`, snapshots, `mautic_rc`/`funnel_state_rc` |
| Analyze | `funnel_brain.collect()` rollups: stage counts, cohorts, queues, caps, score tiers | read-only doctor preview; snapshot rows |
| Plan | `funnel_brain.decide()` deterministic decision candidates; PR #2971 adds outcome-learning escalation | `funnel_decisions` rows after the daily sweep |
| Execute | nurture/re-engagement/proposal dispatch paths, some approval-gated | decision outcomes, nurture mail logs, approval callbacks |
| Knowledge | `funnel_persons`, `funnel_stage_snapshots`, `funnel_decisions`, reports, EspoCRM/Mautic/lake projections | Postgres + report suite + datalake exports |

## Canonical doctor

Run from the repo host:

```bash
python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py
python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py --json
python3 .devin/skills/funnel-brain-ops/scripts/funnel_brain_doctor.py --no-preview
```

What it checks:

1. Core containers are up (`social-api`, `social-worker-default`,
   `celery-beat`, `social-postgres`).
2. Public funnel API surface is registered and auth-gated:
   `/api/v1/health` 200, `/api/v1/funnel/state` + `/decisions` 401/403,
   GET `/api/v1/funnel/conversion` 405.
3. Projection tables exist and are fresh: `funnel_persons`,
   `funnel_stage_snapshots`, `funnel_decisions`.
4. Celery task registration and beat entries are present.
5. Recent worker evidence: sync/score success, latest `mautic_rc`,
   latest `funnel_state_rc`, brain sweep evidence.
6. Approval-token signing surface exists without printing secrets.
7. Optional read-only `collect()+decide()` preview for the primary team.

The preview imports the production service inside `social-api` but does not
persist decisions and does not execute dispatches. It is deliberately not the
same as queueing `run_funnel_brain`.

## Initial operational thresholds

These are repo-local starting heuristics, informed by the research above and
by the actual hourly/daily cadence. Tune them after several days of data.

| Signal | OK | Warn | Fail |
|---|---:|---:|---:|
| `funnel_persons.max(updated_at)` age | ≤70 min | 70–130 min | >130 min or no rows |
| Today's `funnel_stage_snapshots` | present | missing after sync time | no projection rows |
| `funnel_state_rc` latest | 0 | — | non-zero |
| `mautic_rc` latest | 0 | non-zero (CRM leg degraded) | repeated + Mautic API down |
| `funnel-brain-daily` rows | present after 06:45 Athens | absent before first post-deploy sweep | absent after next sweep |
| Approval secret | `FUNNEL_DECISION_ACTION_SECRET` or JWT fallback set | — | neither set |
| Public funnel routes | correct 200/401/405 matrix | — | 404/502/connect failure |

## Interpretation guide

### `decisions=0` is not automatically a bug

`funnel-brain-daily` fires at **06:45 Athens**. If production was deployed or
restarted after that time, zero rows on day one are expected. Verify after the
next sweep. Do not manually queue the task just to make the row count move.

The durable silence detector is `funnel-brain-proof-watch` at **07:20 Athens**.
It counts today's `funnel_decisions`, writes its own `audit_logs` artifact, and
alerts `#ops` when the sweep produced no usable rows. It is read-only and never
re-queues the brain.

### `mautic_rc=1` means the funnel brain is not the primary failure

The hourly sync is multi-leg. In the verified 2026-12-02 incident,
`lake_rc=0` and `funnel_state_rc=0` while `mautic_rc=1`; the projection and
lake were healthy, but the CRM→Mautic leg failed. Use
`.devin/skills/mautic-doctor-ops/scripts/mautic_doctor.py` before changing
funnel-brain code.

### Approval lane is a control boundary

A decision row in `proposed` state is a safe parked exception. Approving it is
an actuation decision, not a cosmetic UI click. High-impact/irreversible kinds
must stay approval-gated; reversible low-volume nurture may auto-dispatch only
within caps.

## Hard safety rules

- **Never queue `run_funnel_brain` casually.** When
  `FUNNEL_BRAIN_DISPATCH_ENABLED=true`, a manual sweep can send real nurture
  mail. Prefer the read-only doctor preview.
- Never print `FUNNEL_DECISION_ACTION_SECRET`, `JWT_SECRET_KEY`, Mautic
  passwords, EspoCRM keys, or `.env` values.
- Do not "fix" low decision volume by disabling caps or approval requirements.
  Caps are part of the control system.
- Do not treat Celery `stats().total` as proof a periodic beat is still
  firing; use fresh artifacts and log evidence (same workforce-audit rule).

## Verified baseline — 2026-12-02

The first live doctor run after implementation reported:

```text
verdict: WARN
containers ok
api routes ok
projection ok: persons=785, snapshot_date=2026-12-02, projection age ~27m
decision_log warn: no decisions yet; next 06:45 Athens sweep is the proof point
celery registration ok
beat schedule ok: funnel-score :15, funnel-sync :20, brain 06:45, audit Wed 08:00
recent_execution warn: latest mautic_rc=1, funnel_state_rc=0, no brain sweep yet
approval_surface ok
```

This means the brain infrastructure is wired, but two proof points remain:
Mautic must be repaired and the next daily sweep must produce decision rows.

## Related skills

- `funnel-sync-ops` — hourly EspoCRM→Mautic + lake export backbone.
- `mautic-ops` — Mautic API/client details and basic operations.
- `mautic-doctor-ops` — installer-redirect/config-volume incident doctor.
- `funnel-reports-ops` — report builders and attribution chain.
- `agent-workforce` / `agentic-bpm` — cadence, evidence, governance contract.

## CLI approval lane (Telegram-free)

`scripts/funnel_decisions.py` lists and resolves `funnel_decisions` rows
through the SAME `resolve_decision()` the Telegram callback uses —
dispatchers included (`nurture_enroll` creates the missing Lead rows;
`human_gate`/`escalate` resolve as acknowledged). Copy in, then:

```bash
docker cp .devin/skills/funnel-brain-ops/scripts/funnel_decisions.py social-api:/tmp/
docker exec social-api python3 /tmp/funnel_decisions.py list          # proposed only
docker exec social-api python3 /tmp/funnel_decisions.py list --all
docker exec social-api python3 /tmp/funnel_decisions.py approve b7879399 --note "approved by owner via CLI"
```

Verified 2026-12-03: approved `nurture_enroll` + `human_gate` this way —
both flipped `proposed`→`done` with dispatch results recorded in
`outcome`. Use when Telegram is inconvenient or when remediating a
backlog of proposed decisions. The API endpoints
`POST /api/v1/funnel/decisions/{id}/approve|reject` also exist
(admin-auth) — this CLI is the no-token path.
