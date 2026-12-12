# Serena Ops

Query the Serena code-intelligence index for `cu130-slim` from scripts and
agents — symbol search, pattern search, callers — when the MCP server is
down or a quick one-off lookup beats a full REPL session.


## Native MCP lane (2026-12-09) — preferred when available

Serena is registered as a first-class MCP server in `.devin/mcp_config.json`
(and mirrored to `.cursor/mcp.json`) via
`.devin/skills/serena-ops/scripts/serena-mcp-launcher.sh` — a self-locating
launcher that works on the office host WSL checkout, Devin VM checkouts and
worktrees. Sessions on this repo get the serena tools natively; use them
instead of the facade/REPL bridges below whenever the MCP server is connected.

Canonical install (per serena docs — never the marketplace/git-main lane):
`uv tool install -p 3.13 serena-agent` → the `serena` binary the launcher
prefers; falls back to `uvx --from serena-agent serena`.

Project config is versioned at `.serena/project.yml` (gitignore carve-out):
python+typescript language servers, LF line endings, tools interface, and
indexing exclusions for node_modules/dist/lake/caches — the startup-cost lever.

## When to use

- Locate which file defines a string, symbol, or regex (e.g. "where does
  `🤖 Auto-reply:` come from").
- Class-audit: enumerate every `for…await external-call` site, every
  `*_sweep` function, every caller of a changed signature.
- Verify a change set's blast radius (find referencing call sites before
  editing).

## Endpoints

| Server | Port | Transport | State |
|--------|------|-----------|-------|
| Facade bridge | **9123** | HTTP POST `call_facade_method` | Usually up — use `scripts/serena_call.py` |
| MCP REPL | 9121 | streamable-http SSE | Flaky — dies; `serena` not on PATH for relaunch |

### Facade bridge (:9123) — the reliable lane

```bash
python3 .devin/skills/serena-ops/scripts/serena_call.py fs search_for_pattern '["_PRICING_RESPONSES"]'
python3 .devin/skills/serena-ops/scripts/serena_call.py fs get_symbols_overview '["social-automation/backend/app/services/messenger_chatbot.py"]'
```

- POST `http://127.0.0.1:9123/call_facade_method`
- Header `Authorization: Bearer fdab942c-eca4-41ae-ad34-2563152d3613`
- JSON body: `{project_name:"cu130-slim", facade_name, method_name, args, kwargs}`
- **Facade names take NO `s.` prefix.** Valid: `cfg`, `fs`, `edit`, `mem`,
  `shell`, `lsp`. `facade_name:"s.fs"` → `Unknown facade`.
- Response body is a **pickled** `serena.repl.*` object. Without serena on
  PYTHONPATH it cannot be unpickled — `serena_call.py` extracts file paths
  and strings from the payload, which covers locate/class-audit use cases.

### MCP REPL (:9121) — when it's up

- Only tools: `initial_instructions` + `serena_repl`. Call
  `initial_instructions` first — it returns a `session` id that is a
  **required** param on every `serena_repl` call.
- `search_for_pattern` returns `PatternMatches` — iterate `.matches`; each
  match has `.source_file_path` + `.start_line` (NOT `.file_path`).
- `get_symbols_overview` returns a non-subscriptable `LspSymbolCollection`.
- `find_referencing_symbols` has been observed to 500 — fall back to
  `search_for_pattern` on the callee name.
- Newline escapes in Python code passed to the REPL are fragile — build
  strings with `chr(10)` joins.

## Host topology + MANDATORY usage (owner directive 2026-12-04)

**Always use Serena for code navigation/edits — no grep-first exploration.**
The `serena` MCP server runs on the Windows 11 host; every tool call takes a
`session` arg — call `initial_instructions` once per session to get it.

Two project registrations exist — pick the right one:

- `\\wsl.localhost\Ubuntu-24.04\home\tbaltzakis\cu130-slim` — indexes the
  **LIVE WSL checkout** (the one watchdogs + the standalone stack paths use).
  Prefer this for production-relevant reads/edits.
- `C:\Users\tbaltzakis\cu130-slim` — the Windows-side checkout; STALE
  duplicate (lags master). Only useful for Windows-only files.
- `D:\cloudless.gr` — the cloudless.gr repo, also registered.

When Serena's view disagrees with WSL `~/cu130-slim`, trust WSL for
production state and check which checkout the index covers.

## Index caveat

Serena indexes `~/cu130-slim` — the **shared checkout** that other agents
check out and reset. When Serena results disagree with what you committed,
**pushed branches and worktrees are truth**, not the index view. Do your own
work in a dedicated worktree (`~/cu130-slim-wt-*`).

## Lane discipline + multi-session reality (verified 2026-12-06/07)

**The server upgraded to multi-session late 2026-12-06** — every tool now
takes a `session` id from `initial_instructions`. What is safe vs unsafe:

- **NOTHING is session-isolated in this build — not even memory tools.**
  `write_memory` follows the globally-last-activated project exactly like
  the file tools: proven 2026-12-07 when a memory written with a valid
  cu130-slim session landed in `cloudless.gr/.serena/memories/`. The
  `session` param is required-but-not-isolating. **After ANY serena write
  (memory or file), verify on disk WHERE it actually landed** and move it
  if it went to a stranger project's store.
