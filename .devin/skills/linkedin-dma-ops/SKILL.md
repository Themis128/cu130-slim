---
name: linkedin-dma-ops
description: LinkedIn Member Data Portability (DMA) data pulls — member snapshot + changelog via the r_dma_portability_self_serve token. Use for pulling the member's own LinkedIn activity archive (posts, messages metadata, profile changes) into SocialAuto, checking archiving status, or renewing the DMA token. Tool: backend/scripts/linkedin_dma_tool.py (run inside social-api).
---

# LinkedIn Member Data Portability ops

Pulls the signed-in member's own LinkedIn data through the DMA (Digital
Markets Act) portability APIs — the only sanctioned bulk-export lane.
Distinct from the portal gates skill (`linkedin-portal-gates-ops`), which
covers *getting access*; this skill covers *using it*.

## Access state (verified live 2026-12-10)

- App `cloudless-gr-dma-member` (developerApplication
  `urn:li:developerApplication:265100977`), scope
  `r_dma_portability_self_serve`.
- Token: `LINKEDIN_MEMBER_DP_TOKEN` in the SocialAuto secret store
  (store-only key — never mirrored to `.env`). ~12-month validity via the
  portal's "Access (up to 1 Year)" option.
- Changelog archiving is ACTIVE (`memberAuthorizations` returns the DMA
  authorization record; `POST` returns 409 = already on, harmless).

## The version pin — read before debugging 426s

**All DMA endpoints accept ONLY `Linkedin-Version: 202312`.** Monthly
`YYYYMM` versions (202601…202610) all return
`426 NONEXISTENT_VERSION`. This is unrelated to the CM API's monthly
versioning — do not "fix" it to match `linkedin-cm-ops`.

## Tool

Run inside the social-api container:

```bash
docker exec social-api python scripts/linkedin_dma_tool.py probe       # token liveness
docker exec social-api python scripts/linkedin_dma_tool.py status      # archiving on? since when
docker exec social-api python scripts/linkedin_dma_tool.py enable      # force archiving (409=already on)
docker exec social-api python scripts/linkedin_dma_tool.py changelog [start_ms] [count]  # ≤50/call, 28d lookback
docker exec social-api python scripts/linkedin_dma_tool.py snapshot INBOX [start]         # full domain history, paginate start=0,1,2…
```

`changelog` with no args defaults to the last 28 days (the API lookback
limit). Elements carry `resourceId` URNs (e.g. `urn:li:share:…`),
`method` (CREATE/UPDATE/DELETE), `activity.lifecycleState`, and domain
payloads under `specificContent`.

## Renewal

Token expiry (~12 months) or revocation → repeat the OAuth Token Tools
flow in `linkedin-portal-gates-ops` SKILL.md step 4 (portal
`/developers/tools/oauth/token-generator`, same app + scope), then
`cred_set.py LINKEDIN_MEMBER_DP_TOKEN --value-stdin`.

## Rules

- The token is member-scoped self-serve data — do not feed it into
  org/page endpoints; wrong API family returns 403.
- Respect LinkedIn rate guidance: paginate `snapshot`/`changelog` with
  delays; `count` max is 50.
- Data is PII — store pulls in the datalake/analytics surfaces only,
  never in plaintext memory files.
