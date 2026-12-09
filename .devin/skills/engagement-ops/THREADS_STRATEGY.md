# Threads engagement strategy — @cloudless.gr (2026-12-09)

> **Owner directive (2026-12-10) — lane priority: the Windows 11 PWA
> app is ALWAYS first in line for engagement acts; the Android phone app
> is the secondary/fallback lane.** The Threads PWA exposes the full page
> DOM to Windows UIA (verified 2026-12-09 — nav rail, composer, buttons
> all readable and clickable via `win_uia.py`), so likes/replies/follows
> run on the PC whenever it is up; phone-ADB only fills acts the PWA
> genuinely cannot perform. This inverts the earlier phone-first default.

The "who and why" layer for the Threads engagement lane, modeled on
`LINKEDIN_STRATEGY.md`. Machinery lives in `engagement-ops` (pipeline/gates),
`threads-engagement` (phone-ADB lane), `threads-ops` / `threads-content-ops`
(platform + content). This doc says what the machinery is *for*.

## Objective

Same funnel as every channel: Greek SMB decision-makers
**awareness → conversation → the free 30-min audit** (`cloudless.gr/contact`).
Threads plays a different role than LinkedIn though: it is the **fast-reach,
conversation-first** surface. The For You feed pushes newcomers regardless of
follower count, so a fresh business account gets real non-follower reach
within days — the cheapest top-of-funnel expander we operate. Replies are the
\#1 ranking signal: reply-first beats post-first.

## Account reality (2026-12-09)

- The business presence is **@cloudless.gr** — the only account this
  strategy applies to. The personal `t_baltzakis` Threads profile stays
  personal/private per owner directive; no business acts from it.
- **Connection state**: the `threads` row in `social_accounts` is currently
  the personal profile. The cloudless.gr connection is staged through the
  phone SSO bridge lane (instagram.com → threads.com OIDC on the Galaxy
  S22+, canonical per `phone-web-auth-ops`) — the desktop-browser OAuth
  chain (device-based OIDC) errors consistently and is a documented dead
  lane; do not hammer it.
- API capabilities once connected (`threads_basic` +
  `threads_content_publish` + `threads_manage_insights` +
  `threads_manage_replies`): publish posts, reply to threads, read insights.
  Feed reading is limited to **own threads only** — niche discovery and
  likes/follows are phone-ADB acts, never API.

## ICP

Same as LinkedIn: Greek SMB owner/founder/GM, 5–100 headcount, no in-house
dev team, hurting from IT sprawl / hosting costs / manual processes.
On Threads the ICP consumes content inside **conversations**, not brand
broadcasts — so the strategy is conversation-insertion, not posting volume.

## Targeting — three audiences

1. **Greek AI-for-business cluster** (verified live 2026-11-30):
   `myaisolutions.gr` (AI για Επιχειρήσεις), `iwant2help_training`
   (Zoho & AI για επιχειρήσεις), `vagelisbeskos` (video marketing for
   business), `epixirisis_com`, `oik_epixeiriseis.vasilis.nasto`,
   `kolonakiakinhta_ae`. Thin but real niche density — engage inside
   their threads with substantive replies.
2. **Big-tech active conversations** — claudeai, github, forbes and
   similar high-traffic threads: the cloud/devops buyer-adjacent audience
   reads there. Reply where we have genuine engineering substance to add;
   never generic praise.
3. **Repliers on our own threads** — anyone who replies to a cloudless.gr
   post is the hottest signal: reply back within hours, every time. The
   `threads_manage_replies` scope exists for exactly this loop.

Cloud/devops account-search returns mostly inactive accounts — deprioritize
cold follows there; search on mobile returns accounts only, so niche
targeting = search → profile → follow → engage inside their posts.

## Cadence and act mix

| Act | Cadence | Lane | Notes |
|---|---|---|---|
| Replies inside niche conversations | ~10/day, paced ≥30s apart | **PWA first** (`win_uia.py` on the Threads Win11 app), phone-ADB fallback (`threads_phone_engage.py`) + API reply loop on own threads | \#1 ranking signal; genuine per-post text only — generic praise is spam-flag bait |
| Own posts | 3–5/day, text-first | SocialAuto pipeline (`threads-content-ops` two-step container API) | one topic tag per post (`cloud computing`, `AI automation`, `small business`); never hashtag-stack |
| Follows (niche accounts) | 5–10/day, 15–35s apart | PWA first, phone-ADB fallback | re-dump before tapping — follow-button bounds shift after scroll |
| Likes | opportunistic, low-value | PWA first, phone-ADB fallback | filler act, never the strategy |
| Reposts | rare, high-selectivity | PWA first, phone-ADB fallback | only content our ICP genuinely benefits from |

## Voice

Practitioner voice drives reach; the brand account replies, reposts,
converts. @cloudless.gr speaks as the engineering team: real numbers,
real failure stories, practical advice — never pitch-first. The 30-min
audit CTA appears in roughly 1 of 5 posts, and only when the post itself
delivers standalone value. Replies never carry CTAs — they carry
substance; the profile bio does the converting.

## Platform-reality guardrails

- **Meta mobile-apps-only HARD RULE**: all non-API engagement acts (likes,
  follows, feed replies) run through the Galaxy S22+ Threads app over ADB —
  never browsers, never Graph mutations outside the official scopes.
- Phone contention: check `dumpsys window | grep mCurrentFocus` before
  driving; back out immediately if the owner is using the phone. Night
  windows are the canonical drive time.
- Ads carry the same action rail in feed — skip rows containing `Ad`.
- Measure **replies/post + profile visits + DMs**, not followers.
- Posting rule stands: every post goes through the SocialAuto pipeline
  (posts/publish_queue rows, quality gate, media library). Phone-ADB is
  for engagement acts only, never for publishing content.

## Funnel wiring

Threads bio carries the cloudless.gr link surface (with the Nextcloud Talk
public-room link per the propagation directive). Replies and posts do not
hard-sell; the conversion path is profile visit → bio link → audit page.
UTM-tag any cloudless.gr URL posted in own threads content with the
campaign slug per the cross-channel integration rule.

## Measurement loop

- `threads_manage_insights` feeds the devapps-sync → datalake →
  central-brain loop once the business account is connected.
- Weekly review: replies/post ratio, profile visits, reply-back rate on
  our threads, follows→follow-backs. Adjust niche list and cadence from
  data, not heuristics — same data-driven mandate as every channel.
