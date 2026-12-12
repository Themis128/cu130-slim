# PR automation architecture

How cu130-slim sweeps, heals, and lands its own pull requests — an
agent-driven estate where most PRs are authored and merged by automation.
Documented 2026-12-12 after the treadmill/zombie research session.

## Components

| Component | Where | What |
|---|---|---|
| `pr_watch.py` | `.devin/skills/pr-watch-ops/scripts/` | Per-PR report + `--fix`: approve action_required, conditional update-branch, zombie-run reaper, arm auto-merge |
| `pr_sweep_all.py` | `.devin/skills/pr-sweep-ops/scripts/` | Chains pr-watch + pr-heal + reland drift check; the standing sweep entrypoint (hourly cron) |
| `pr_rebuild.py` | `.devin/skills/pr-heal-ops/scripts/` | API-only conflict-free rebuild of DIRTY PRs onto master |
| `pr-autopilot` / `auto-merge` workflows | `.github/workflows/` | GitHub-side automation |
| `master-healer` | `.github/workflows/master-healer.yml` | Repairs master when a semantic clash slips through loose-mode merging |

## The treadmill research (2026-12-12, web-verified)

**Branch protection is loose mode** (`strict=false` — merges do NOT
require up-to-date branches). Yet pr-watch historically mass-ran
`update-branch` on every BEHIND PR. Each update re-fires the full
~35-job CI matrix; with 5-7 open PRs on saturated self-hosted runners
every merge triggered hundreds of redundant job runs — the BLOCKED
treadmill was self-inflicted. Fixed in PR #3645: `update-branch` now
only fires when protection strict-mode actually requires it
(`strict_up_to_date_required()` probe, cached per pass).

References: Mergify "merge queue vs direct merge" (merge-on-green loose
vs strict tradeoffs), GitHub merge queue docs.

### Loose-mode risk posture

A PR merges on the strength of its own CI against the master it branched
from — two semantically conflicting lanes can both pass and clash on
master. Accepted because lanes touch mostly disjoint files; master-healer
is the backstop. If a semantic clash ever lands, revisit GitHub's merge
queue (repo is public = free tier eligible; required-check workflows
already carry `merge_group` triggers — enablement is a settings flip,
deliberately deferred).

## Zombie runs (GitHub platform bug)

Confirmed upstream bugs `actions/runner#1377` and `#700`: when a
self-hosted runner process dies mid-job, the run stays `in_progress`
server-side indefinitely. **`timeout-minutes` cannot help — enforcement
runs on the dead runner itself.** Cancellation intermittently no-ops;
GitHub reaps after many hours. This wedged PR #3594 for 9h on 2026-12-11.

Mitigation shipped in PR #3645: `cancel_zombie_runs()` in pr-watch
cancels any `in_progress` run older than 75 minutes (estate max job
timeout is 60min — anything older is definitionally dead). The hourly
sweep pass is the reaper; no more manual intervention.

## Sweep discipline (user directive 2026-11-06)

Always sweep at session start/end when touching PRs:

```bash
python3 .devin/skills/pr-sweep-ops/scripts/pr_sweep_all.py --dry-run   # look first
python3 .devin/skills/pr-sweep-ops/scripts/pr_sweep_all.py             # full sweep
```

Judgment calls the script won't make: real rebase conflicts (worktree
rebase per pr-landing-ops, never blind `--ours`/`--theirs`), actionable
CI failures (read the log, fix on branch), PRs mid-review by other
agents (comment, don't rebuild).

## Multi-lane collision traps

- Parallel agent lanes share `~/cu130-slim` and can switch branches
  mid-flight, wiping uncommitted work. Lane discipline: implement in the
  shared checkout, immediately copy artifacts to a worktree, restore the
  checkout state, commit/push from the worktree.
- A cleanup lane once closed an open PR and deleted its branch in error;
  commit objects survive in the object store — recover via
  `git cat-file` + repush (`feat/phone-engagement-lane-ops` incident, 2026-12-12).
- EMPTY-MERGE flags (merged PRs with 0 changed files) can be false
  positives: intentional branch-ancestry retirements merge empty by design.

## Change log

| Date | Change |
|---|---|
| 2026-12-12 | Treadmill root cause identified + fixed (PR #3645): conditional update-branch, zombie reaper; initial version of this document |
