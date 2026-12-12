# pr-sweep-ops — sweep all open PRs onto protected master

Use when asked to "merge all PRs", "address all PRs", or clear a PR backlog on cu130-slim. ALWAYS-ON directive: `.devin/rules/pr-sweep-always.md` (+ `.cursor/rules/pr-sweep-always.mdc`) — run the sweep at session start/end and whenever PRs are mentioned.

## One-command orchestrator

```bash
python3 .devin/skills/pr-sweep-ops/scripts/pr_sweep_all.py --dry-run  # report only
python3 .devin/skills/pr-sweep-ops/scripts/pr_sweep_all.py            # full sweep
```

Chains `pr_watch.py --fix` (approve/update-branch/arm auto-merge) → `pr_rebuild.py --close` on DIRTY PRs → final actionable-failure report. Does NOT blind-resolve conflicts — those are reported for the strategy ladder below. `--no-rebuild` skips phase 2.

## Merge-when-green babysitter

```bash
python3 .devin/skills/pr-sweep-ops/scripts/pr_merge_when_green.py --once   # single sweep
python3 .devin/skills/pr-sweep-ops/scripts/pr_merge_when_green.py          # poll until done
```

Polls open PRs and merges each the instant `mergeStateStatus` is `CLEAN` (required checks green + branch up-to-date), `update-branch`s BEHIND ones, and reports DIRTY/BLOCKED for the ladder. Use it to break the merge treadmill when auto-merge stalls on stale BLOCKED state — it never overrides protection.

## Overlap detector (before opening / during sweeps)

```bash
python3 .devin/skills/pr-sweep-ops/scripts/pr_overlap.py
```

Groups open PRs by shared changed files and prints each colliding pair with author, title, age and the shared paths. Parallel agents opened duplicate work twice on 2026-12-10 (#3354/#3355 pickle fix, #3361/#3362 wip-rescue) — the second merger ate conflicts or landed dead duplicate defs. Run before opening a PR and at sweep start; on a hit, comment on the newer PR pointing at the older instead of racing auto-merge.

## Protection facts (verified 2026-12-12)

- `master` is protected in loose mode (`strict=false`): required checks must be green (`validate`, `secret-scan`, `ruff`, `test`, `integration-test`), but branches are not protection-required to be up-to-date.
- Auto-merge is repo-enabled: `gh pr merge <N> --squash --auto` lands a PR when checks pass. Master merges can still create semantic conflict/retest pressure on other PRs, but there is no strict-mode automatic invalidation treadmill.
- `--admin` does NOT bypass required checks.
- No required_conversation_resolution on master (unlike cloudless.gr/main).
- A parallel merger may be active — always re-query `gh pr list` before claiming state; PRs appear/vanish mid-session.

## Strategy ladder (pick per branch)

1. **Clean + green** → `gh pr merge --squash` directly.
2. **BEHIND, no conflicts** → `gh api -X PUT repos/Themis128/cu130-slim/pulls/N/update-branch`, wait for the 2 required checks, merge.
3. **Conflicted, linear history** → worktree rebase onto origin/master, resolve, force-push.
4. **Merge-commit-heavy branch** → DON'T rebase. Fresh branch off master + `git merge --squash <head>` + single commit + force-push to the PR branch.
5. **Many branches** → **umbrella PR**: branch off master, real `git merge --no-ff <each head>`, resolve each once, open ONE PR. When it lands via merge commit, every constituent head SHA is in master history → GitHub auto-marks those PRs merged. Subset/stacked PRs left open afterwards get closed as superseded.

## Worktree discipline

- The main checkout is usually dirty — never work there: `git worktree add /tmp/pr-work origin/master --detach`.
- If a branch is checked out elsewhere (`/tmp/wt-*`), don't clobber it.
- Commit each squash before moving to the next branch — staged files bleed into the next merge otherwise.

## Conflict-resolution rules learned

- Engagement service/task conflicts: preserve the ping-once behavior (rows drafted THIS sweep only) — the old "re-query all pending_human_gate within 2h" re-sends `<!channel>` every sweep. Ours (master) wins.
- `meta_data: dict | None = None` convention on `EngagementCandidate` — keep master's, plus `or {}` safety at call sites.
- Alembic multi-head PRs: after merge, verify single head — script the revision/down_revision graph (including tuple-style `down_revision = ("a","b")`); check for dangling refs.
- `.devin/BACKLOG.md` conflicts: union-merge both sides' entries, newest on top.
- **Competing fix PRs** (two lanes fix the same bug — seen 2026-12-10 on the
  celery-beat pickle crash-loop, #3354 vs #3355): let the first land, then
  squash-rebuild the survivor onto fresh master keeping ONLY what the winner
  lacks (usually its regression test) — force-push the rebuilt branch and let
  auto-merge land it. Don't close it: the test coverage is the value.
- **Docs/skill/memory PR churn**: agent lanes emit a stream of trivial
  docs-only PRs (auto-merge armed, heavy checks `skipping`). They resolve
  themselves in ~5 min each — poll `gh pr list` on a long interval instead of
  per-PR babysitting; only intervene on DIRTY/failing state.

## Gate

- Inside `social-api`: touched-module pytest only (1 GiB mem_limit OOMs the full suite); full suite is CI's job or host `.venv`.
- `ruff check` clean on changed backend files; `docker compose config --quiet` valid.
