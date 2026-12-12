# Meta-brain supervisor (in-stack)

**Scope.** This document covers the in-stack Celery `meta_brain` worker added
in PR #3545 and hardened by the observability follow-up. It is a bounded
supervisor over the funnel/publish/control-plane signals. The canonical
cross-estate meta-brain is the out-of-stack `meta-brain-ops` cron lane in
`.devin/skills/meta-brain-ops/`; it survives Docker/stack outages and owns
cross-estate delegation — including reporting orchestration and the
datalake-source gate (`docs/ops/reporting-orchestration.md`). The Celery
supervisor is subordinate to that lane and
must never become a second unrestricted driver.

**Agent-plane companions (2026-12-12).** The out-of-stack plane around the
`meta-brain-ops` tick is documented in the serena memory
`.serena/memories/meta-brain-architecture-2026-12-12.md`: the notify-brain
ingest sweep (`.devin/skills/notify-brain-ops`) that stages actionable items
into the ledger, the serena memory sync watcher, the report-orchestration
lane (`report-orchestration-ops`), and the engagement lanes
(comment-autoreply, inbox intent-triage, phone engagement). Those are skill
lanes, not Celery workers — they are out of scope for this document but
compose with it: this supervisor watches the data plane; they run the agent
plane. The notify-brain chain (surface → digest → ledger → tick → delegate)
was verified end-to-end with a live injected alert on 2026-12-12.

## Why it exists

The existing brains decide inside their own domains:

- `central_brain` chooses daily content/channel actions.
- `funnel_brain` chooses funnel cohort actions.
- `company_brain` remembers outcomes.
- `ops-agent` handles incident first response.
- `engineering_brain` (PR #3542) converts automation-exhausted incidents into
  agent-ready GitHub issues — the delegation layer one level above first
  response; `engineering-brain-sweep` runs every 30 min.

Before the supervisor, nothing watched whether those loops were themselves
starved. The Dec-11 incident class was a silent dependency failure: Docker/WSL
restart waves prevented funnel-sync from refreshing the projection, so every
downstream brain had nothing truthful to decide over.

## MAPE-K loop

| Phase | Implementation |
|---|---|
| Monitor | `app/services/meta_brain.py::collect()` — read-only SQL snapshot |
| Analyze | `analyze()` — pure per-domain classification |
| Plan | `decide()` — deterministic rules, no LLM |
| Execute | bounded idempotent requeue or Telegram escalation |
| Knowledge | `audit_logs` artifact + `funnel_decisions` rows + `company_brain.remember()` |

Cadence: `meta-brain-sweep` every 30 minutes at `:07` and `:37`, default
Celery queue. The task module is `app/worker/tasks/meta_brain.py`.

## Supervised domains

| Domain | Signals | States |
|---|---|---|
| `funnel_projection` | max `funnel_persons.updated_at` age | ok / degraded / starved |
| `linkedin_lane` | `lead_new` mass vs trailing-7d invite stamps | ok / stalled |
| `watchers` | enabled Celery watchers with consecutive failures | ok / error |
| `publish_pipeline` | team-scoped pending publish queue count + oldest age | ok / stalled |
| `accounts` | expired/revoked/error social accounts | ok / degraded |

## Decision kinds

| Kind | Actuation | Meaning |
|---|---|---|
| `meta_requeue_sync` | automatic | Requeue idempotent `run_funnel_sync` + `run_funnel_score` once inside cooldown |
| `meta_starvation` | escalation | Projection still starved after bounded requeue — infrastructure attention needed |
| `meta_lane_stalled` | escalation | Large lead mass but no LinkedIn invite-lane movement |
| `meta_watcher_fail` | escalation | Celery watchers cross the consecutive-failure threshold |
| `meta_publish_stuck` | escalation | Publish queue is pending and not draining for hours |

Cooldowns are read back from the supervisor's own `meta_*` decision rows, so
restarts do not reset dedupe. Automatic actuation is capped per sweep.

## Hard guardrails

- Automatic action is limited to idempotent requeues of existing monitor tasks.
- Never raises outreach/publishing pace.
- Never bypasses funnel approval gates.
- Never publishes content or mutates platform state.
- Human-shaped faults go to Telegram `#ops`; the brain does not improvise repairs.
- Every sweep leaves an artifact even when the system is healthy.

## Observability contract

Each sweep writes:

1. `audit_logs` row with `action='meta-brain-sweep'` and
   `resource_type='sweep'` — the workforce liveness artifact.
2. `funnel_decisions` rows for fired `meta_*` decisions, including outcome.
3. A compact company-brain memory (`source=meta_brain`) for recall. Memory
   failure is best-effort and never fails the sweep.

Read-only preview:

```bash
GET /api/v1/ops/meta-brain
```

The endpoint runs collect/analyze/decide without writing decisions and returns
current domain verdicts, hypothetical decision kinds, and the latest sweep
artifact timestamp/detail.

`scripts/workforce_audit.py` registers the worker as `meta-brain` with the
full agentic-BPM contract. The evidence query is the `audit_logs` artifact,
not task presence.

## Verification

Focused checks:

```bash
cd social-automation/backend
python -m pytest tests/unit/test_meta_brain.py tests/unit/test_ops_api.py -q
ruff check app/services/meta_brain.py app/worker/tasks/meta_brain.py app/api/ops.py tests/unit/test_meta_brain.py tests/unit/test_ops_api.py scripts/workforce_audit.py
```

Live checks after deploy:

```bash
docker compose exec -T social-worker-default   celery -A app.worker.celery_app inspect active_queues
python scripts/workforce_audit.py --governance | grep -A5 meta-brain
```

Then confirm recent artifacts in Postgres:

```sql
SELECT created_at, detail
FROM audit_logs
WHERE action='meta-brain-sweep' AND resource_type='sweep'
ORDER BY created_at DESC
LIMIT 3;
```
