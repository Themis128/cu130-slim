# Serena Shell Drive Ops

Drive host operations through serena's MCP interface — the owner-directive lane
("address all via serena"). Covers the stdio driver pattern, the context trap,
the multi-session handshake, and when the facade bridge is the better lane.
Verified end-to-end 2026-12-11/12 during the WSL cutover.

## The driver pattern (scripts/serena_drive.py)

Serena MCP stdio is newline-delimited JSON-RPC. Minimum viable sequence:

```
-> {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"x","version":"1"}}}
<- result
-> {"jsonrpc":"2.0","method":"notifications/initialized"}     # notification, no id
-> tools/call initial_instructions {}                          # returns text containing a session UUID
-> tools/call activate_project {"project":"cu130-slim","session":"<uuid>"}
-> tools/call execute_shell_command {"command":"...","session":"<uuid>"}
```

`scripts/serena_drive.py` implements this: spawn `serena start-mcp-server`,
handshake, session capture, activation, then `shell "<cmd>"` /
`shell-file <path>` modes. Runs inside WSL against the WSL-installed serena
(`/usr/local/bin/serena`, v2.1.0+).

## The context trap (bit us live)

**`--context ide-assistant` strips `execute_shell_command` entirely** — the
tool surface drops to 23 code/memory tools. That flag is correct for the IDE
client config (per upstream docs) but must NOT be on the driver invocation:
the driver launches plain `serena start-mcp-server` (default context, 29
tools incl. shell). Both can coexist — the IDE client keeps its own launch.

## Multi-session reality

- `initial_instructions` returns a UUID session — pass it as `session` on
  every subsequent tool call. Without it: "No active project" errors even
  after a successful activate_project.
- The session regex: `([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})`
  anywhere in the result JSON.
- Session unparsed (`session=None`) still worked in practice for shell calls
  post-activation — but don't rely on it; capture properly.
- Per serena-ops: NOTHING is actually session-isolated in this build — shell
  is unaffected (no project-relative paths), but file/memory tools route by
  globally-last-activated project. Shell-driving is the safe surface.

## Output contract

`execute_shell_command` returns content as ONE JSON string:
`{"stdout":"...","stderr":"...","return_code":N,"cwd":"..."}` — parse it,
don't grep raw. Commands run via `/bin/sh` in the serena process cwd (the
activated project root).

## Cost discipline

Each driver invocation boots a fresh serena (~20-30s with 18 projects).
For multi-step operations: ONE invocation running a script file
(`shell-file` mode) beats N invocations. For long-running work: launch
detached (`nohup ... &` inside the command, logging to a file) and poll the
log — the lane survives client disconnects.

## Quoting survival guide

- Never inline complex shell through `wsl.exe bash -c '...'` — the msys+wsl
  layers eat `$VARS` and quotes. Write script files to the Windows side
  (`C:\Users\tbaltzakis\<x>.sh`), copy into WSL `/mnt/c` → `sed -i 's/\r$//'`
  (CRLF!), then execute the file through serena.
- Base64 transport through nested quoting corrupts silently — file lanes only.

## When the facade bridge is up (port 9123)

`serena-ops` documents the HTTP facade with a `shell` facade — when alive it's
the lower-latency lane. Probe:
`curl -s -X POST http://127.0.0.1:9123/call_facade_method -H "Authorization: Bearer <token>" ...`
It was DOWN during the 2026-12 cutover (serena not running as a daemon) — the
on-demand stdio driver is the always-available fallback.

## Scripts

- `scripts/serena_drive.py` — the stdio driver (probe/tools/shell/file modes).
