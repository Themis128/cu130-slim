# In-stack meta_brain service architecture (2026-12-11, PR #3545 + #3547)

## What it is

`social-automation/backend/app/services/meta_brain.py` — a MAPE-K supervisor
one level above the funnel brain and central brain. Beat: `meta-brain-sweep`
every 30min (crontab `7,37 * * * *`), task `app.worker.tasks.meta_brain.run_meta_brain`,
routed to the `default` queue. PR #3545 merged 16:49 UTC; fleet extended it
in #3547 ("close observability and governance loop", merged 17:20 UTC).

## Why it exists

Dec-11 infra chaos (WSL boots, Docker Desktop engine restarts, deploy waves)
starved funnel-sync/funnel-score for 26h. Every brain sat idle and
"healthy-looking" while the projection went 19h+ stale. Nothing watched the
watchers — this is that layer.

## MAPE-K legs

- **SENSE** — projection freshness (funnel_persons max updated_at), lead mass
  + lane activity stamps, celery watcher consecutive failures, publish-queue
  depth/drain, social_accounts health, plus its own `funnel_decisions` log
  for cooldown state.
- **ANALYZE** — per-domain classification: ok / degraded / starved / stalled / error.
- **PLAN** — deterministic `meta_*` decision kinds written to the **reused**
  `funnel_decisions` table (deliberate: no migration; approval tokens, the
  proof-watch lane, and outcome stats all work uniformly across brains).
- **EXECUTE** — bounded auto-actuation: ONLY idempotent requeues of
  funnel-sync / funnel-score. Everything human-shaped escalates to Telegram
  #ops. Cooldowns derive from the decision log — it cannot spam.
- **LEARN** — every sweep journals a compact summary to `company_brain.remember`.

## Key rules

- Projection starved >150min → auto-requeue monitor tasks once per 3h window.
- Still starved after requeue → escalate "infrastructure, not funnel logic"
  instead of hammering.
- Starvation of the monitor leg = infrastructure signal, never a funnel-code
  conclusion.

## Naming collision — THREE meta-brains now, different layers

- **`.devin/skills/meta-brain-ops`** (PR #3546): the cron/schtasks-spawned
  headless Devin tick every 2h — an *agent-fleet* orchestrator reading the
  serena ledger. Runs OUTSIDE the stack on Windows (see meta-brain-built memory).
- **`app/services/meta_brain.py`** (PR #3545, this one): the *in-stack*
  supervisor over the funnel/central brains — DB-level, 30min cadence,
  decisions in `funnel_decisions`.
- **engineering-brain #3542 / infra meta_brain #3544**: incidents brain and
  wake/sleep advise — sibling domain supervisors.
When documenting or debugging, qualify which one. They compose: the service
watches the data plane; the tick watches the agent plane.

## Gotchas when editing

- Decisions use `FunnelDecisionStatus.done/failed/proposed` enum members, not
  strings — string comparisons silently fail.
- Tests: `tests/unit/test_meta_brain.py` (54 tests, 100% line coverage — CI
  gate is 99% line / 95.3% branch).
- Never write python patches via nested `wsl bash -lc` heredocs: backticks and
  `$_` get eaten by multi-layer quoting (bit twice this session). Write files
  via UNC paths (`\\wsl.localhost\Ubuntu-24.04\...`) instead — BUT note CRLF
  line endings get written; `sed -i 's/\r$//'` before executing in bash.
- UNC writes to some dirs (~/scripts) fail with ENOENT through the 9p bridge;
  write to /tmp then `cp` inside WSL.
- Worktree `/tmp/meta-brain` — /tmp does not survive WSL reboots.

## Related

- `postgres-torn-wal-stop-grace-2026-12-11` — the infra root cause this brain detects downstream of
- `nurture-lane-resilience-2026-12-10` — silent-death class it generalizes
- `meta-brain-built-2026-12-11` — the tick orchestrator (complementary layer)
