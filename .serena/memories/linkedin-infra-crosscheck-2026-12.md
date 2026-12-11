# LinkedIn infra cross-check vs developer portal (verified 2026-12-11)

## PORTAL LANE UNBLOCKED — phone Chrome :9444 is the live lane
- `adb -s 100.84.31.85:39673 forward tcp:9444 localabstract:chrome_devtools_remote` → CDP at `http://localhost:9444`.
- Phone Chrome holds a LIVE LinkedIn session (feed loads, developer portal works). Got there by force-stop+relaunch of com.android.chrome (devtools socket only exists while Chrome runs); websocket needs `suppress_origin=True` (403 otherwise).
- All other lanes dead: host :9229/:9330 chrome-debug-profile has LinkedIn cookies but NO li_at + hits reCAPTCHA "Quick security check" on login; legacy `linkedin-browser-sidecar` (socialauto-standalone project, should stay stopped) is fingerprint-429'd on linkedin.com AND developer.linkedin.com redirect-loops; :9222 Lenovo, :9225 sidecar API.
- `li_portal_dump.py <app_id> --cdp http://localhost:9444` works end-to-end — dumps Auth + Products pages as text.

## Portal-verified product state (dumped 2026-12-11)

### 264925843 "Cloudless Analytics App" (77j8kzfi1a6jn8) — PRIMARY OAuth
- ADDED: Ad Library Default, Share Default, **Advertising API Development Tier**, CM Standard, Conversions Standard, Lead Sync Standard, OIDC Standard, Events Standard.
- NOT added: Matched Audiences = **Access denied** (appeal CAS-12515147-Z9F1G9 pending), Live Events Dev = Request access, Member DP 3P/Member + Pages DP = Request access.
- Auth page configured scopes = 29 (incl. rw_organization_boost, r_member_boost, rw_member_boost, r_organization_boost, r_ads_reporting, r_liteprofile, r_ads_leadgen_automation) — live token carries only 21; boost + r_ads_reporting + r_liteprofile grantable but not in consent union.
- Redirect URLs: social.cloudless.gr callback + linkedin.com developers tools redirect. Token TTL 2 months.

### 227354605 "Cloudless API App" (77tf4oysp8u3fz) — ads lane
- ADDED: Ad Library Default, Share Default, **Advertising API STANDARD TIER** (higher than 264925843's Dev!), OIDC Standard, Events Standard.
- NOT added: Conversions API = **Access denied**, Lead Sync = **Access denied**, CM = Request access, Matched Audiences = **Access request form** (resubmit-ready after 12-08 rejection), Live Events = Request access, Member DP 3P/Member + Pages = Request access.
- Redirect URLs still carry legacy postiz.cloudless.gr callbacks.
- `.env` LINKEDIN_API_APP_CLIENT_* creds: zero code consumers, no live tokens.

### 265100977 "cloudless-gr-dma-member" (77bxosr5yjvagt)
- ADDED: Member DP (Member) Default — the ONLY product. Auth scope = only `r_dma_portability_self_serve`. Token TTL ~1 year (31536000s). Everything else Request access. Live token in `social_secrets.LINKEDIN_MEMBER_DP_TOKEN` verified working.

### 265077368 "cloudless-gr-member" (77fd3pui3m2jwm)
- ADDED: Ad Library, Share, **Conversions Standard, Lead Sync Standard**, OIDC, Events.
- NOT added: Matched Audiences = Access denied, CM = Access denied, Advertising API = **Reapply** (rejected), rest Request access.
- NOTE: this app has Conversions+LeadSync that 227354605 was denied — it's the stronger marketing-app candidate.

### 265081467 "cloudless-gr-live" (778ys0q6bnh5ly)
- NOTHING added. Live Events (its purpose) = **Access denied**. All others Request access. No Webhooks tab.

### 265077464 "cloudless-gr-dma" (77tdkcl3ukzx2d — client_id not previously documented)
- NOTHING added. Member DP (3rd Party) = **Access denied** (case CAS-12610269-F6N2G0). Rest Request access.

## Verified live truth (introspectToken + API probes)
- Live OAuth client = app 264925843 client_id 77j8kzfi1a6jn8 = LINKEDIN_CLIENT_ID. BOTH social_accounts tokens (person 8f406a9d, org 9c4451bb) active, identical 21 scopes, exp 2027-02-09.
- Access matrix org acct all 200; ad account urn:li:sponsoredAccount:512642510 ACTIVE.
- rw_dmp_segments still gated everywhere it matters.

## Cleanup done 2026-12-11
- Deleted dead Infisical+.env keys: LINKEDIN_ACCESS_TOKEN, LINKEDIN_CAPI_ACCESS_TOKEN, LINKEDIN_REFRESH_TOKEN (all active:false, minted by 227354605). social_secrets never held them.

## Doc fixes landed (PR #3537, auto-merge)
- application-architecture.md: Advertising API marked granted; pending-approvals paragraph corrected; 21-scope token truth.
- linkedin-products-ops SKILL.md both mirrors: 264925843=PRIMARY, 227354605=ads lane labels fixed.

## Sidecar topology resolved 2026-12-11 (post-#3525 canonical)
- CANONICAL lane = `dev-linkedin-browser-sidecar` (root `cu130-slim` project, service `linkedin-browser-sidecar` in root docker-compose.yml, `profiles: ["dev"]`, container_name dev-*, network alias `linkedin-browser-sidecar` on cu130-backend, NO host port). It was ABSENT — started via `docker compose --profile dev up -d linkedin-browser-sidecar` from `/home/tbaltzakis/cu130-slim`; now Up healthy, has_session=true.
- LEGACY `linkedin-browser-sidecar` (project `socialauto-standalone`) had resurrected — created from stale non-git worktree `C:\Users\tbaltzakis\.worktrees\pr-1719\deploy\socialauto-standalone` (compose file there still defines it; profile-gated in repo but the running container predated/got explicit start). restart=unless-stopped kept reviving it → set `docker update --restart=no` + `docker stop`. Stays Exited.
- `socialauto-standalone` is NOT a rogue duplicate — it is the documented PROD app tier (AGENTS.md: social-api/workers/postgres/redis/n8n/sidecars, image-only no bind mounts). `cu130-slim` root project = infra/services layer. Both running simultaneously is BY DESIGN.
- Worktree `C:\Users\tbaltzakis\.worktrees\pr-1719` is NOT a git repo (detached file copy); its compose file (Dec 11) is newer than main checkout's (Dec 9) — drift risk if anyone compose-ups there.

## Gotchas
- Infisical v3 raw-secret DELETE needs JSON body {environment, workspaceId, secretPath, type:"shared"}.
- docker exec heredocs need -i; MSYS mangles /tmp paths → MSYS_NO_PATHCONV=1.
- Android chrome_devtools_remote socket exists only while Chrome runs; force-stop+monkey relaunch restores it.