---
name: instagram-engagement
description: >-
  Automate Instagram engagement the Graph API can't do: feed
  likes/comments, follow/follow-back growth acts, and niche discovery as
  @cloudless.gr — all through the phone app per the Meta mobile-apps-only
  rule. Use for IG follower growth, engagement loops, and any Meta act
  the API can't reach.
---

# Instagram engagement ops

Feed likes/comments + follow/follow-back growth acts on the Galaxy S22+
IG app over ADB/uiautomator2 — the only permitted lane for IG engagement.

Use when: growing the @cloudless.gr business account, liking/commenting
as either IG identity, or following/unfollowing accounts. Content rules
(what to publish) live in `instagram-content-ops`; account switching +
professional conversion in `ig-account-switch-ops`; app settings in
`ig-phone-config`.

> **Owner directive (2026-11-29)**: Meta engagement uses **mobile apps
> ONLY** — FB/IG/Threads, all acts; never browsers/Graph/sidecars.
> Mechanics in `engagement-ops` SKILL.md "Meta engagement = MOBILE APPS
> ONLY". All Meta web tokens were invalidated by the 2026-11-29 password
> change (OAuthException 190/460).

## What the Graph API can and cannot do

- Business-login Graph: read insights, publish media, hashtag search —
  but **no follows**, no likes-as-the-account on arbitrary posts, no
  feed-scoped acts. Consumer accounts get `(#10)` on everything.
- Likes/comments API surface is Page/IG-business-scoped and cannot act
  as a personal profile; group/discovery surfaces aren't addressable.
- Net: every organic-growth act (follow, like, comment, follow-back)
  is **mobile-app only**.

## Scripts

- `scripts/ig_business_growth_session.py [--execute] [--hashtags …]
  [--accounts …] [--follow-backs N] [--follows N]` — thin growth-session
  orchestrator. Backend half seeds niche candidates through the official
  Graph read surfaces into `engagement_candidates` (the existing pipeline
  scores, caps, drafts, human-gates, API-likes, and audits them). Phone half
  is opt-in only, verifies the active identity as `cloudless.gr`, then calls
  `ig_phone_engage.py` for bounded follows/follow-backs/likes/comments.
  Dry-run is the default; never use it for direct posting.
- `scripts/ig_phone_engage.py [--serial 100.84.31.85:35129]
  [--likes N] [--comments N] [--follows N] [--follow-backs N]
  [--dry] [--max-seconds 600]` — uiautomator2 driver, mirror of
  `fb_phone_engage.py`:
  - feed scroll → organic-post detection (skips Sponsored/Suggested
    rows for like/comment acts) → Like action node (fallback double-tap
    on media, which DOES like on IG) → verify via `Unlike`/`Liked` desc
  - comment → comment sheet EditText → `Post` text button (polls — it
    renders only once the field holds text) → verify
  - `--follows N` → taps `Follow`/`Follow Back` buttons on the current
    surface (feed suggested rows, Discover People, open lists),
    deduped by position, verified by Following/Requested flip
  - `--follow-backs N` → profile tab → followers list → `Follow back`
  - same `preflight_u2_agent` self-heal as the FB script (verifier
    disable + bundled-APK reinstall + force-stop stale agents)
  - acts as whichever account is ACTIVE — switch to cloudless.gr first:
    profile tab → tap username header → switcher sheet → row, or
    `ig_acct_drive.py switch cloudless.gr` (SESSION_DEAD = saved
    session invalidated → human re-login)

> **Verification note (2026-11-29/30)**: written against known
> `com.instagram.android` descs; **live-verify descs on the first run**
> (ADB was down at authoring). If `Like`/`Post`/`Follow` matchers miss,
> dump hierarchy and adjust — IG rebuilds layouts per build.

## @cloudless.gr follower-growth strategy (2026-11-30, owner directive "same as FB")

**Goal**: @cloudless.gr followers → 500 → 10k (IG Subscriptions invite
band). Baseline: ~10 followers; personal `t_baltzakis` is the audience
asset (mirrors FB: personal profile feeds the brand account).

**Key asymmetry vs FB**: IG business accounts CAN follow other accounts —
follows are the primary growth lever where FB used the invite card.
Every follow puts @cloudless.gr in someone's notifications; ~20-40%
follow back on-topic niches.

Ranked plays:

1. **Follow-backs on new followers** (recurring) — followers list →
   `Follow back`. Banked habit from FB; same-day courtesy that retains
   and signals activity.
2. **Niche follows** (primary lever, recurring) — follow accounts in
   the target niche: managed-IT buyers, cloud/devops, Greek SMB, Pi/
   homelab. Best sources: followers+likers of adjacent accounts (see
   surfaces), Discover People, suggested rows. Pace **≤10/session,
   15-35s+ apart** — IG follow limits are the tightest of any act
   (~150-200/day hard cap, soft-blocks far earlier).
3. **Hashtag/niche engagement as @cloudless.gr** (recurring) — engage
   on posts under #managedIT #cloudcomputing #selfhosted #homelab
   #smallbusiness #επιχειρήσεις: like + real comment + occasional
   author follow. Every act surfaces the brand handle.
4. **Personal→business cross-promo** — t_baltzakis stories/posts
   tagging @cloudless.gr; **IG Collab posts** are the strongest
   multiplier (one post, both grids, both audiences).
5. **Reels cadence** — IG's biggest organic reach surface; 1-2/week,
   hook <1s, trending audio, repurpose branded-video-pipeline renders.
6. **Stories daily** — keeps @cloudless.gr pinned in followers' top
   rail; polls/questions are cheap engagement signals.
7. **Community replies** — answer every comment on business posts
   same-day (professional dashboard → activity → comments).
