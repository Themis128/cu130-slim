---
name: repo-hygiene-ops
description: >
  Diagnose and repair a dirty/confused git checkout in this repo: stale
  snapshot vs real WIP classification (hash-compare worktree vs
  origin/master), mode-bit noise (core.fileMode=false), CRLF porcelain
  gotcha, root-owned files that break reset/checkout (fix =
  `sudo chown -R`), the WSL-vs-Windows dual checkout (Docker mounts
  C:\Users\tbaltzakis\cu130-slim, NOT /home/tbaltzakis/cu130-slim), stale
  worktree pruning, and dependabot alert handling. Use when `git status`
  looks wrong, reset fails with "Permission denied", or mass "modified"
  files appear from nowhere.
---

# Repo Hygiene Ops — dirty-tree forensics

Tool: `scripts/repo_doctor.py` — classifies every dirty path, prints the
fixes. Run it before touching an unfamiliar dirty checkout.

## The dual checkout (read first)

Two trees exist (post wsl-distro-migrate, verified 2026-11-18):

- `/home/tbaltzakis/cu130-slim` — **the live checkout.** The compose
  project working_dir IS this path; containers bind-mount it
  (`docker inspect social-api` → `Source: /home/tbaltzakis/cu130-slim/...`).
  A `git pull`/checkout here IS the container file sync — no `docker cp`.
- `C:\Users\tbaltzakis\cu130-slim` = `/mnt/c/Users/tbaltzakis/cu130-slim` —
  **no longer the runtime checkout.** It survives only as (a) the
  `stack-watchers` repo mirror mounted at `/app:ro` by
  `docker-compose.override.yml`, and (b) `.docker-bin/` (docker CLI +
  cli-plugins) for that container. It is intentionally partial — only the
  five watcher skill dirs (`cdp-watch-ops`, `fb-reauth-ops`,
  `li-vetting-watch`, `pending-triggers-ops`, `wa-verify-ops`) plus
  `.devin`-adjacent files the heal_supervisor spawns. Do NOT expect the
  backend code there; `social-automation/backend/app` does not exist on C:.

Drift that matters: when a watcher skill's scripts change in WSL, mirror
the changed files into the C: copy or stack-watchers keeps running stale
code (fsbridge bypass workaround — see override comments). Verified drift
2026-11-18: `fb-reauth-ops` was stale on C: (single-CDP-lane fb_reauth.py)
while the container ran it — resynced WSL→C: and restarted stack-watchers.

## Diagnostic playbook (what bit us 2026-10-27)

1. **Stale snapshot vs real WIP** — for each ` M` file compare worktree
   blob to upstream: `git hash-object $f` vs `git rev-parse origin/master:$f`.
   All-equal = stale snapshot (safe to `git reset`); differing = real WIP
   (preserve). Untracked-dirs check: `git status --porcelain` prints dirs
   with trailing `/` — expand them before comparing to `git ls-tree -r`.
2. **Mode noise** — files land 777; index tracks 644/755 → hundreds of
   phantom ` M`. Fix once: `git config core.fileMode false`.
3. **CRLF porcelain** — `git status --porcelain` paths carry `\r` on this
   setup; piping them into `git show`/`git checkout` silently fails.
   Always `| tr -d '\r'`.
4. **Root-owned paths** — container/`sudo` runs leave root-owned dirs;
   `unlink`/`checkout`/`reset --hard` fail with "Permission denied" even
   when the file itself is user-writable (dir write perm is what matters).
   Workaround for content restore: `git show HEAD:$f > $f` (truncate-write
   needs only file perm). Real fix: owner runs
   `sudo chown -R tbaltzakis:tbaltzakis <repo>`.
   **A failed `reset --hard` partially rolls files back** — afterwards,
   re-verify each remaining ` M` is a real diff, not reset-inflicted.
5. **Sync HEAD without touching files** — `git reset origin/master`
   (mixed) moves HEAD+index, leaves worktree alone; good when unlinks
   are blocked.
6. **Stale worktrees** — `git worktree list` shows `prunable` entries;
   `git worktree prune` clears them. Leave other sessions' live branches.
7. **Local-only commits** — before "rescuing" an unpushed commit, check
   `git log origin/master -- <its paths>`; it's often already merged under
   a different squash SHA.
8. **Dependabot** — `gh api repos/<o>/<r>/dependabot/alerts` lists open
   alerts with fix versions; for npm transitive bumps:
   `npm update <pkg>` then PR the lockfile.
9. **Stale local branches shadow PR branches** — `git checkout <name>`
   prefers a *local* branch over `origin/<name>`; an old local branch can
   hide the real PR tip entirely (bit us reviewing #2793 — LSP flagged
   pre-fix errors that were already fixed upstream). Always
   `git checkout -B <name> origin/<name>` when reviewing PR branches, and
   prune merged locals: `git branch --merged master | grep -v master |
   xargs -r git branch -d`.

## Multi-lane occupancy (check BEFORE touching the main checkout)

Multiple agent lanes (Devin sessions, Cursor agents, sweepers) share
`/home/tbaltzakis/cu130-slim`. A lane mid-PR often leaves the checkout on
its feature branch or on master+dirty-WIP — that is LIVE work, not litter.
Before any reset/checkout/cleanup in the main checkout, classify occupancy:

1. **Index freshness** — `stat -c %y .git/index`. Modified in the last
   ~15 min = a lane is active RIGHT NOW (observed live at 3s-old). Hands
   off entirely; do your own work in a throwaway worktree
   (`git worktree add /tmp/<task> origin/master --detach`).
2. **Branch position** — checkout on a feature branch that has an open PR
   = occupied. Same branch with the PR merged AND index old = the lane
   finished; `git checkout master` + prune is safe.
3. **Dirty diff vs upstream** — hash-compare per playbook item 1. If every
   dirty path is identical to `origin/master` content (post-squash), the
   tree is a stale snapshot regardless of how fresh the index is.
4. **Worktree enumeration** — `git worktree list`: `/tmp/pr<N>` entries
   name the owning PR; check `gh pr view N` before pruning. Merged PR +
   stale worktree = `git worktree remove` + `git worktree prune` is safe.
5. **Never "fix" occupancy by clobbering** — lanes using the main
   checkout violate the letter of the worktree rule but the merge
   treadmill absorbs them: evidence 2026-12-06 (PR #3119 — lane worked in
   main checkout, merged, switched back to master, and cleaned its own
   /tmp worktree within ~40 min). The correct response to an occupied
   checkout is isolation (your own worktree), not eviction.

## Safety

- Never delete uncommitted work without the hash-compare proof it's stale.
- Never `reset --hard` while any dir is root-owned — it half-applies.
