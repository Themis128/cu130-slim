# Meta infra crosscheck — findings RESOLVED 2026-12-11

Follow-up to the infra↔developer-app crosscheck (app 1936126137016578). All 7 findings addressed; residual items are platform-side gates, not config drift.

## Resolved
- **4 dead env Meta tokens** (META_ACCESS_TOKEN, META_CAPI_ACCESS_TOKEN, WHATSAPP_ACCESS_TOKEN, FACEBOOK_ADMIN_TOKEN — all subcode-460-killed by the Meta password change): repointed to the live whatsapp-row USER token via cred_set.py → store + Infisical prod + both .env mirrors. All containers recreated; hash `6c56f6936694` verified inside social-api, all 4 workers, celery-beat. cred_audit.py patched (both .devin + .cursor copies) to include META_*/FACEBOOK_ADMIN_TOKEN in PLATFORM_CRED_KEYS. web_analytics CAPI lane live again.
- **Instagram webhook**: app-level `instagram` object subscribed → /api/v1/messenger/webhook (fields messages+messaging_postbacks). Ingest code in messenger_api.py + services/messenger_api.py — PR #3538, auto-merge armed.
- **Stale revoked instagram|cloudless.gr fb_onboarding row** deleted via API DELETE (204). Note: social_accounts has account_type, NOT account_name.
- **INSTAGRAM_REDIRECT_URI**: NOT a defect — generic /oauth/{platform}/callback route exists (accounts.py:1380); instagram_client is a real BaseOAuth2; instagram_reauth.py comment explains localhost URI (sidecar can't reach it).
- **IG backup codes**: second rotation done via phone ADB — 5 fresh codes in store + all 4 .env mirrors hash-verified + ~/ig_backup_codes.enc. See mem:ig-backup-codes-refresh-2026-12.

## Blocked (platform-side, not fixable by config)
- **meta_infra.py chain** (system users, fresh ad account): BLOCKED by subcode 2859015 personal-account restriction ("temporarily blocked from performing this action"). Business verification = verified did NOT clear it. META_AD_ACCOUNT_ID stays on disabled act_657781691826702 for the same reason. Daily beat `meta-infra-retry` (10:00 UTC) auto-retries; rc3 = silent wait state.
- **App Review** submission 2047300442565813 still pending (7 perms, 0 live) — inside ≤20d window.

## Operational notes
- Docker "invalid cross distro token" during mass recreate = WSL fsbridge poison class (mem:wsl-fsbridge-ops). Orphan Created containers had hash-prefixed names; docker rm -f orphans → compose up -d recreated with fresh env. instagram-private-api had exited cleanly — restarted, healthy.
- ig_backup_codes.py nav is fragile when IG restores deep Accounts Center state (see mem update for failure modes + manual path).
- Meta password rotation remains forbidden (owner directive). TOTP rotation NOT needed — INSTAGRAM_TOTP_SECRET already live (socialauto-vault-3).
