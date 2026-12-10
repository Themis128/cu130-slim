# LinkedIn Member Data Portability — LIVE 2026-12-10 (gate CLEARED)

## The breakthrough
The `r_dma_portability_self_serve` OAuth token was minted via the developer portal's OAuth Token Tools (`/developers/tools/oauth/token-generator`) on the phone Chrome CDP lane (serial 100.84.31.85:36485) — **no fresh LinkedIn login needed**, the existing session in that browser sufficed. This bypassed the dead :9225/:9229 browser lanes entirely.

- App: `cloudless-gr-dma-member` (developerApplication urn:li:developerApplication:265100977, Client ID 77bxosr5yjvagt)
- Token: 3-legged OAuth, scope `r_dma_portability_self_serve`, created 2026-12-10, ~12-month expiry
- Stored canonically as `LINKEDIN_MEMBER_DP_TOKEN` in the SocialAuto secret store (D1+Postgres verified via `cred_set.py`; store-only key, NO .env mirror by design — `env:False`/DIVERGED in cred_audit is expected)

## Verified live against api.linkedin.com
- `GET /rest/memberAuthorizations?q=memberAndApplication` → 200, authorization record present (`memberComplianceScopes:["DMA"]`, regulatedAt epoch ms) — changelog archiving ACTIVE
- `POST /rest/memberAuthorizations` → 409 (already on; consent auto-started archiving, per spec harmless)

## CRITICAL API version gotcha
DMA endpoints do NOT use monthly LinkedIn-Version. Every YYYYMM/`2026xxxx` returns `426 NONEXISTENT_VERSION`. The ONLY accepted value is:

```
Linkedin-Version: 202312
```

## Endpoint cheat sheet (all need `Authorization: Bearer $TOK` + `Linkedin-Version: 202312`)
- `POST /rest/memberAuthorizations` body `{}` — enable changelog archiving (manual fallback)
- `GET /rest/memberAuthorizations?q=memberAndApplication` — is archiving on, since when
- `GET /rest/memberSnapshotData?q=criteria&domain=INBOX&start=0` — full history of one domain, paginate start=0,1,2…
- `GET /rest/memberChangeLogs?q=memberAndApplication&startTime=<epoch-ms>&count=50` — new activity; max 50/call, 28-day lookback

## Ops notes
- Changelog only records activity from archiving start; snapshot API gives history.
- member DP token expiry is ~12 months (portal "Access (up to 1 Year)" option), NOT the usual 60 days — renewal = repeat OAuth Token Tools flow.
- Runbook lives in `.devin/skills/linkedin-portal-gates-ops/SKILL.md` (Member DP section, shipped PR #3423).
- LinkedIn browser sessions remain dead/captcha'd but are NO LONGER a blocker for Member DP data pulls.
