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

## Battle test 2026-12-10 (all live-verified)

- memberAuthorizations 200 — DMA archiving ACTIVE (regulatedAt set).
- memberChangeLogs 200 — 50 events in last 28d (posts, reactions, reposts); paginate start=0,50,…; `startTime` MUST be integer epoch-ms (float → 400 type error).
- memberSnapshotData record counts: INBOX 1569 msgs, CONNECTIONS 696 (name/company/position/email-URL fields — feeds contact-harvest-ops without CSV export), ARTICLES 152, SKILLS 94, INVITATIONS 58, POSITIONS 12, EDUCATION 7, ENDORSEMENTS 3, PROJECTS 3, LANGUAGES 2, ORGANIZATIONS 1, PROFILE 1, RECOMMENDATIONS 1.
- Valid domain but empty → 404 No data found (PUBLICATIONS, PATENTS, COURSES).
- Unsupported → 400 (MESSAGES, POSTS, SHARES, FOLLOWING, NOTIFICATIONS, JOBS, ADVERTISEMENTS, VERIFICATIONS, SERVICES).
- Snapshot pagination: count=10 default, next links carry start=N.

## Full battle test 2026-12-10 (75 domains probed)

- 16 live domains: PROFILE 1, POSITIONS 12, EDUCATION 7, SKILLS 94,
  ENDORSEMENTS 3, RECOMMENDATIONS 1, ARTICLES 152, PROJECTS 3,
  LANGUAGES 2, ORGANIZATIONS 1, INVITATIONS 58, INBOX 1569,
  CONNECTIONS 696, GROUPS 93, CERTIFICATIONS 142, SEARCHES 5083.
- KEY FINDING: each domain returns ALL records in ONE chunk — the
  snapshotData list inside element[0] is the complete export (INBOX
  1569 msgs, SEARCHES 5083 queries in a single response). start>0 → 404.
  The `paging.total` field is misleading; don't paginate snapshots.
- changeLogs paginates properly (start=0,50,… all 200, 50/page).
- POST /rest/memberAuthorizations → 409 already-on (idempotent, spec-harmless).
- /v2/userinfo → 403 ACCESS_DENIED — token carries ONLY
  r_dma_portability_self_serve, no openid/userinfo scope (expected).
- Worker consumer: celery beat `linkedin-portability-sync` daily 09:30,
  reads secret fresh each sweep via secret_store.get; single LinkedIn
  person account → bare-token attribution correct (JSON
  {token,account_id} pin available if a 2nd person account ever appears).
