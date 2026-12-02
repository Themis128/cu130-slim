# funnel-proof-ops

Classify the funnel/Mautic/PR state as **active incident**, **proof-pending**, or **OK** without confusing missing evidence with breakage.

Use when asking:

- "is everything OK?"
- "is this an active incident or just unfinished CI/proof?"
- "did the funnel brain prove itself yet?"
- "which PRs are actually blocking the funnel work?"

## Why this exists

Detailed doctors intentionally surface raw evidence. After a deploy or container recreate, worker logs can be empty even though the database projection is fresh; likewise, a PR can be blocked only because scans/builds are queued. Those are **unfinished proof**, not automatically incidents.

This skill adds a conservative verdict layer:

- **active-incident** — a hard artifact is failing: core container down/unhealthy, projection missing/stale, Mautic API broken/installer-redirected, or daily-brain evidence absent long after its expected sweep.
- **proof-pending** — core artifacts are healthy, but CI is still queued/running or the next 06:45 Athens brain sweep has not yet proven itself.
- **ok** — runtime artifacts and proof points are green.

## Tools

### Funnel/runtime proof

```bash
python3 .devin/skills/funnel-proof-ops/scripts/funnel_proof.py
python3 .devin/skills/funnel-proof-ops/scripts/funnel_proof.py --json
```

Checks:

1. Core containers: `social-api`, `social-worker-default`, `celery-beat`, `social-postgres`, `mautic`, `mautic-cron`. Container state uses direct `docker inspect` because `docker ps` can transiently return an empty inventory during Docker Desktop/WSL vsock flaps.
2. Projection artifacts: `funnel_persons` count/freshness, today's stage snapshot rows, decision counts.
3. Mautic API shape through the `social-api` container: 200 JSON vs installer redirect/failure.
4. Recent worker evidence for sync/score/brain task completion.
5. The Europe/Athens 06:45 daily-brain expectation window.

Exit codes:

- `0` — OK
- `1` — proof-pending/degraded
- `2` — active incident
- `3` — probe error

### PR proof

```bash
python3 .devin/skills/funnel-proof-ops/scripts/pr_proof.py
python3 .devin/skills/funnel-proof-ops/scripts/pr_proof.py --json
```

Reads open PR check rollups through `gh` and separates:

- actionable failures (`validate`, `secret-scan`, `ruff`, `test`, `integration-test`, etc.)
- advisory/scan noise (`Trivy`, container scans, dependency scans, Sonar/CodeQL/review/codecov)
- queued/in-progress proof
- strict branch-state blockers

It never mutates PRs. Use `pr-sweep-ops` after this if the verdict is actionable or branches need update/rebuild.

## Interpretation contract

Do not say "all OK" unless `funnel_proof.py` is `ok` **and** `pr_proof.py` has no actionable risk. If funnel proof is `proof-pending`, say exactly which proof is pending. If either tool reports `active-incident` or `actionable-failure`, inspect the detailed doctor/job log before making changes.

## Post-sweep watcher

`funnel-brain-proof-watch` runs daily at 07:20 Europe/Athens, after the 06:45 brain sweep margin. It is deliberately read-only: it counts today's `funnel_decisions`, writes an `audit_logs` artifact, and alerts `#ops` if the sweep is silent. It never re-queues `run_funnel_brain`, because dispatch can send real nurture mail.

## Safety

- Read-only. Does not queue Celery tasks, send mail, mutate Mautic/CRM, update PR branches, or print secrets.
- Absence of decision rows before the next 06:45 Athens sweep is a proof gap, not a reason to manually run `run_funnel_brain`.
- Scan failures are not automatically ignored forever; they are classified separately so a human can decide whether they are truly advisory.
