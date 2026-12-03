# instagram-growth-ops — official-Graph discovery + phone-act growth loop

Canonical orchestration skill for growing `@cloudless.gr` on Instagram. It
combines the compliant lanes instead of pretending one API can do everything:

1. **Official Graph discovery** — a Facebook-login or Unified Login IG token
   reads hashtag and Business/Creator media, then seeds `engagement_candidates`.
2. **Existing SocialAuto pipeline** — scoring, quality gates, caps, human
   approval, audit rows, and dispatch stay in `engagement.py`; do not bypass.
3. **Official likes only** — automatic IG API acts are limited to the Like
   Media API (`instagram_manage_engagement`) documented in
   `instagram-likes-api-ops`.
4. **Phone-only acts** — follows, follow-backs, arbitrary comments, Stories,
   and anything else with no official API stay in `instagram-engagement` on
   the Galaxy S22+, paced and content-aware.

`queue_engagement treats `source=ig-business-growth` as a niche-prequalified
visibility touch: thin captions still land only as conservative likes, never
ungrounded comments. Sensitive-content kill-switch rules still apply.

## Auth lane — Instagram API with Unified Login

Use Unified Login when the Meta app dashboard exposes **API setup with Unified
login**. Configure `INSTAGRAM_CONFIG_ID`; optionally set numeric
`INSTAGRAM_FALLBACK_ACCOUNT_IDS` for same-portfolio cases where Meta returns
an empty `assigned_instagram_accounts` edge. Mint the consent URL with:

```bash
scripts/mint_authorize.sh instagram-unified [container]
# or GET /api/v1/auth/oauth/instagram-unified/authorize?team_id=<uuid>&preferred_username=cloudless.gr
```

The callback still lands on the Facebook callback URL. Backend behavior:
config_id login with `prompt=login` → exact code exchange → `debug_token`
scope verification → `/me?fields=client_business_id` →
`/me/assigned_instagram_accounts` → stores `login_type=unified_login`,
`token_kind=business_integration_system_user`, actual scopes, expiry, and
client business id. `instagram_manage_engagement` is never invented; if it is
absent, the row stays truthful and the growth orchestrator will not select it.

## Tools

Backend candidate seeder (inside `social-api`):

```bash
docker exec -e DEBUG=false social-api python3 /app/scripts/ig_growth_orchestrator.py --dry-run
docker exec -e DEBUG=false social-api python3 /app/scripts/ig_growth_orchestrator.py --execute
```

Host session wrapper:

```bash
python3 .cursor/skills/instagram-engagement/scripts/ig_business_growth_session.py
python3 .cursor/skills/instagram-engagement/scripts/ig_business_growth_session.py \
  --execute --follow-backs 3 --follows 3
```

The wrapper is dry-run by default. In execute mode it verifies the active
phone identity as `cloudless.gr` before any phone act.

## Official constraints discovered/verified

- `ig_hashtag_search`: max **30 unique hashtags per rolling 7 days**.
- `GET /{ig-user-id}/recently_searched_hashtags?limit=30` is the official
  budget pre-check; it returns ids only, so the orchestrator is conservative
  when trimming new tags.
- Hashtag `top_media`/`recent_media` cannot return the author's `username`;
  candidates keep the media id + permalink and use `hashtag:<tag>` as the
  audit placeholder. The official like endpoint needs only the media id.
- `business_discovery` works only for public Business/Creator accounts and
  does not expose their followers. It is suitable for adjacent-account
  engagement, not follower harvesting.

## GitHub research outcome (2026-12-03)

Reviewed current open-source implementations rather than guessing endpoints:

- `adelaidasofia/instagram-mcp` (22★, MIT) — official Graph MCP, multi-account,
  publish/comments/analytics/review-gated DMs, no private API.
- `IvanBBaev/instagram-mcp` (9★, MIT) — 28 official-Graph professional-account
  tools; documents the `recently_searched_hashtags` budget endpoint.
- `thenavidm/instagram-mcp` (5★, MIT) — clear three-lane model: Instagram
  Login, Facebook Login, and risky unofficial private API.
- `Inoue-AI/Inoue-AI-Instagram-SDK` (MIT) — typed async Python SDK reference.

Decision: **do not vendor or replace SocialAuto's client**. These repos
validate the architecture, but SocialAuto already has account/token storage,
quality gates, audit rows, human approval, phone acts, and publishing. We
adopted the correct missing piece — the hashtag-budget endpoint — into
`app/services/instagram_api.py` and the growth orchestrator. Private-API or
browser-mass-engagement projects remain out of bounds for `@cloudless.gr`.

## Files

- `social-automation/backend/app/services/instagram_growth.py`
- `social-automation/backend/app/services/instagram_unified_login.py` — config_id/system-user auth helper
- `social-automation/backend/scripts/ig_growth_orchestrator.py`
- `social-automation/backend/scripts/instagram_tool.py hashtag-budget`
- `social-automation/backend/app/services/instagram_api.py` —
  `get_recently_searched_hashtags`
- `.cursor/skills/instagram-engagement/scripts/ig_business_growth_session.py`
- `.cursor/skills/instagram-engagement/scripts/ig_phone_adb_like.py` — pure-adb fallback when u2 wedges
- tests: `tests/unit/test_instagram_growth.py`, `test_instagram_api.py`

## Safe operating envelope

- Default dry-run first; inspect candidate relevance.
- Likes: tiny curated volume only, with relevance/audit metadata. The API
  existing is not permission to mass-like.
- Follows: ≤10/session, 15-35s apart; comments: ≥45-60s apart, genuine and
  content-referenced; both phone-only.
- Never use unofficial private-API clients or browser mass actions for the
  business account.
