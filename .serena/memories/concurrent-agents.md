# Concurrent agents sharing working trees (2026-12-12)

Multiple Devin sessions on this host act on the same clones concurrently
(observed: a janitor session did `checkout main` + `pull` in
`C:\Users\tbaltzakis\Themis128_cloudless.gr` while another session's
feature branch was checked out, racing its in-flight commit — then pushed
prettier + a refactor commit onto the open PR branch, which luckily
landed inside the squash).

## Rules for sweeps/janitorial passes

- **Feature branch checked out = another agent is mid-work.** Before any
  checkout/pull/rebase/cleanup in a clone, run `git branch --show-current`.
  If it isn't `main`/`master` (or the repo's durable branch), SKIP that
  repo — do not normalize it, do not switch it to main, do not prune it.
  Re-check on the next pass.
- A dirty tree with uncommitted changes on ANY branch also means hands off.
- Deleting local branches that look merged is fine ONLY on main/master.
- Never assume a clone is idle because `gh` shows no open PRs — work may
  be local-only.

## Rules for feature work

- Re-check `git branch --show-current` before commit/rebase/push chains —
  another session can flip HEAD between your own tool calls.
- Batch `git add x && git commit` in ONE shell command so a HEAD flip
  can't interleave between them.
- All sessions commit as author "Devin" — authorship does not attribute
  commits; use `git reflog` + `%APPDATA%\devin\cli\sessions.db`
  (message_nodes.chat_message LIKE '%string%') to find which session
  ran a git action.

## Serena MCP has the same race — VERIFIED 2026-12-12

The Serena server holds ONE global active-project slot shared by ALL
sessions. Another session's activate_project silently steals it; your
next call resolves paths/memories against THEIR project (symbol lookups
hitting the wrong repo, read_memory "not found" for a file that exists).
Mitigation: activate_project IMMEDIATELY before the call that matters —
never rely on activation persisting. write_memory lands in whichever
project is globally active at call time (cross-posted memory proof:
estate-leftover-sweep-2026-12-12.md landed in cloudless.gr's store).
Note: activate_project accepts a path when the project name is ambiguous
(e.g. 'C:/Users/tbaltzakis/cu130-slim' vs the WSL registrations).
