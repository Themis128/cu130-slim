---
name: pr-review-ops
description: Review PRs when GitHub Copilot review fails on quota — fetches the diff, runs local heuristics (secrets, debug leftovers, size), runs ruff on touched .py via social-api, posts the review body + APPROVE/COMMENT via gh api. Use when a Copilot "insufficient quota" email arrives.
---

# PR review ops (Copilot-quota fallback)

When `@Copilot` fails with "insufficient remaining quota", review it yourself:

  GH_REPO=owner/repo pr_review.py <PR#> [--approve] [--comment "note"]

The tool:
1. `gh pr diff` → stats (files, additions, deletions).
2. Heuristic scan: AWS/GitHub-looking secrets, `pdb`/`console.log`/`TODO` leftovers,
   `.env`/`*.pem`/`*.key` paths, oversized diff (>3k lines).
3. For touched `.py` under social-automation/backend: copies into `social-api`,
   runs `ruff check` (same as CI).
4. Writes a review body (findings + verdict) and posts it:
   `gh api repos/{repo}/pulls/{n}/reviews -F event=COMMENT|APPROVE`.
5. `--approve` only when zero findings; defaults to COMMENT so a human can
   sanity-check before merge.

## Unattended sweep (the review provider of record)

`scripts/pr_review_sweep.py` runs on cron (`11,41 * * * *`) and posts the
fallback review automatically for any open PR lacking a substantive review
(human review, non-Copilot bot, or a Copilot review that isn't a quota
failure). Verified live: Copilot's reviews on this repo are ~100% quota
failures, so without this sweep PRs ship unreviewed.

- COMMENT-only verdicts — `--approve` stays a human/agent decision.
- Dedupe per head sha in `~/.local/state/pr-review-sweep/state.json`;
  force-pushes get one fresh review.
- Skips drafts and PRs younger than 5 min.
- `--dry-run` reports coverage without posting.

## Rules
- Copilot review is NOT a required check — `validate` + `secret-scan` gate merges;
  a failed Copilot review never blocks anything.
- Don't approve code you haven't actually diffed. When in doubt: COMMENT.
- Required-check failures beat heuristics: check `mergeStateStatus` first —
  BLOCKED-with-failing-checks is a fix, not a review.
- "Auto-merge armed" ≠ landed on this repo — the branch-land retire sweep
  can close PRs before checks finish (incident: #3368 closed unmerged
  2026-12-10). Verify `state=MERGED` on origin/master before declaring done.
