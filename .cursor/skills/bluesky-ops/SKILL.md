---
name: bluesky-ops
description: >
  Bluesky (AT Protocol) integration in SocialAuto — the bluesky_api.py client
  (createSession app-password auth, uploadBlob, createRecord with richtext
  facets), the /api/v1/bluesky connect/status endpoints, feed-style publish
  wiring in publishing.py, and the bluesky_tool.py ops CLI. Use for Bluesky
  account connection, publishing, DID/handle/facet issues, or self-hosted
  PDS configuration.
---

# Bluesky ops

Bluesky is SocialAuto's first **AT Protocol** platform — fully free, no app
review, no OAuth dance. Credentials are `handle` + **app password** (created
at Bluesky Settings → App Passwords); the app password is stored encrypted in
`access_token_enc` and a fresh `createSession` runs per publish, so there is
no token-expiry path.

## Connect

```
POST /api/v1/bluesky/connect
{ "handle": "cloudless.gr", "app_password": "xxxx-xxxx-xxxx-xxxx",
  "pds_url": "https://bsky.social" }   # pds_url optional — self-hosted PDS OK
```

Connect does a real `createSession` — bad passwords fail at connect time with
the PDS error surfaced. `account_id` = DID (`did:plc:…`), `username` = handle.

## Ops tool

```bash
docker exec social-api python3 /app/scripts/bluesky_tool.py <cmd>
```

- `accounts` — connected Bluesky accounts (id, handle, DID, PDS)
- `status` — live session + profile (followers/follows/posts)
- `facets "<text>"` — dry-run facet detection; shows byte offsets and
  detected link/mention/tag spans without posting

## Publish path

`platform="bluesky"` in `publishing.py` dispatch → `_publish_bluesky`:

- **Text ≤300 graphemes** (truncated to 295). The auto_assembled caption +
  hashtags often exceed this — keep Bluesky copy tight.
- **Media required** (owner rule): images → `app.bsky.embed.images` (≤4,
  ≤2MB each, jpg/png/webp/gif, aspectRatio hint from PIL); video →
  `app.bsky.embed.video` (ONE mp4 ≤300MB — video replaces images).
- **Facets**: Bluesky does NOT auto-link. `build_facets()` annotates URLs,
  @mentions (resolved to DIDs via getProfile — unresolvable mentions are
  dropped, not posted broken), and #hashtags with UTF-8 **byte** offsets.
- Success → `platform_post_id` = AT URI (`at://did:plc:…/app.bsky.feed.post/<rkey>`),
  `platform_url` = `https://bsky.app/profile/<handle>/post/<rkey>`.

## Engagement lane (2026-12-10)

Engagement runs through the standard SocialAuto pipeline — no direct-act
script (retired 2026-12-10: ungated replies bypassed the quality/grounding/
serena/human-gate chain). `ingest_bluesky_feed` (celery beat hourly :10)
pulls timeline + one rotated niche `searchPosts` query into
`engagement_candidates`; `dispatch_engagements` scores/gates/drafts and
`engagement_actors/bluesky_actor.py` executes like / repost / reply via
`app.bsky.feed.like|repost|post` records. Session reuse + persisted JWT
refresh in `account.meta_data["bsky_session"]`; `bsky_backoff_until`
(120 min) gates callers during createSession 429 storms; actor maps API
429s to `skip` + backoff so rate limits never fail rows permanently.

## Constraints / honest notes

- No DMs via this client (chat.bsky.* needs a separate scope setup).
- No OAuth — app password only. If Bluesky ever requires scoped OAuth for
  third-party apps, this client needs the DPoP/PAR flow.
- Rate limits are per-PDS; bsky.social is generous for normal posting.
- Self-hosted PDS is supported via `pds_url` at connect time.

## Status / verification

```
GET /api/v1/bluesky/{account_id}/status
```
→ live createSession + getProfile (followers/follows/posts counts).

## Related

- `x-content-ops` — Bluesky inherits the dev-voice lane (text-first posts
  with links are the AT-native format); the media-required rule still applies.
- `social-content-core` — funnel/quality rules; Bluesky is a brand-funnel
  surface (Polar CTA), not FB-Stars.

## Provisioning (bsky_provision.py)

