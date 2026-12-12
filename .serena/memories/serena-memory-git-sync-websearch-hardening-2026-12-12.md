# Serena memory git sync websearch hardening — 2026-12-12

## Context
The permanent Serena-memory git synchronization lane was implemented for `cu130-slim` after researching Serena, git-worktree, git-rebase, git-commit, shared-checkout, and GitHub CLI behavior online.

## Online-backed facts
- Serena official docs: project memories are plain Markdown under `.serena/memories/`; they are intentionally editable as files and meant to be versioned/reviewed/reverted with the project. Serena worktree guidance says `.serena` should be version-controlled; a worktree becomes the active project only when the agent is launched from that worktree with `--project-from-cwd`.
- Git worktree docs: `git worktree add --detach` is the correct throwaway-worktree mechanism for branch surgery that must not disturb the shared checkout.
- Git rebase docs/behavior: `git rebase --onto origin/master master` while on `master` has an empty replay range and moves the branch to the new base. This is useful only after proving the unique local commits are already content-represented upstream; it is still branch-moving surgery, so the lane requires a clean tree and writes a backup branch first.
- Git commit docs: pathspec commits use `--only` semantics and disregard staged content outside the named paths. Untracked files must first be staged; a local fixture verified that after `git add .serena/memories`, `git commit --only -- .serena/memories` commits modified+new memory files while an unrelated staged path remains uncommitted.
- GitHub CLI docs: `gh pr merge --squash --auto` arms auto-merge; `--match-head-commit SHA` pins it to the exact verified head.
- Shared-checkout research agrees with the estate rules: never autostash/pop in automation, prefer fast-forward-only, refuse on unexpected dirt, commit only explicitly named paths, and do PR surgery in fresh short-lived worktrees.

## Implementation state
- PR #3730 merged the base lane as `feat(meta-brain): add guarded serena memory git sync`.
- Follow-up PR #3731 carried websearch hardening: path-limited memory buffer commits and exact-head auto-merge pinning. It was opened from fresh branch `feat/serena-memory-git-sync-hardening` instead of reusing the squash-merged first branch.
- Follow-up PR #3732 corrects the hot-checkout contract: unrelated non-memory dirt is logged and left untouched during propagation rather than blocking memory writeback, because staging and `git commit --only` are both path-limited. Reconciliation still requires a fully clean checkout.
- The script is deployed at `~/scripts/serena_memory_git_sync.py`; cron uses that deployed copy at `9,39 * * * *` with `--reconcile`. This avoids the chicken-and-egg state where the shared checkout is too divergent/dirty to contain the repo copy.
- The canonical operational memory store remains the main WSL checkout `/home/tbaltzakis/cu130-slim/.serena/memories/`.

## Live verification
- 2026-12-12T13:33:55Z: the deployed `~/scripts/serena_memory_git_sync.py` ran against the canonical checkout, logged the unrelated non-memory `wsl-fsbridge` dirt as untouched, committed memory-only buffer `chore(serena): memory writeback 20261212T133355Z`, pushed verified head `32cd0ed1b7fa7714290ec36ddf23a06e912fac4b`, opened PR #3734, and armed exact-head squash auto-merge.
- PR #3734 contained only `.serena/memories/meta-brain-ledger.md` and `.serena/memories/serena-memory-git-sync-websearch-hardening-2026-12-12.md`; it merged successfully. The unrelated `wsl-fsbridge` dirty/untracked files remained uncommitted in the shared checkout.
- Reconciliation correctly declined because the shared checkout is dirty. Until it is clean, upstream-only memory files can make the symmetric memory diff stay nonzero; propagation may do a no-op worktree scan, but it must not delete upstream memories.

## Operating contract
- Never manually reset, force-pull, force-push, or delete memory files to reconcile the shared checkout.
- The lane may buffer only `.serena/memories` dirt. Non-memory dirty or untracked paths are never staged or committed; they are logged and left untouched during propagation. They remain a hard stop only for local-master reconciliation.
- Memory deletions are never automatic.
- Plaintext-secret scanner findings are a hard stop.
- Reconcile local `master` only when clean and content-safe: fast-forward when possible, otherwise guarded empty-range rebase with backup branch and exact post-check.
- As of this write, unrelated `wsl-fsbridge-ops`/`docker-desktop-upgrade-ops` modifications and `mounts_data_heal.py` untracked files exist in the shared checkout. Do not clean or commit them as part of Serena memory sync; they belong to their owning lane.

Related: `mem:online-solutions-quality-docker-git-2026-12-12`, `mem:mcp-orchestration-playbook`, `mem:meta-brain-ledger`.
