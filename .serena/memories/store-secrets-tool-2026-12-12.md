store_secrets.py resurrected after /tmp wipe (Dec 12 IDE error). FINAL design: ~/scripts/store_secrets.py is a multi-pair WRAPPER around the canonical .devin/skills/platform-cred-store-ops/scripts/cred_set.py — reads KEY=VALUE lines from stdin (never argv), calls cred_set.py KEY --value-stdin per pair (goes through POST /api/v1/secrets/{key} -> D1 -> Postgres -> container /app/.env + host .env mirror realignment + hash-parity verify). Exit codes: 0 all OK / 1 some failed / 2 no pairs or missing cred_set. /tmp/store_secrets.py is a runpy delegate stub (resolves stale refs; dies on next /tmp wipe harmlessly). LESSON: never leave operational scripts in /tmp — this box's /tmp gets wiped between sessions. Persistent homes: ~/scripts/ for host ops, .devin/skills/*/scripts/ for repo-tracked. One-off direct secret_store.set() scripts are redundant — cred_set.py is the canonical write lane.
## Orphaned-work recovery pattern (same day, engagement.py)

An uncommitted 83-line patch to app/worker/tasks/engagement.py (serena
amplification-review lane for gated reposts — the 103+28+34 expired-with-
zero-acted dead pipe) sat orphaned in the checkout, authored ~00:27 EET by
a subagent that never landed it. Recovered 2026-12-12: verified syntax +
70/70 engagement actor tests + ruff, committed as PR #3594
(feat/serena-repost-review, auto-merge armed) together with its companion
test file test_engagement_tasks.py (+88: fixture guard
ENGAGE_SERENA_REPOST_REVIEW=0 plus approve-promotes and reject-parks
tests; 95/95 task tests pass on the branch). Sweep lesson: git status on
master must be part of every watch pass — delegated subagents drop
completed-but-uncommitted work into the checkout and the tick does not
always harvest it.

## Concurrent-live-session rule (learned 2026-12-12 ~01:15 EET)

Two leftover-sweep agents can collide in the same checkout: one session
recovered orphaned subagent work (PR #3594) while a SECOND live Devin
session was actively building comment-auto-reply work — committing to
local branches and dropping files mid-flight. Rule: before touching ANY
uncommitted work in this checkout, check file mtimes — anything under
~10min old belongs to a live agent; leave it, use a worktree, and get out
of the way. Parallel work is the norm here; never assume the checkout is
idle.
