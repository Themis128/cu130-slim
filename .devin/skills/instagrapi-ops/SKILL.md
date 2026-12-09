---
name: instagrapi-ops
description: >-
  Instagrapi (Instagram private mobile API) operations for SocialAuto —
  correct-creds checklist, the ClientNeedsUpgradeError version gate and
  its sessionid-import bypass, session caching/device settings, TOTP &
  challenge lanes, media_delete/account_edit recipes, and the sidecar vs
  in-process client topology. Distills upstream research (subzeroid/
  instagrapi issues #2773 #2800 #2881 #2971, CHANGELOG 3.0.x/3.2.x) plus
  the verified 2026-12-01 <redacted-retired-meta-password>-creds state. Use for instagrapi login
  failures, version-gate errors, IG post delete/edit via private API, or
  session/credential questions.
---

# Instagrapi Ops

Read `instagram-ops` (platform behavior) and `meta-web-auth-ops` (web-side
unlocks) first — this skill is the library-level ops layer underneath
`_publish_instagram` tier-1.

## Credential contract (verified 2026-12-01)

- `_publish_instagram` reads `settings.INSTAGRAM_USERNAME` /
  `INSTAGRAM_PASSWORD` — container env, populated from `~/cu130-slim/.env`
  at compose time. `INSTAGRAM_PASSWORD` is cloudless.gr's IG-native
  credential and is deliberately separate from the shared Meta Account
  password; read it from the secret store, never hard-code it.
- After ANY password rotation, containers must be recreated to pick up env —
  `docker inspect` env is frozen at create time; plain restart is not enough.
  Verify by hash or equality inside the container without printing the value.
- Secret store mirrors: `META_ACCOUNT_PASSWORD`, `INSTAGRAM_PASSWORD_T_BALTZAKIS`,
  `THREADS_PASSWORD`, `FACEBOOK_PASSWORD`, and `FB_PASSWORD` carry the shared
  Meta Account value. `INSTAGRAM_PASSWORD` remains the separate IG-native
  cloudless.gr credential.

## ClientNeedsUpgradeError — the version gate

Error: `Your version of Instagram is out of date. Please upgrade your app
to log in to Instagram.` (`error_type=needs_upgrade`, HTTP 400 on
`accounts/login/`).

Upstream truth (subzeroid/instagrapi):

- Login uses the **CAA flow** by default since 3.0.0; `login_legacy()` is
  the old flow and what actually raises needs_upgrade when CAA returns
  no session.
- **CRITICAL masking behavior** (#2881): `needs_upgrade` often hides the
  REAL failure — CAA first hits an account-recovery screen ("the password
  you entered is incorrect, use the link we sent to your phone") and the
  legacy fallback's needs_upgrade masks it. If you see needs_upgrade,
  **verify the password first** — it may genuinely be wrong even when
  everything looks right.
- Default app profile is `449.0.0.52.84` (3.0.20+); `448.0.0.0.20` and
  `446.0.0.49.77` remain selectable via `set_app("<version>")`. A saved
  settings blob from an older release carries a stale profile — retry
  with a FRESH client (no `load_settings()`) before blaming the version.
- Our container ships **3.2.22** — current. If needs_upgrade persists on
  verified-good creds, the account is likely in a recovery/checkpoint
  state server-side, not a version problem.

## The sessionid bypass (documented fallback)

Password login is not required for API use — a valid `sessionid` cookie
from ANY logged-in instagram.com session works:

```bash
# sidecar lane (aiograpi-rest :8011)
python3 .devin/skills/instagram-ops/instagram-personal-reconnect/scripts/import-sessionid.py <account_id> <sessionid>

# in-process lane (inside social-api)
python3 -c "
from instagrapi import Client
cl = Client()
cl.login_by_sessionid('<sessionid>')
cl.dump_settings('/app/uploads/.instagrapi/<username>.json')"
```

Sessionid sources:
- bridge :9223 → `POST /session/cookies` while logged into instagram.com
- phone Chrome CDP (`adb forward tcp:9555 localabstract:chrome_devtools_remote`
  — phone-web-auth-ops) → `document.cookie`
- `/app/uploads/.instagrapi/{username}.json` — cached session blob
  (6-day TTL in `InstagrapiClient`; refresh by re-login or re-import)

Gotcha: a sessionid from a session Meta invalidated (password rotation,
security sweep) is DEAD — re-mint after unlock, don't resurrect.

## Operation recipes

```python
cl = Client()
cl.delay_range = [2, 4]               # human pacing
cl.login(USERNAME, PASSWORD)          # or login_by_sessionid / set_settings

cl.media_delete(media_id)             # owner-only; MediaNotFound otherwise
cl.account_edit(external_url='https://…')   # the IG "links" field —
                                          # bio text URLs are NOT clickable
cl.account_info()                     # biography, external_url, follower_count
cl.dump_settings(path)                # persist session blob
```

## Error taxonomy → action

| Error | Means | Do |
|---|---|---|
| `ClientNeedsUpgradeError` | legacy login rejected; often masks recovery/bad-password | verify creds → fresh client → sessionid import → if still failing, account is checkpointed (meta-web-auth-ops) |
| `ChallengeRequired` | security code sent (SMS/email) | resolve via challenge_code_handler or web unlock first |
| `TwoFactorRequired` | TOTP needed | pass `verification_code=pyotp.TOTP(META_TOTP_SECRET).now()` to login() |
| `BadPassword` | wrong password | sync creds (rotation happened) |
| `PleaseWaitFewMinutes` | rate limit | back off — do NOT retry-loop, IG compounds it |
| `MediaNotFound` on delete | wrong owner session or post gone | check `cl.user_id` vs post owner |

## Topology

- **In-process**: `app/services/instagrapi_client.py` — per-username Client
  cache, `asyncio.to_thread` dispatch, `INSTAGRAM_PROXY` (default
  `socks5://warp-proxy:1080`) because IG blocks datacenter IPs.
- **Sidecar**: aiograpi-rest at `:8011` — session stored in
  `social_accounts.meta_data.private_api_session_id` /
  `private_api_settings`, restorable via `PATCH /auth/settings`.
  Image is BUILT locally (`instagram-private-api/Dockerfile`, tagged
  `subzeroid/aiograpi-rest:latest`) with aiograpi>=2.1.23 + socksio —
  do NOT let compose pull the upstream `:latest` (it ships aiograpi
  1.0.9 whose password login crashes on the retired `qe/sync/`
  endpoint). Rebuild via
  `docker compose -f deploy/socialauto-standalone/docker-compose.yml build instagram-private-api`
  from the `cu130-slim-deploy` checkout, then `up -d --no-deps`.
  The old container-local `mixins/password.py` plaintext-fallback
  patch (`#PWD_INSTAGRAM_BROWSER:10:` when `ig-set-password-encryption-key-id`
  headers are absent) is NOT baked — if password login ever hits that
  crash on 2.x, re-apply it inside the container or extend the
  Dockerfile. Note: account-wide private-API login is currently
  hard-gated (CAA/bloks) — sessionid import is the working lane.
- Fallback chain in `_publish_instagram`: instagrapi → web API
  (`sessionid` direct) → sidecar → Graph API.

## Anti-patterns

- Don't retry-loop failed logins — each attempt can re-trigger the
  checkpoint (Meta-side cooldown grows).
- Don't `load_settings()` a blob minted by a much older instagrapi —
  stale app profile = needs_upgrade false positive.
- Don't log sessionid/settings/passwords — they are full-credential
  equivalents.