`.devin/skills/bluesky-ops/scripts/bsky_provision.py` — three cred paths:

```bash
# have the account's MAIN password → fully automated
bsky_provision.py from-password --handle <h> --password <pw>
#   createSession → createAppPassword → POST /api/v1/bluesky/connect

# create a NEW account (bsky.social requires phone SMS since 2026-10)
bsky_provision.py create --handle cloudless-gr.bsky.social --email <e>
#   → prints the phone-verification requirement; then:
bsky_provision.py create --handle ... --email ... --phone +30X... --code <SMS>
#   → createAccount → app password → connect. Prints the main pw — save it.

# paste an existing app password straight in
bsky_provision.py connect --handle <h> --app-password <xxxx-xxxx-xxxx-xxxx>
```

Facts learned 2026-10-29: `requestPasswordReset` returns 200 for ANY email
(anti-enumeration); `cloudless.gr` + `cloudless.bsky.social` are the SAME DID
(`did:plc:m5rblmnkvg2rlbftvcqdnsqs` — domain-verified, registered email
unknown); `createAccount` on bsky.social fails `InvalidPhoneVerification`
without `verificationPhone` + `verificationCode`.

## Session failure → rotation

- `status` showing `401 AuthenticationRequired / Invalid identifier or
  password` = stored app password dead → `bluesky_tool.py rotate`
  (needs `BSKY_MAIN_PASSWORD` in env — pass via
  `docker exec --env-file <(grep ^BSKY_MAIN_PASSWORD= .env)`).
- `429 RateLimitExceeded` on `createSession` is PDS-side throttling of
  BOTH session attempts — it is NOT transient-second; the window lasts
  ~30-60 min. Don't hammer rotate — retry once later. Verified
  2026-12-03: 401 session + 429 on both session and rotate.

## createSession rate caps (verified 2026-12-03)

The PDS throttles createSession at TWO levels: ~30/5min AND ~300/day per
IP+handle. A revoked-account heal loop that rotates every 75min burns the
daily cap and 429s for the rest of the day — observed live: 10h of spaced
retries all 429. Correct pattern: (a) once a session exists, REUSE it
(access JWT ~2h, refresh JWT ~90 days — refresh, don't re-login); (b) if
revoked, rotate at most a few times per day; (c) the autoheal bsky-rotate
probe self-recovers once the daily window resets — do not hammer manually.

## 2026-12-03 — email-token recovery lane (proven live, fully unattended)

`scripts/bluesky_recover.py` recovers a revoked/lost bluesky account with
ZERO browser, captcha, or human input:

1. `com.atproto.server.requestPasswordReset` — no session needed, no real
   rate limit, always 200 (anti-enumeration).
2. Poll Gmail for "Password Reset Requested" from noreply@bsky.social —
   the token is `[A-Z0-9]{5}-[A-Z0-9]{5}` in the PLAINTEXT part.
3. `com.atproto.server.resetPassword` → `createSession` →
   `createAppPassword` → update row + .env + social_secrets.

Hard-won facts:
- **createSession is limited to 10/DAY** (`RateLimit-Policy: 10;w=86400`,
  visible in response headers on a 401 — a wrong-password probe is the
  cheap way to read the bucket). The Dec-2/3 permanent-429 incident was
  SELF-INFLICTED: a 75min retry loop (~19+/day, 2-3 sessions each)
  saturated the bucket. Never retry-loop createSession — backoff must
  be ≥12h.
- **Handles get renamed**: the DB row carried `tbaltzakis.bsky.social`
  which no longer resolves (HandleNotFound) — the account is now
  `cloudless.gr` (did:plc:isl4yqjzxu3s7qwah24cb5xv). Before any rotation,
  `resolveHandle` the stored username; a stale handle produces misleading
  "Invalid identifier or password" on every attempt.
- Reset tokens expire in minutes — the whole chain must run in one script.
- The registered email for cloudless.gr is baltzakis.themis@gmail.com
  (readable via the gmail-token.json OAuth lane).
- Recovered live 2026-12-03: reset → fresh app password → row active,
  session verified, .env + social_secrets (`BSKY_MAIN_PASSWORD`,
  `BSKY_APP_PASSWORD`) synced. autoheal `bsky-rotate` probe now uses this
  lane at 12h cadence instead of hammering rotation.
