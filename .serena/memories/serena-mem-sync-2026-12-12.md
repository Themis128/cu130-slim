# Serena memory store sync — Windows <-> WSL (2026-12-12)

The two `.serena/memories` stores diverge in practice: the serena MCP +
Windows meta-brain lane read the Windows checkout
(`C:\Users\tbaltzakis\cu130-slim`), while WSL-side agents and the backup
tick lane read `~/cu130-slim` in Ubuntu-24.04. Agents write to whichever
checkout they sit in, so uncommitted writes are invisible cross-side
until a git pull.

Fix live 2026-12-12: `serena_mem_sync.py` — union-sync of *.md across
both stores (copy missing files both ways; content conflicts resolve
newest-mtime-wins; never deletes). Repo source:
`.devin/skills/meta-brain-ops/scripts/serena_mem_sync.py`, deployed to
`C:\Users\tbaltzakis\scripts\`. schtasks `SerenaMemSync` every 30min
(pythonw, hidden). Log: `C:\Users\tbaltzakis\logs\serena-mem-sync.log`.

First pass caught real drift both ways (WSL-only dm-auto-reply-rollout +
winhello-passkey-probe pulled to Windows; tiktok-web-cookies-refill
conflict resolved WSL-newer; estate-leftover-sweep pushed to WSL) —
concurrent agents genuinely write both stores.

Observed quirk: a serena MCP `write_memory` call can land in the WSL
store while sibling writes land in Windows — the stores are NOT the same
dir and the MCP's store resolution can flip. The sync makes the flip
harmless.

Related: `mem:meta-brain-ledger` (reporting-estate-orchestration verify
rule), `mem:use-serena-mcp-mandatory` (Windows checkout is the stale
duplicate; WSL checkout is what the stack uses).