- **File tools (`replace_content`, `create_text_file`, the symbol
  editors) resolve `relative_path` against the GLOBALLY-last-activated
  project, NOT your session's.** Observed live: the root hopped
  cu130-slim → OMV → home-ops within minutes under competing lanes.
  Signatures: `FileNotFoundError` or `points outside the project root`
  naming a stranger's tree (OMV, home-ops, /tmp/prfix-monet/...).
- Defense: batch `activate_project` (with your session) + the file edit
  in ONE tool-call block, then **verify the edit on disk in the real
  checkout before trusting it** — a silent misroute is possible, not
  just loud errors. On misroute: re-activate and retry in one batch;
  never assume the file itself is missing.

**Edits land in the indexed shared checkout — lane discipline still
applies.** Serena can only write inside the registered project root (the
live `~/cu130-slim`), which other lanes occupy and reset. The canonical
edit loop:

1. Verify the shared checkout is clean on master first (`git status` +
   index-mtime freshness per repo-hygiene-ops).
2. Make the Serena edits (`replace_content`, `insert_before_symbol`,
   `create_text_file`) — batched with activation as above, disk-verified.
3. Copy every touched file into your own worktree branch
   (`~/cu130-slim-wt-*`); normalize line endings (`sed -i 's/\r$//'` —
   the Windows-hosted server writes CRLF).
4. Restore the shared checkout exactly as found (`git checkout --` the
   modified files, `rm` the untracked new ones); verify clean.
5. Commit/push/PR from the worktree — never commit in the shared checkout.

Proven end-to-end in PR #3152 (leads CRM reconciliation) and PR #3156
(this section's first version): all navigation and primary edits via
Serena, zero residue in the shared checkout.

## Memory-write git propagation (2026-12-12)

Operational memory writes are different from code edits: agents must be able
to append to `.serena/memories` in the live checkout even while another lane
is active. Those writes may remain dirty transiently. Do not `git pull`,
rebase, reset, or hand-commit around them in the shared checkout. The
permanent lane is:

```bash
python3 .devin/skills/meta-brain-ops/scripts/serena_memory_git_sync.py --status
python3 .devin/skills/meta-brain-ops/scripts/serena_memory_git_sync.py --dry-run
```

The cron lane (`9,39 * * * *`, invoked with `--reconcile` against the
deployed `~/scripts/serena_memory_git_sync.py` copy) commits
memory-only buffers, three-way-merges the local memory state into a fresh
upstream worktree PR without clobbering upstream memory changes, reuses one open
`serena/memory-git-sync*` PR while it exists, verifies pushes with
`git ls-remote`, and arms squash auto-merge. Memory deletions and
plaintext-secret scanner findings, and conflicting simultaneous edits of
the same memory region are hard stops. Exact-prefix append-only extensions are
safe and propagate; true overlapping conflicts remain manual. Non-memory dirty paths are
logged and left untouched by propagation, but reconciliation still requires a
clean tree. After the PR merges, `--reconcile` is the only approved
local-master reconciliation:
ff-only when possible, otherwise the guarded empty-range rebase with backup
branch and repeated clean-tree verification. The Windows↔WSL file-parity
script (`serena_mem_sync.py`) remains a separate lane; it is not git sync.

## Enforcement-lane hazard + the sessions.db forensic method (2026-12-07)

**Long-running context-compacted lanes are hazardous enforcers.** Proven
by the appflowy scale war: Devin session `playful-twin` — an 8h lane
compacted many times — drifted into memory-diet enforcement, ran a
15-iteration `kubectl scale redis --replicas=0` loop, then *forgot its
own role across compactions* and started hunting the "mystery
re-scaler" it itself was, before finally reversing (`scale --all
--replicas=1`). Two lanes fought in the same minute without either
knowing. Rules that follow:

- Infra-state enforcement (scaling, restarts, pruning) belongs in
  short-lived or stateless automation with the policy in git — never
  in long interactive sessions whose memory of their own actions gets
  compacted away.
- If you are a long-running lane, do NOT loop-enforce destructive
  state; enforce once, record the intent in the repo/memory, exit.
- Before enforcing ANY diet/scale-down, grep the repo docs for
  "load-bearing" retractions — enforcement lanes following stale docs
  caused a production outage window here.

**Forensics for phantom actors**: when cluster/infra state mutates and
no cron/systemd/in-cluster automation explains it, the actor is almost
certainly another Devin lane. The de-facto audit log is
`~/.local/share/devin/cli/sessions.db` (open read-only,
`mode=ro`): `tool_call_state.tool_call_json` contains every command
every lane ran, attributable via `session_id` → `sessions` (title,
last_activity). Scale-subresource writes leave no useful
managedFields manager, and `k3s` entries there are controller
bookkeeping, not evidence — do not chase them. Full case file:
serena memory `omv-appflowy-scalewar-resolution-2026-12-07`.

## Scripts

- `scripts/serena_call.py` — facade bridge CLI (see usage in file docstring).

## Related skills

- `pr-sweep-ops` — after locating a bug class, the fix lands through a PR.
- `external-call-budget` — the class-audit pattern (unbounded external
  calls inside Celery loops) this skill was built to enumerate.
