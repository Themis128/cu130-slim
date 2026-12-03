---
name: devin-mcp-oauth-ops
description: >
  Repair Devin CLI plugin MCP OAuth logins that fail `devin mcp login`
  (e.g. the `gmail` plugin → gmailmcp.googleapis.com). Covers the token
  store at ~/.local/share/devin/mcp/oauth/<sha256(server_name+url)[:16]>.json,
  the redirect_uri_mismatch trap (the CLI advertises localhost:8765/callback
  which Google clients reject — even 127.0.0.1 fails because only
  *registered* URIs pass), and scripts/mcp_oauth_seed.py which completes
  the flow against the client's REGISTERED redirect URI and writes the
  store entry directly. Use when an MCP server shows "Failed to connect" /
  auth-required, `devin mcp login` hits Error 400 redirect_uri_mismatch,
  or a plugin server needs manual OAuth.
---

# Devin MCP OAuth Ops — repair plugin `mcp login` failures

## The failure this skill fixes

`devin mcp login <name>` mints a Google authorize URL with
`redirect_uri=http://localhost:8765/callback`. Google answers
**Error 400 redirect_uri_mismatch** because:

- Google Desktop ("installed") clients allow *any loopback IP* port but
  our client is registered as **Web application**-style with an explicit
  allow-list — `localhost` is never auto-trusted.
- Even patching the binary to `127.0.0.1` fails: only the URIs literally
  registered on the client pass. Ours are:
  `http://localhost:50000/auth/callback`, `http://localhost:3000/auth/callback`,
  `https://claude.ai/api/mcp/auth_callback`, `https://cloudless.gr/auth/callback`, …
  (see `/mnt/c/Users/tbaltzakis/.config/google-calendar-mcp/gcp-oauth.keys.json`).

## The token store

`devin mcp login` persists credentials as plain JSON:

```
~/.local/share/devin/mcp/oauth/<sha256(server_name + url)[:16]>.json
{
  "server_name": "gmail",
  "url": "https://gmailmcp.googleapis.com/mcp/v1",
  "client_id": "<oauth client id>",
  "access_token": "...",
  "refresh_token": "...",
  "expires_at": <unix epoch>
}
```

`devin mcp logout <name>` deletes the file. No encryption, no keyring —
seeding the file IS completing the login.

## The fix — mcp_oauth_seed.py

```bash
cd ~/cu130-slim
python3 .devin/skills/devin-mcp-oauth-ops/scripts/mcp_oauth_seed.py gmail \
    --url https://gmailmcp.googleapis.com/mcp/v1 \
    --scopes-file .devin/skills/devin-mcp-oauth-ops/scripts/gmail-scopes.txt \
    --account themis.baltzakis@gmail.com
```

It runs the whole flow itself: mints an authorize URL with the
**registered** `http://localhost:50000/auth/callback`, drives consent on
the CDP debug Chrome (`192.168.96.1:9229` — the Windows host IP from WSL,
NOT `127.0.0.1`), catches the code on `127.0.0.1:50000`, exchanges at
`oauth2.googleapis.com/token`, writes the store entry.

Client creds come from `~/cu130-slim/.env`
(`GMAIL_OAUTH_CLIENT_ID` / `GMAIL_OAUTH_CLIENT_SECRET`) — same client the
`gmail-ops` scripts use. Scopes: `gmail-scopes.txt` mirrors the set the
plugin's authorize URL requested.

## Verify

```bash
devin mcp list                    # gmail should lose the auth-required mark
# or from an agent session:
mcp_list_tools / mcp_call_tool on server "gmail"
```

If a tool call 401s, `devin mcp logout gmail` then re-run the seed.

## WSL → Windows CDP gotcha (learned 2026-12-03)

From WSL2, `127.0.0.1` is the WSL loopback — the Windows debug Chromes
are NOT there. Reach them via the WSL gateway IP
(`ip route | awk '/default/{print $3}'` → `192.168.96.1`):

| Port | Browser |
|---|---|
| `192.168.96.1:9229` | chrome-debug-profile (`start-chrome-debug.bat`) |
| `192.168.96.1:9223` | browser-novnc shared bridge |
| `192.168.96.1:9222` | claimed by a Lenovo WebView2 — do NOT use |

`/json/new?<url>` (PUT) opens a tab; `webSocketDebuggerUrl` +
`websocket-client` drives it (`gmail_consent_drive.py` helpers reused).

## Binary patch trick (kept for reference, not the fix)

`localhost` and `127.0.0.1` are both 9 bytes — you CAN in-place patch the
devin binary copy (`data.replace(b'localhost', b'127.0.0.1')`) to change
the advertised redirect. Verified working: the patched CLI does mint a
`127.0.0.1:8765` URL. It still fails at Google because the URI isn't
registered — that's why `mcp_oauth_seed.py` exists.
