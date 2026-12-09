---
name: facebook-engagement
description: >-
  Automate Facebook engagement the Graph API can't do: commenting on public posts and completing the personal profile's weekly professional-dashboard tasks. Use for dashboard challenges, comment loops, and follower growth.
---

# Facebook engagement ops

Comment on public posts + complete the personal profile's weekly
professional-dashboard tasks via automation, when the Graph API can't help.

Use when: the professional dashboard weekly challenge asks for comments/posts/
reels/stories on the personal profile, when the user asks to "comment on X
public posts", or when Page-level API paths can't reach profile-level tasks.

## What the Graph API can and cannot do

- `POST /{object-id}/comments` needs a **Page access token** +
  `pages_manage_engagement`; the comment author is **the Page**.
- User-token comment publishing was removed (v2.10, `#3 OAuthException`).
  **There is no API path to comment as the personal profile.**
- Comments by the Page do not tick the personal profile's weekly counter.

So profile-level engagement = browser automation only, via the Playwright MCP
browser (see `playwright-ops` skill) with a session transplanted from
the FB sidecar (see `session-ops`).

> **2026-11-29 update**: owner directive — Meta engagement uses mobile
> apps ONLY (FB/IG/Threads, all acts; never browsers/Graph/sidecars).
> All FB web tokens/sessions were invalidated by Meta's password change
> (OAuthException 190/460). The live lane is the Galaxy S22+ FB app
> driven over ADB/uiautomator2 — `scripts/fb_phone_engage.py` is the
> automated driver (feed scroll, organic-post detection, double-tap
> likes, comments). Works in personal-profile AND cloudless.gr Page
> context (switch via Menu → profile switcher). Mechanics in
> `engagement-ops` SKILL.md "Meta engagement = MOBILE APPS ONLY".

## Scripts

- `scripts/transplant_fb.py` — pulls `c_user`/`xs`/`datr`/`fr`/`sb`/`wd`/`dpr`/
  `presence` from the sidecar's `GET /debug/all-cookies`, injects them into the
  MCP profile via `document.cookie` (httpOnly writes work), verifies login.
  Run this first if the MCP profile lacks a facebook.com session
  (`profile/Default/Cookies` sqlite → no `.facebook.com` rows = transplant).
- `scripts/fb_comment.py --url <page-url> --text "comment" [--post-index N]`
  — navigates to a public Page, clicks the "Comment on X's post" button if the
  composer is lazy-rendered, types at human speed, submits with Enter, verifies
  the comment text appears in the DOM. Exit 0 on verified post.
- `scripts/fb_phone_engage.py [--serial 100.84.31.85:35129] [--max-seconds N]
  [--dry]` — **the current live engagement lane** (Meta mobile-apps-only
  rule): uiautomator2 driver for the Galaxy S22+ FB app — feed scroll,
  organic-post detection (skips ads), double-tap likes verified via
  "Reacted: Like", comments via `set_text`. Requires
  `pip install uiautomator2 apkutils` in `~/.venv-igreset` (or any venv
  with adbutils[apk]). Acts as whichever identity the app is in —
  personal profile or cloudless.gr Page (Menu → profile switcher).
  Self-heals the uiautomator2 agent on start (`preflight_u2_agent`):
  disables the Android package verifier
  (`verifier_verify_adb_installs`/`package_verifier_enable` = 0) and
  reinstalls `app-uiautomator.apk` if `com.github.uiautomator` went
  missing — uiautomator2's own reinstall path fails with
  INSTALL_FAILED_VERIFICATION_FAILURE and leaves the device agentless
  (hit 2026-11-29).

## Scheduled passes (2026-12-10)

`fb_engage_pass.sh` wraps `fb_phone_engage.py` for cron: flock,
serial auto-detect, likes-only scheduling, TG #ops alerts deduped 20h.
Comments stay disabled until they are generated per post and pass the
engagement grounding/voice gates. Runs through `~/scripts/engagement_daily_vary.py
fb-engage-pass` — 1 pass/day at a rotated hour inside 08:00–22:00
(same contract as the other engagement lanes; slots must stay in sync
with `engagement_report.py::CRON_LANES`). Log `~/logs/fb-engage.log`.

## Professional dashboard via the mobile app (2026-11-29)

The web `/professional_dashboard` path needs the sidecar (dead while
Meta tokens are invalidated). The phone app exposes the same surface:

- **Personal profile** (professional mode): Menu → **Creator Dashboard**
  → "Activity and status" page shows weekly goal rings —
  **Content** (posts/week, default 7) + **Stories** (default 14) +
  **Audience reception**, editable via "Set up your Activity" wizard
  (goals steppers → Save → weekly focus picker). "Community" tab →
  Comments → "Not responded" filter lists unanswered comments with
  "Reply to X's comment" — reply composer is an AutoCompleteTextView,
  `set_text` handles Greek/Unicode, Send button posts it.
- **Page (cloudless.gr)**: bottom-nav **Business Dashboard** tab →
  Analytics/Content/Community/Intelligence — no goal rings, just metrics
  + unanswered-comments queue.
- Profile switcher: Menu → "Open profile switcher" → tap the other
  identity (banner "Switched to X" + Undo appears).

## Page follower-growth strategy (2026-11-29, owner directive)

**Goal**: cloudless.gr Page followers → 500 (FB Stars threshold).
Baseline: Page = 4 followers, personal profile = 67 (professional
mode, weekly goals live: 7 posts / 14 stories / reach-more-people
focus). Pages cannot send friend requests — followers only — so the
personal profile is the audience asset and the Page is the funnel
target.

Ranked plays:

1. **Invite friends to like** (one-shot) — Page profile → Invite
   friends sends a like-invite notification to personal friends.
   Do once; never spam-repeat (invites are rate-limited and burn
   trust). Re-run only when the friend count has grown materially.
2. **Page-identity group engagement** (recurring, highest leverage) —
   `engagement_candidates` FB rows are group posts; every like/comment
   made AS the Page shows "cloudless.gr" + Follow affordance to group
   members. Drive via `fb_phone_engage.py` with the app in Page
   context (Menu → profile switcher). 3-5 acts/day.
3. **Reels cadence** — FB's biggest organic reach surface for Pages;
   1-2 verticals/week (reuse branded-video-pipeline renders).
4. **Personal→Page cross-promo** — personal posts/stories tagging
   cloudless.gr with a "Follow" CTA; reshare Page posts to the
   personal feed. Fits inside the existing 7-posts/14-stories weekly
   goals — 1-2 of them should funnel to the Page.
5. **Community replies** — answer every comment on both identities
   same-day (Creator Dashboard → Community → "Not responded"); replies
   resurface the post to more feeds.
6. **Measurement** — `follower_snapshots` already records both
   identities; check weekly via Page Business Dashboard.

Honest math: 4→500 is a months-long organic climb — the invite blast
+ group visibility + reels are the accelerators; there is no
API/browser shortcut while Meta tokens are invalidated, and there
never was for follower growth.

## Weekly professional-dashboard tasks

Read the task list live via the FB sidecar (port 9226):

```bash
curl -X POST localhost:9226/debug/navigate -d '{"url":"https://www.facebook.com/professional_dashboard/status/"}' -H 'Content-Type: application/json'
curl -X POST localhost:9226/debug/eval -d '{"script":"document.body.innerText"}' -H 'Content-Type: application/json'
```

Automation map per task type:

| Task | Path |
|---|---|
| public posts | `POST /api/v1/content/posts` → `target_account_ids=[facebook/user acct]` — publishes via `_publish_facebook_via_sidecar` |
| posts with photos | same + `media_ids` (image counts toward BOTH counters) |
| reels | same + vertical mp4 (ffmpeg Ken Burns, 1080x1920, ≤15s, h264) — posts via `/post/video`; FB usually counts short verticals as reels, verify counter |
| stories | sidecar/bridge story composer — usually already done |
| comment on public posts | `fb_comment.py` on relevant public Pages |
| new followers | NOT automatable — organic result of the above |

## Personal-profile publishing (sidecar)

