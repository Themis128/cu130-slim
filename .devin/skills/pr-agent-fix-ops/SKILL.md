---
name: pr-agent-fix-ops
description: The PR agent-fix loop — watchers catch settled CI failures, a two-lane agent engine (headless devin session → bounded LLM patcher) fixes them unattended. Covers pr-ci-fix-watch.py detection, pr-agent-sweep.sh lane routing, pr-ci-agent-fix.py LLM patch+verify gate, the agent-fix-status.py dashboard, outcome taxonomy, quotas, and the PR_SWEEP_FORCE test hook. Use when a CI failure needs an agent fix, the loop looks dead, a pushed fix is wrong, or asking "does CI self-heal".
---

# PR agent-fix ops

The judgment layer of the PR treadmill. Deterministic crons handle the
routine layer (update-branch, auto-merge arm, dirty rebuild); this loop
handles failures needing semantic fixes — mypy errors, coverage gaps,
test failures, latent bugs the new tests expose.

## Architecture (five stages)

```
pr-ci-fix-watch.py (*/15 cron)        DETECT  settled failures per head sha
  → TG #ops alert + log tails                  ALERT  once per run id
  → dispatch_agent_sweep()                     DISPATCH
pr-agent-sweep.sh (flock-guarded)     ROUTE   cheap gh pre-check → lane
  → lane A: devin --print (full agent)    or
  → lane B: pr-ci-agent-fix.py          FIX   classify → LLM diff →
                                              worktree gate → push
```

- **Detect**: `failed_runs_for_sha` accepts runs `updated_at <= now-10min`
  (settle window — correct is `<=`; an inverted `>=` silently dead-ended
  every dispatch Nov 10–30). Requires non-draft PR, same-repo head.
- **Alert**: once per workflow run id → TG #ops with failing job names +
  log tails. Mechanical fixes (ruff/alembic) still handled in-place first.
- **Route**: `pr-agent-sweep.sh` — flock, `GH_TOKEN` from
  `~/.git-credentials`, pre-check scans cu130-slim + cloudless.gr +
  devoptimizer for open non-draft PRs with DIRTY state or failing checks.
  No work → exit 0, no agent spawned.
- **Lane A**: `devin --print` + `pr-agent-sweep.prompt.md` — richest
  (full repo/tool access). Chosen only on **positive auth evidence**:
  `devin auth status` exits 0 even when logged out — must grep output
  for "not logged in" absence.
- **Lane B**: `pr-ci-agent-fix.py` — bounded LLM patcher. Gemini
  `gemini-2.5-flash` primary (`GEMINI_API_KEY`, override model via
  `GEMINI_AGENT_MODEL`), Anthropic fallback. `ANTHROPIC_API_KEY` in
  .env is currently dead (401) — do not rely on it as primary.

## Lane B pipeline (per failed run)

1. **Classify** log bundle → `mypy` / `coverage` / `pytest` / `other`.
   `other` → TG #ops escalation, no LLM call (don't guess).
2. **Bundle** → extract `path:line` refs from logs, pull named source
   files from the checkout (cap MAX_DIFF_LINES context) — structured
   context, not raw-log forwarding.
3. **Patch** → LLM returns ONE fenced ```diff; applied via
   `git apply --check` in a detached worktree
   (`~/.worktrees/pr-ci-agent-fix/<sha>`) — never the main checkout
   (agent-collision rule).
4. **Verify gate** (all must pass before push): py_compile touched
   files → targeted pytest on touched/failed tests → mypy signature-
   gone for mypy class → backend ruff.
5. **Push** → `x-access-token` credential.helper to the PR branch
   (same-repo heads only, never master, no force-push) → TG #ops
   outcome report.

## Bounds (deliberate — do not loosen casually)

- 2 attempts/PR/day (`attempts["YYYY-MM-DD:PR#"]`), one attempt per
  workflow run id (`attempted[rid]`), 500-line diff cap, flock-serialized.
- Same-repo branches only — fork PRs never get pushed to.
- Pushes go to the contributor's PR branch directly (auto-apply, not
  suggestion-mode) — justified because the verify gate runs the actual
  checks and every outcome is TG-reported; revisit to suggestion-first
  if a pushed fix ever lands green-but-wrong.

## Outcome taxonomy (state.json `attempted[rid]`)

`pushed` · `verify-fail` (gate caught a bad patch — correct rejection) ·
`apply-fail` (LLM diff didn't apply) · `llm-none` (no usable diff) ·
`unclassified` (other class → alerted) · `no-logs` · `error` (git/API).
Anything not `pushed` still produced a TG #ops note — the loop
degrades to alerting, never silent.

## Tools

- `~/scripts/agent-fix-status.py` — one-glance health: watcher liveness
  (stale >20min), lane selected + LLM provider, outcome tally, today's
  quota use, verdict `ARMED-A` / `ARMED-B` / `DEGRADED`. `--json`
  machine-readable; `--alert` TG #ops on real problems (lane-B-only is
  a note, not an alert). Run it before concluding the loop is dead.
- `PR_SWEEP_FORCE=1 bash ~/scripts/pr-agent-sweep.sh` — bypass the
  empty-queue pre-check to exercise lane selection live.
- Logs: `~/logs/pr-ci-fix-watch.log`, `~/logs/pr-agent-sweep.log`,
  `~/logs/pr-ci-agent-fix.log`. State: `~/.local/state/pr-ci-{fix-watch,
  agent-fix}/state.json`.

## Upgrade path

- `devin auth login --force-manual-token-flow` (one-time token paste)
  restores lane A — headless Devin sessions handle the `other` class
  and multi-file semantic fixes lane B declines.
- Single-shot → retry loop: lane B is one-shot per run id. Feeding the
  verify-gate failure log back for a second bounded attempt is the
  documented next iteration (LangGraph-style diagnose→patch→verify
  loop, still capped).

## Never

- Never auto-push to master or fork-head branches — same-repo heads only.
- Never loosen caps silently; a loop burning quota on a broken
  classifier looks identical to a working one until the tally is read —
  check `agent-fix-status.py` outcome counts, not just "pushed".
- Never remove the verify gate — it's the only thing between an LLM
  hallucination and the contributor's branch. `verify-fail` outcomes
  are the system working, not failing.
- Never treat `devin auth status` exit code as truth — output text only.
