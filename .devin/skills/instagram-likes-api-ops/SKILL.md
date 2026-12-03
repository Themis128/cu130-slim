# instagram-likes-api-ops — the official Meta engagement lane

Meta shipped the **Like Media and Comments API** on 2026-04-22 — the first
official, policy-sanctioned way to like Instagram content programmatically.
This skill is the canonical reference for that lane and for what remains
impossible through official APIs.

Source: https://developers.facebook.com/documentation/instagram-platform/changelog

## API surface

```
POST   /<IG_USER_ID>/likes    body: media_id=<id>  XOR  comment_id=<id>
DELETE /<IG_USER_ID>/likes    body: media_id=<id>  XOR  comment_id=<id>
```

- Exactly ONE of `media_id` / `comment_id` per call — both or neither is a
  client-side validation error (enforced in `_like_payload`).
- Requires permission **`instagram_manage_engagement`**.
- ONLY available through **Instagram API with Facebook Login** on
  `graph.facebook.com` — the Instagram Login lane (`graph.instagram.com`,
  our business_login rows) has NO likes endpoint. This is the decisive
  reason @cloudless.gr must be reconnected through a graph.facebook.com
  lane. Unified Login is implemented as the strategic lane, but Meta's
  likes reference still names Facebook Login explicitly — live-verify one
  like after the first Unified Login consent before depending on it.
- Covers feed posts, Reels, comments, and replies.
- Does NOT cover Stories or private-account media.
- Burst limit ~50 calls/5s; exceeding it triggers a 1h lockout.
  SocialAuto's conservative caps are far below this on purpose.

## What has NO official API (still, as of 2026-12)

- follows / unfollows
- commenting on arbitrary public posts (Comments API = own posts, replies
  on own media, and @mention replies via `POST /<ig-user-id>/mentions`)
- cold DMs (messaging windows only: private replies to comments within 7
  days, 24h window after a user replies)
- Story interactions

Those stay in the browser/phone human-act lane — see
`ig-account-switch-ops` (web driver `ig_web_engage.py`) and
`instagram-engagement`.

## Implementation (this repo)

- `backend/app/services/instagram_api.py` — `InstagramAPI.like()`,
  `.unlike()`, `_like_payload()` validation.
- `backend/app/api/auth.py` — `instagram_manage_engagement` added to the
  instagram + instagram-onboarding OAuth scopes
  (`instagram_manage_comments` in onboarding too).
- `backend/app/services/engagement_actors/ig_actor.py` — `act()` tries the
  official API lane FIRST when the account row is a facebook-login lane
  with a token, falls back to the browser bridge otherwise.
- Tests: `tests/unit/test_instagram_api.py`,
  `tests/unit/test_engagement_actors.py`.

## Reconnect requirement

The business_login row for @cloudless.gr (38ddbd44…) was REVOKED by the
2026-11-30 Meta password change, and even a healthy business_login token
cannot like (wrong lane). The account must be re-consented through either
`instagram-unified` (when `INSTAGRAM_CONFIG_ID` is configured) or the
legacy facebook/instagram-onboarding OAuth URL after deploy — mint it per
`meta-oauth-ops`, hand to the user for approval, then live-verify one like.

## Compliance posture

- The API existing does NOT license mass-liking: Meta's spam policy bans
  high-frequency/inauthentic engagement manually or automatically
  (https://transparency.meta.com/en-us/policies/community-standards/spam/).
- Default conservative use: like comments/replies on OUR posts, accepted
  collaborative media, and a tiny number of curated niche posts
  (3-5/day max, each with a logged relevance reason).
- Every like must land in the audit log with target id + reason.