`facebook/user` accounts publish **only** via the sidecar — Meta removed
profile posting from Graph, so `_publish_facebook` never falls through to
it (a Graph attempt can only produce the misleading "#200 group" error).
Posts default to **public** (Friends-only can't earn followers); override
per-post via `platform_specific.facebook_privacy`.

Sidecar publish internals worth knowing when debugging:

- Composer trigger mounts lazily — `waitForComposerTrigger()` waits up to
  15s; a bare `count()` after `settle()` races and 404s.
- `dismissOpenDialogs()` (Escape + corner click) runs before opening the
  composer — leftover notifications/composer panels intercept clicks.
- Multi-step composer: "Next" advances through review panes (the video
  flow adds a trim/review step) until the final "Post". `clickPost()`
  keeps clicking Next while it is offered — matched by exact innerText
  + on-screen rect (`x >= 0`), because Facebook renders off-canvas
  decoy buttons (negative x, empty text, aria-label only) that
  aria/has-text locators click instead. Disabled Next/Post are skipped
  so video-processing time gets waited out.
- Messages ending in `#tag` open an autocomplete listbox that covers the
  Post button — `clickPost()` dismisses it with a real Escape.
- `setPrivacy()` works inside the composer dialog: opens the audience
  chip, clicks the `<label>` wrapping the `[role=radio]` option
  ("Public"), then confirms the sheet's own Done/Save. On `/post/video`
  it runs AFTER the file upload — the video dialog mounts its own
  audience control and discards earlier choices.
- Success is verified, not assumed: `verifyPosted()` reloads
  `facebook.com/me`, requires the post to contain the message's first
  line AND carry a fresh timestamp (<15 min / "Just now"), and returns
  the real permalink. `posted:true` without `url`/`post_id` is a failure.
- The new profile feed has no article/FeedUnit markers and obfuscates
  timestamps (scrambled aria-hidden spans) — when the feed scan finds
  nothing, `verifyViaContentLibrary()` falls back to
  `professional_dashboard/content/content_library/` whose rows read
  "Published • Today at H:MM AM" and carry `content_id=<b64>` with the
  numeric post id inside. The row's publish time must be >= the click
  timestamp (same-day identical captions are rejected), then
  `/<slug>/posts/<id>` (or `story.php` for `profile.php` profiles)
  redirects to the canonical permalink (`/reel/<id>` for reels).
  `/post/video` allows 300s client-side for processing + verification.

## Profile analytics (pro-mode profiles)

The Graph API exposes no follower/insights edge for personal profiles
(`followers_count` and `/me/feed` fail). `FacebookSidecarClient.
get_profile_stats(expected_name=…)` scrapes the real numbers:
followers from `facebook.com/me`, and 28-day Views / Engagement /
Net follows from `professional_dashboard` (results cached 5 min; the
`expected_name` guard refuses to attribute stats when the shared sidecar
session is a different profile). `sync_facebook_account` writes a
`FollowerSnapshot` + `profile_dashboard` event per sync for
`account_type=user` accounts — they surface via `GET
/api/v1/analytics/accounts/{id}/insights`.

## Commenting rules

- **Genuine, per-post comments only** — read the post text first, reference its
  actual content. Generic "Great post!" is spam-flag bait.
- **Pace**: ≥45-60s between comments, max ~5/day on a personal profile.
- **Targets**: public Pages relevant to the account's sphere (for cloudless:
  Cloudflare, n8n, Raspberry Pi, GitHub, Home Assistant). Group posts and
  friends-only posts do not count as "public posts".
- The comment composer: `div[contenteditable][aria-label*="Comment as"]`; if
  absent, click `div[role="button"][aria-label*="Comment on"]` first (lazy render).
- Verify post-submit via `document.body.innerText.includes(snippet)` inside
  `page.evaluate` — `document` is NOT defined in `browser_run_code_unsafe`.

## Page growth surfaces (mobile app, verified 2026-11-29)

Path to the invite hub: Page profile → top-right `⋯` ("More profile
settings") → **Invite people to connect** → lands on Page → Community →
"Invite people" tab. Personal profile equivalent: Menu → Creator
Dashboard → Community → Invite people.

| Card | Status |
|---|---|
| See followers you can follow back | WORKS — opens follower list with `Follow back` buttons (Page followed back Themistoklis Baltzakis 2026-11-29) |
| Connect with people you may know → `Add friend` | WORKS (personal profile only) — real `Button` nodes, tap → becomes `Cancel` (request sent). Dedupe coordinates: each button exposes 2 nodes (wrapper+Button) ~1px apart; tap once per unique position |
| Invite friends to connect | **INERT** — `clickable="false"`, no clickable ancestor, taps ignored in BOTH Page and personal context. Dead surface; do not retry |
| Invite people who reacted | Opens but empty until posts get reactions ("No people to invite yet") |

Growth reality: Pages cannot send friend requests — follower growth =
follow-backs + friend requests (network) + reacted-people invites +
reels/cross-promo. Pace friend requests (~3/session observed safe);
FB spam-flags bursts.

u2 note: rapid sequential `u2.connect()` calls can crash the on-device
agent (`UiAutomationService already registered`) — `adb shell am
force-stop com.github.uiautomator` then reconnect recovers.
