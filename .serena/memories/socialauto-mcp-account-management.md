# Serena social-account management via SocialAuto MCP (owner directive 2026-12-09)

## Serena manages ALL social accounts via the SocialAuto MCP (owner directive 2026-12-09)

- All social account management MUST go through the SocialAuto platform's own
  MCP server — never direct DB writes, never direct platform API calls
  outside the pipeline. The MCP lane is the management surface: 35 tools
  (accounts, posts, publishing, media, analytics, Messenger, Telegram).
- Driver: `.devin/skills/socialauto-mcp-server/scripts/socialauto_mcp_call.py`
  — stdio JSON-RPC over `docker exec social-api python3 -m app.mcp.server`.
  Validated live 2026-12-09: `get_account` returns full account records
  (scopes, status, tokens metadata).
- Known artifact: `list_accounts` returns `[]` when the server's internal
  team context differs from the accounts' team — use `get_account` with
  known ids, or resolve ids from Postgres read-only when enumerating;
  writes/updates always through the MCP tools.
- X re-auth completed 2026-12-09 via `/api/v1/auth/oauth/twitter/authorize`
  — minted with an in-container signed JWT (create_access_token with sub +
  team_id), one user consent click. like.write scope granted; the 45 failed
  likes retry through normal cadenced sweeps (never mass-fired).
- Viber gate verified dead-end by platform policy: bot creation is
  commercial-only since 2024-02 — no automation lane; do not retry.
