# Gmail codecov-notification triage — 2026-12-10

## What happened
User forwarded one codecov[bot] GitHub notification email (PR #3352, cu130-slim — already MERGED) and asked to address it plus "all the same emails" in Gmail, deleting after resolution.

## Actions taken
- gmail-local MCP (`gmail_search`) found codecov[bot] notification emails from `notifications@github.com` — GitHub notification emails carry the bot comment in the body; sender is notifications@github.com, so `from:codecov` does NOT match. Working query: `from:notifications@github.com codecov`.
- Collected all **78** matching message IDs via direct Gmail API (paginated `messages.list`, maxResults 500).
- Verified all referenced PRs resolved: extracted `(PR #NNNN)` from subjects → 72 unique PRs, all MERGED or CLOSED (a few ancient #6/#22 out of gh list range). Nothing actionable — codecov reports are advisory even when ❌ patch coverage.
- Trashed all 78 via `POST /gmail/v1/users/me/messages/batchModify` `{ids, addLabelIds:["TRASH"]}` using the **gmail-send-token.json** (gmail.modify scope). batchModify returns HTTP 204 empty body — a naive json.loads on the response throws; the call succeeded. Verified: 0 remaining in inbox query.

## Key gotchas for future runs
- **gmail-local MCP has NO delete/trash tool** (search/read/send/drafts only). Deletion lane = import `/home/tbaltzakis/.local/share/gmail-local-mcp/gmail_mcp.py` as a module and use `gm.send_api(path, payload, method)` (gmail.modify token at `/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/secrets/gmail-send-token.json`, auto-refreshes via `gcp-oauth.keys.json`). `gm.READ_API` uses the readonly token.
- **CANONICAL TOOL EXISTS**: `.devin/skills/gmail-platform-triage/scripts/gmail_platform_triage.py` (skill `gmail-platform-triage`) already does scan + trash for platform mail categories incl. github — use it next time instead of hand-rolling; it reads tokens from repo `.env` (`GMAIL_SEND_TOKEN_JSON` etc.). This session hand-rolled before discovering the skill.
- Trash ≠ permanent delete: ~30-day recovery window, matching mail-triage-ops convention — only trash after the underlying issue is resolved.
- Second mailbox themis.baltzakis@gmail.com has its own gmail.modify refresh token (`GMAIL_REFRESH_TOKEN_THEMIS_BALTZAKIS_GMAIL_COM`) if needed.
