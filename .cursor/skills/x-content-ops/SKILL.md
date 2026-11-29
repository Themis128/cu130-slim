---
name: x-content-ops
description: >-
  What to publish on X/Twitter (@TBaltzakis) — developer-voice personal
  content with real engineering numbers, the 280-weighted-char limit (URLs
  count 23 via t.co), the API → browser fallback publish chain, and the Polar
  pricing funnel CTA. Use for any tweet, thread, or X publish failure
  (quota, browser fallback selectors).
allowed-tools:
  - read
  - exec
  - grep
  - glob
triggers:
  - user
  - model
---

# X (Twitter) Content Ops

Read `social-content-core` first.

## Surface

- Account `a89d6852-eff8-479a-835f-50d806cf59dd` · `@TBaltzakis` — personal dev voice.

## Content rules

<!-- PLATFORM-FIT:BEGIN twitter -->
### What the X audience/algorithm favors
- Real-time conversational feed: serialized text threads for complex topics, live commentary on breaking news/industry events, and sharp shareable takes/memes. Immediacy and wit beat polish.
- 2026: X open-sourced its Grok-based ranking model (Aug 2026) — it weighs time-spent, read-through, replies and quotes heavily; posts that hold attention past the fold travel further than like-bait.
- Cadence (Buffer 2026): 3–4 posts/day — the timeline moves fast and more volume compounds reach when quality holds.

<!-- PLATFORM-FIT:END -->

- **Developer value angle**: raw code improvements, p95 latencies,
  implementation wins — real numbers only, never invented metrics.
- Personal account → personal funnel: can soft-point to
  `facebook.com/themis.baltzakis` when the build-log angle fits (≤1 in 3),
  otherwise product CTA.
- **Product CTA → `https://social.cloudless.gr/pricing`** (Polar). The
  profile website link already routes there via t.co.
- Threads/tweetstorms: hook → numbered build steps → result + CTA last tweet.
- Plain-English NLP check still applies — dev voice ≠ jargon soup.

## Limits

- **280 weighted chars** — `_fit_x_limit` trims; URLs count as 23 via t.co
  regardless of length.
- ≤4 media items; jpg/png/webp/gif + video; 200–8192px; ≤5MB image,
  ≤8GB video.
- Hashtags: 1–3 max — X punishes hashtag-stuffed posts.

## Publishing paths (`_publish_twitter` → `_publish_twitter_fallbacks`)

1. **Official API** (OAuth) — primary.
2. **Browser fallback** (`_publish_twitter_via_browser`) — when the API
   quota is exhausted or the token is revoked; uses the browser-bridge
   session (`browser-ops` skill for selectors).

## Gotchas

- Quota/rate-limit errors → the browser fallback usually picks them up; if
  it also fails check `publish-ops` for the X selector drift table.
- API quota is the free tier — don't schedule high-frequency posting;
  batch into threads instead.
- **Weighted count ≠ raw length** (root-caused 2026-11-29): `_split_thread`
  caps chunks at 275 *weighted* via `_x_weighted_len` (twitter-text v2
  config — URLs=23, everything outside the four weight-1 ranges =2, so
  `→`/`⏳`/`…`/emoji all cost 2). Pre-#2833 the splitter used raw `len()`
  and 275-char chunks with heavy chars landed >280 → X [186]/403
  "Tweet needs to be a bit shorter" → `terminal`. If that error resurfaces
  on current code, the sent chunk really is over — check for a new
  heavy-char class, not the splitter.
- X API also returns **403** (not just 400/186) with "This account cannot
  create Posts longer than 280 characters" for the same class — treat it
  as a length rejection, not an auth failure.

## Media capabilities

Full pipeline index: `media-pipelines` skill.

| Type | Constraint | Pipeline |
|---|---|---|
| Image | ≤4 per tweet | Brand-composed / FLUX |
| Video | ≤2:20 MP4 | `branded-video-pipeline` |
| GIF | Supported | `emoji-generator` assets |
