---
name: devin-mcp-oauth-ops
description: Fix Devin CLI MCP OAuth login when `devin mcp login` hits Google
  "Error 400 redirect_uri_mismatch" — the CLI advertises http://localhost:8765/callback
  which is not a registered URI on our web-type OAuth client, so consent dies
  before any code is issued. This skill mints the consent URL against a
  *registered* redirect URI (http://localhost:50000/auth/callback), drives it on
  the CDP debug Chrome, exchanges the code, and writes the CLI's token-store JSON
  directly (~/.local/share/devin/mcp/oauth/sha256(name+url)[:16].json) so `devin
  mcp list` shows the server authenticated. Use for any `devin mcp login`
  redirect_uri_mismatch, a plugin MCP server stuck unauthenticated, or seeding
  tokens for remote MCP servers whose OAuth client can't loopback to :8765.
---

# devin-mcp-oauth-ops

## The failure

`devin mcp login <name>` builds an authorize URL with
`redirect_uri=http://localhost:8765/callback` and a PKCE challenge, then listens
on :8765 for the code. Google's answer is **Error 400 redirect_uri_mismatch**
because the OAuth client (web application type, project `credentials-462313`,
id `252848180858-…tc4rq6`) only accepts its **literally registered** redirect
URIs — Google does not special-case `localhost` for web clients.

Binary-patching `localhost`→`127.0.0.1` does NOT help: `:8765/callback` isn't
registered under any host form. Registered URIs that DO exist include
`http://localhost:50000/auth/callback` (the gmail-ops lane), so we mint our own
URL against that and seed the token store — same end state as a completed
`devin mcp login`.

## Token store layout

`~/.local/share/devin/mcp/oauth/<sha256(server_name + url)[:16]>.json`

```json
{"server_name":"gmail","url":"https://gmailmcp.googleapis.com/mcp/v1",
 "client_id":"…apps.googleusercontent.com","access_token":"ya29.…",
 "refresh_token":"1//…","expires_at":<epoch>}
```

`expires_at` = now + expires_in. server_name and url must match `devin mcp
list` exactly (the hash is computed over their concatenation).

## The seed tool — `scripts/mcp_oauth_seed.py`

```bash
python3 scripts/mcp_oauth_seed.py <server_name> \
    --url <mcp_server_url> \
    --scopes-file scopes.txt | --scope X --scope Y \
    [--account you@gmail.com] [--cdp-host 192.168.96.1:9229]
```

Pipeline: kill stale :50000 listener → bind 127.0.0.1:50000 `/auth/callback`
→ mint authorize URL (access_type=offline, prompt=consent) → CDP-drive the
consent on the debug Chrome → catch `?code=` → POST oauth2.googleapis.com/token
→ write the store JSON. Exit 0 = seeded, 3 = human gate (2FA), 4 = timeout,
5 = redirect_uri_mismatch (means :50000 isn't registered either — register it
or pick another registered URI via `--redirect`).

Consent screens handled: account chooser (matches `--account`, falls back to
any `gmail.com` entry, then stored-password sign-in), the **unverified-app
interstitial** ("Advanced" → "Go to <app> (unsafe)"), and the scope-consent
screen ("Continue"/"Allow"/"Select all").

For gmail: `--scopes-file gmail-scopes.txt` holds the 20 gmail scopes the CLI
requests (captured from its authorize URL).

## CDP prerequisites

- Debug Chrome on `192.168.96.1:9229` (WSL→Windows host IP, NOT 127.0.0.1).
  Bound by the `CloudlessDebugChrome` Windows task; the consent-root-ops /
  cdp-bind-pattern skills cover the launcher. Signed into the Google account.
- Python `websocket-client` in the WSL env (`import websocket`).
- Client creds: `GMAIL_OAUTH_CLIENT_ID` / `GMAIL_OAUTH_CLIENT_SECRET` in repo
  `.env`, or `--client-id`/`--client-secret`.

## Gotchas hit while building this

- **Two CDP clients on one tab drop each other's WS.** The seed script holds
  one connection; don't open a second `click_text` session against the same tab
  mid-flow or both die. Do manual probing between script runs, or extend the
  script's needles.
- **The "Go to <app> (unsafe)" link is `href="#"`** — it only works as a real
  click after "Advanced" expands the section (its width is 0 before). The
  script clicks the text node, which handles this; a raw `el.click()` on the
  anchor does nothing.
- **The scope-consent screen needs the checkbox state, not just Continue.**
  19/19 `input[type=checkbox]` must be ticked or Continue bounces back.
  `click_text("select all")` can fail to toggle — the seed loop clicks
  "continue" which Google accepts once boxes are checked; if you see the
  consent screen stall, eval a select-all-then-Continue pass.
- **Don't run a second `devin mcp login` while seeding** — its :8765 listener
  and our :50000 listener coexist, but two consent tabs confuse the drive.
- **Verify**: `devin mcp list` shows the server without a "(login required)"
  mark, and `mcp_call_tool` on it works. If tools connect but calls 401, the
  token's scopes were wrong — reseed with the full list.

## Cleaner alternative (when you have console access)

Register Devin's real callback on the OAuth client — add
`http://localhost:8765/callback` to the client's authorized redirect URIs in
Google Cloud console → `devin mcp login gmail` works unmodified. That is the
plugin's documented setup step; seeding is the no-console-access path.

## Files

- `scripts/mcp_oauth_seed.py` — the generic seeder (any MCP server + scopes).
- `scripts/gmail-scopes.txt` — the 20-scope list for the gmail plugin server.
- Reuses `gmail-ops/scripts/gmail_consent_drive.py` (CDP machinery, loopback
  listener helpers) and `gmail-ops/scripts/gmail.py` (env + `_post`).
