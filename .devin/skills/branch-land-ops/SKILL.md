# branch-land-ops — land or retire stale remote branches

Use when asked to "merge all branches", "rebase branches onto master", or when
`git branch -r` shows branches with commits master lacks. Companion to
`pr-sweep-ops` (which only handles OPEN PRs — stale branches have no PR and
are invisible to it).

## The audit (do this first, always)

```bash
cd ~/cu130-slim && git fetch -q --prune origin
git rev-list --count origin/master..origin/<branch>   # commits ahead
```

Then classify with the TWO-dot diff, never the three-dot:

```bash
git diff origin/master origin/<branch> --stat | tail -1
```

- **Three-dot** (`master...branch`) shows the branch's own changes vs merge-base — looks small.
- **Two-dot** (`master..branch` net) is the truth: a stale branch shows up as
  thousands of DELETED lines (it would revert newer master work). If the
  two-dot diff is dominated by deletions of files master added after the
  branch's base, the branch is ANCIENT — do not merge it.

## Classification

| Signal | Verdict |
|---|---|
| Two-dot diff ≈ only additions, files untouched since | LAND via worktree merge → PR |
| Two-dot diff dominated by deletions of newer master files | STALE — superseded, recommend delete |
| Unique commits already on master under different SHAs (squash) | STALE — `git cherry` shows `-` or content matches |
| Diff reverts deliberate master decisions (comments/docs say why) | STALE — do not merge |
| `wip/auto-*` stash branches | RESCUE — cherry-pick the real files onto fresh master, drop the stash commit |
| heal/* ruff-autofix branches | almost always STALE — master moves on, autofix diffs go stale in hours |

## Landing procedure (never in the main checkout — it is shared/dirty)

```bash
git worktree add /tmp/wt-land origin/master -b land/<name>
cd /tmp/wt-land
git merge --no-edit origin/<branch>          # resolve conflicts keeping master's newer side unless the branch is genuinely newer
# strip junk that rode along: .local/state/*, *.log, secrets
git push -u origin land/<name>
gh pr create --base master ... && gh pr merge <N> --squash --auto
```

Conflict rule that worked: when both sides edited the same lines and master's
version references NEWER incidents/fixes (dates, resurrected services), keep
HEAD. Verify compose files still parse: `docker compose -f <file> config -q`.

Shared-checkout hazard: parallel agent sessions flip the main checkout's
branch mid-command — a staged file can vanish on checkout. Do branch work in
a `git worktree`, never the shared `~/cu130-slim` checkout.

## After landing

- Delete the source remote branch ONLY after its PR merges and the user
  confirms — remote branch deletion is destructive; list candidates in the
  report instead of deleting unilaterally.
- Local stale branches: same rule — report, don't delete.
- Stale branches with zero unique content can be deleted safely once the
  user says "clean up".

## Known-stale as of 2026-12-10 (verify before reusing this list)

- `origin/devin/1796773753-rebuild-3269` — PR #3269 closed, superseded by #3281
- `origin/ci/self-hosted-light-jobs` — predates #3270/#3281; its remaining diffs
  revert deliberate master decisions (cancel-in-progress scope, GH-hosted heavy jobs)
- `origin/heal/*` — ruff autofix snapshots, stale within hours