8. **Measurement** — `follower_snapshots` already records the account;
   IG professional dashboard for reach/follower trend.

Honest math: ~10→500 is weeks-to-months of paced follows + niche
engagement + reels; there is no API shortcut and the mobile-only rule
removes even the browser lanes.

## IG growth surfaces (mobile app)

| Surface | Path | Notes |
|---|---|---|
| Followers → Follow back | profile → `N followers` | `Follow back` button nodes; retain + signal |
| Suggested for you rows | feed, mid-scroll | `Follow` buttons; ALSO the skip-marker row for like/comment acts — follow mode treats them as target |
| Discover People | profile → ☰ / +menu, or suggested row → See all | dense `Follow` button list; pace hard |
| Likers list (niche attack) | adjacent account post → `N likes` | proven-engaged niche users → Follow; highest-converting surface |
| Followers of adjacent accounts | competitor/adjacent profile → followers | same logic; watch Follow saturation |
| Hashtag posts | search → hashtag → Recent | like + comment + author follow as @cloudless.gr |
| Follow and invite friends | profile → ☰ → Follow and invite friends | contacts sync + personal-invite surface |
| Collab invite | post composer → Tag → Invite collaborator | co-authored post on both grids |

Not present on IG (FB-only mechanics): friend requests (Follow is
unilateral — no approval on public accounts), invite-to-like cards.

## Commenting rules

- Genuine, per-post comments only — reference the post's actual
  content; generic praise is spam-flag bait.
- Pace: ≥45-60s between comments; follows 15-35s+; likes 8-18s
  (script defaults). Daily caps: ~5 comments, ≤20-30 follows total.
- Targets: niche-hashtag recent posts, adjacent-account posts,
  suggested rows — never random Explore content.

## Pure-adb like fallback

`scripts/ig_phone_adb_like.py` is the u2-independent controlled-like lane:
raw `uiautomator dump` parses exact `row_feed_button_like` nodes, skips
unidentifiable/ad surfaces, taps through `adb shell input tap`, and verifies
`Like` → `Liked`. The growth wrapper uses this lane automatically for
like-only phone sessions because the u2 agent can wedge before connect.

## u2 notes

- Rapid sequential `u2.connect()` crashes the on-device agent
  (`UiAutomationService already registered`) → `adb shell am
  force-stop com.github.uiautomator` + reconnect (preflight does this).
- Flip-cover closed (`CoverHomeActivity`) kills all UI control —
  physical unfold required.
- `input text` eats spaces/Unicode — the script uses `set_input_ime` +
  `set_text`; word-by-word + KEYCODE_SPACE is the fallback.

## Verified 2026-12-02 — pure-adb input lane (u2-independent)

The uiautomator2 agent crashes intermittently (`UiAutomation not connected`) even after
venv reinstall. The durable lane is raw adb — no agent dependency:

- Tap: `adb shell input tap X Y` (device px — screenshots are 1080x2340; scale any
  coordinates eyeballed on a downscaled image by 1080/display_w).
- Screenshot: `adb exec-out screencap -p` (fast, binary-safe).
- Text: `adb shell input text` — spaces MUST be `%s`-encoded. `\s` passes a literal
  backslash-s. Non-ASCII/emoji unreliable — write comments in plain ASCII.
- Hyphens get eaten in some keyboard states — write comments without dashes.

## Post action-bar layout (verified, 1080x2340)

Like heart ~ (110, 1180 region varies by post type) — verify via `uiautomator dump`
descs ("Like"/"Liked") rather than blind coordinates. The comment bubble, repost,
and share icons sit on the same row to the right; a mistap on Repost pops a sheet —
cancel/undo immediately before proceeding. After posting a comment, the comment
sheet shows the new comment topmost with timestamp "1s" — that IS the verification.

## First enforced session (2026-12-02, all confirmed)

1. Joined manosdaskalakis_al live broadcast (organic visibility).
2. Liked sofiakakkavacoach post (verified "Liked").
3. Liked rvlawboutique.22 ep-1 reel + full watch (5→6 likes).
4. First genuine comment on rvlawboutique.22 post — content-referenced, posted.

Cadence note: the full session ran ~20 min for 4 acts — this is the correct pace.
## Verified 2026-12-03 — growth-session proof

- Active IG identity verified on the Galaxy S22+ as `cloudless.gr`: 123 posts,
  16 followers, 229 following. Followers list inspection showed the visible
  followers already `Following`, so no follow-back act was needed.
- One controlled phone-app like completed as `cloudless.gr` on an
  `antagonistikotita` Greek business-program post; UI verification flipped
  `Like` → `Liked` and count 2 → 3. Audit row inserted in
  `engagement_actions` (`phone-app-adb`, surrogate `phone-ui:*` target id
  because the phone UI exposes no Graph media id).
- Live UI fix: the profile tab can be labelled `Profile, updates`, not just
  `Profile`; `ig_phone_engage.py` now accepts the suffix. Dry-run follow
  counting was also corrected to respect the requested target.

## Scheduled passes (added 2026-12-10)

`scripts/ig_engage_pass.sh` wraps `ig_phone_engage.py` for cron:
flock `/tmp/ig-engage-pass.lock`, serial auto-detect, TG #ops alert
deduped 20h. Host crontab 1×/day. Meta engagement stays phone-ADB —
the Windows Meta PWAs expose only browser chrome to UIA (no page
DOM), verified 2026-12-10; see tiktok-pwa-engage SKILL.md gotchas.
Env knobs: `IG_SERIAL`, `IG_ENGAGE_LIKES/_FOLLOW_BACKS/_DRY`,
`IG_ENGAGE_MAX_SECONDS`.
