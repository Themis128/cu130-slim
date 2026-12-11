# LinkedIn infra cross-check vs developer portal (verified 2026-12-11)

## Verified live truth (introspectToken + API probes, no portal needed)
- Live OAuth client = app **264925843** "Cloudless Analytics App" client_id `77j8kzfi1a6jn8` = `.env` `LINKEDIN_CLIENT_ID`. BOTH `social_accounts` tokens (person `8f406a9d-…`, org `9c4451bb-…`) introspect **active**, identical **21 scopes**, `auth_type=3L`, exp **2027-02-09**.
- Scope set: openid, profile, email, r_1st_connections_size, r_ads, **rw_ads**, rw_conversions, r_events, rw_events, r_marketing_leadgen_automation, r_member_postAnalytics, r_member_profileAnalytics, r_organization_admin, r_organization_followers, r_organization_social, r_organization_social_feed, rw_organization_admin, w_member_social, w_member_social_feed, w_organization_social, w_organization_social_feed.
- **Advertising API = GRANTED** (Development Tier approved 2026-11-17). Doc drift fixed 2026-12-11. `r_ads_reporting` is grantable on the app but NOT in the current consent union — add to authorize scope list if reporting endpoints get used.
- Access matrix on org acct all 200: userinfo, networkSizes (72 conns), followerStatistics, organizationAcl, organization, org_posts, socialMetadata (react+comment). Ad account `urn:li:sponsoredAccount:512642510` ACTIVE.
- **rw_dmp_segments still gated** — Matched Audiences appeal `CAS-12515147-Z9F1G9` pending; `li_grant_watch.py` auto-detects. Do NOT file duplicates.
- Member DP: `LINKEDIN_MEMBER_DP_TOKEN` lives ONLY in `social_secrets` table (app 265100977); memberAuthorizations live for `urn:li:person:ZmaWDq8HL_`, scope DMA.

## App role map (corrected)
- `264925843` = PRIMARY OAuth client (all live tokens).
- `227354605` "Cloudless API App" `77tf4oysp8u3fz` = ads/marketing lane. `.env` `LINKEDIN_API_APP_CLIENT_*` present but **zero code consumers**; no live tokens minted by it.
- `265077368` member, `265081467` live-events, `265077464` dma-3p = watch-only lanes.

## Cleanup done 2026-12-11
- Deleted dead (active:false) Infisical+`.env` keys: `LINKEDIN_ACCESS_TOKEN`, `LINKEDIN_CAPI_ACCESS_TOKEN`, `LINKEDIN_REFRESH_TOKEN` (all minted by 227354605). Consumers were already dead-auth: `linkedin-ads` MCP server env + `human-gate-ops/scripts/cmapi-check.sh` (now reports "no LINKEDIN_ACCESS_TOKEN" — truthful).
- `social_secrets` table never held them; nothing else references them.

## Still blocked — portal half
No CDP lane has a live LinkedIn session (host :9229 login wall, phone :9444 security-check wall). `li_portal_dump.py`/`li_products_matrix.py` product-tile verification waits for one manual LinkedIn login on the debug Chrome.

## Gotchas
- Infisical v3 raw-secret DELETE needs JSON body `{environment, workspaceId, secretPath, type:"shared"}` — query params alone → 422.
- `docker exec` heredocs need `-i` for stdin.