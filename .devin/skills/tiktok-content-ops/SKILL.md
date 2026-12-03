---
name: tiktok-content-ops
description: >-
  What to publish on Cloudless TikTok (@cloudless.gr) — video-first DIRECT_POST
  content. Media creation is company-anchored: the branded narrated-slideshow
  pipeline (PIL + Kokoro TTS + ffmpeg, zero GPU) is the primary video path,
  derived from the LinkedIn Company Page media strategy. Covers media-required
  rules, the DIRECT_POST toggles, url_ownership_unverified, and PULL_FROM_URL
  domain verification. Use for any TikTok post or publish error.
allowed-tools:
  - read
  - exec
  - grep
  - glob
triggers:
  - user
  - model
---

# TikTok Content Ops

Read `social-content-core` first. Console/app ops → `tiktok-console-ops` skill.

## Surface

- Account `ab439e1e-549f-4a8b-901a-2f7eeb8a1c88` · profile `@cloudless.gr`
  (display: "Cloudless | Managed Cloud"). `dcda73fb-…` is the same
  profile but its token is EXPIRED (401) — never target it; `7c33ed15-…`
  shares ab439e1e's open_id (duplicate row). Verify live with
  `tiktok_tool.py accounts` before publishing.

## Media creation strategy — company-anchored (2026-12-03)

Derived from the LinkedIn Company Page strategy (the user directive: "choose
the optimal based on my LinkedIn strategy/infra") plus 2026 B2B-TikTok research
(Hootsuite/Sprout/Increditors playbooks, GitHub narration-pipeline patterns):

### Content angles — same corporate-value set as the LinkedIn Company Page

- Cost savings, reliability wins, self-hosted vs SaaS comparisons, real
  engineering outcomes — **real numbers from this stack only**.
- **Sell the problem, not the product** (the B2B TikTok rule): ~90% of videos
  teach/name the pain (idle servers, per-seat SaaS bleed, fragile automation),
  ~10% pitch. The product shot never opens a video.
- Best-performing formats for our niche: "How we did this" outcome clips
  (hook names the result in the first 2 seconds), rapid-fire educational
  ("three things your infra team gets wrong"), behind-the-scenes of the
  automation stack.
- Funnel: product-funnel CTA only (below monetization thresholds) →
  UTM-tagged audit/pricing per `social-content-core`.

### Media infra — the branded narrated-slideshow pipeline is PRIMARY

`app/services/branded_video.py` + `generate_branded_video_asset_task`
(media queue, 600s soft limit — it is seconds-to-minutes, not a Wan2.2-class
render). The executors dispatch it automatically for TikTok video actions
(`meta_data.video_pipeline = "branded-slideshow"`; report_videos redispatch
and publish_resurrect respect the same pipeline).

1. LLM (DMR→CF chain) turns the post copy into a storyboard — hook slide ≤8
   words, one idea per slide, narration line per slide, real-numbers-only
   guard, CTA slide last. Retries once at 8 slides on truncated-JSON failure.
2. `compose_branded_slide` renders every frame — cloudless.gr branding baked
   in, correct spelling guaranteed, zero AI glyphs.
3. **Kokoro-82M TTS narration** (`app/services/tts.py`, Apache-2.0, CPU-only —
   chosen over Cloudflare Aura-1 which is paid per-char and eats the shared
   free-neuron pool). TikTok is sound-ON: the voiceover carries the story.
   Audio-driven timing: each slide displays for its narration length + tail.
4. ffmpeg zoompan+xfade assembly, vertical 9:16 (1080x1920 pad), silent-AAC
   replaced by the narration track; the publish path ducks the music bed
   under the voiceover (`_apply_music_bed` handles has_audio natively).
5. ≥60s owner floor is ALWAYS met — adaptive per-slide pace (never filler
   slides; duplication is forbidden).
6. Degradation path: TTS unavailable → silent slideshow (still branded, still
   ≥60s); LLM spec unusable → task fails and report_videos redispatches.

**ComfyUI Wan2.2 AI video is no longer the TikTok default** — it remains the
pipeline for non-TikTok video platforms and for visual-accent content where a
photoreal clip is the point. Corporate-voice video never waits on a 35-min
GPU render again.

Manual/ad-hoc renders: the `branded-video-pipeline` skill script still works
(`--pad 1080:1920:0:420:color=0x0f0f17` for vertical), but automated posting
goes through the backend path above.

## Content rules

<!-- PLATFORM-FIT:BEGIN tiktok -->
### What the TikTok audience/algorithm (FYP) favors
- Watch-time + engagement over production quality: raw, authentic, or humorous vertical video beats slick ads; trending audio/challenges and educational micro-content (life hacks, niche explainers like #TechTok) all travel. Hook in the first second — the caption supports the video.
- 2026 signals: the FYP is interest-graph driven — follower count is not a direct ranking factor, so a small account's great post can out-reach a big account's weak one.
- Cadence (Buffer 2026): 2–5 videos/week — the biggest view lift comes from going 1 → 2–5/wk; keyword in caption + on-screen text + spoken in the first seconds covers FYP and TikTok Search.

<!-- PLATFORM-FIT:END -->

- **Media required** — video or photo posts; no text-only.
- **≥60s minimum for video** — hard owner rule (2026-11-15):
  TikTok videos must be at least 60 seconds; shorter clips are ineligible.
  The branded pipeline enforces this in render (adaptive pace) — a video that
  probes under 60s never becomes an asset.
- Best content: narrated branded slideshows (primary), infra timelapses,
  automation runs, screen-capture walkthroughs.
- Product-funnel CTA only (below monetization thresholds) → pricing/audit.
- Set `is_aigc: true` in `platform_specific.tiktok` when the clip is
  AI-generated — TikTok requires the disclosure flag. Branded slideshow
  videos are PIL-composed (not AI-generated imagery); narration is synthetic
  voice — when in doubt, disclose.

## Publishing path (`_publish_tiktok`)

- Official **Content Posting API — DIRECT_POST** (in-feed publish, not the
  upload-only `MEDIA_UPLOAD` mode — check the console config drift via
  `tiktok-console-ops`).
- **DIRECT_POST can be gated at publish time** — TikTok answers
  `unaudited_client_can_only_post_to_private_accounts` despite the approved
  app (audit lag); `_publish_tiktok` then falls back to `MEDIA_UPLOAD`
  → `SEND_TO_USER_INBOX` + `v_inbox_file~` publish_id = draft in the
  creator's app inbox needing a manual finish, NOT a live post.
  Full publish runbook: `tiktok-video-publish-ops`.
- `platform_specific.tiktok` options map to Direct Post fields:
  `brand_content_toggle`, `brand_organic_toggle`, `disable_duet`,
  `disable_stitch`, `disable_comment`, `video_cover_timestamp_ms`, `is_aigc`.
- Chunked video upload via `_video_chunk_plan` for large files.

## Media rules

- jpg/jpeg/png/webp + video; 360–4096px per side; ≤1GB image, ≤4GB video;
  ≤35 items (photo carousels).

## Gotchas

- `url_ownership_unverified` → the PULL_FROM_URL domain verify hasn't landed;
  fix via `tiktok-console-ops` (DNS TXT through Cloudflare).
- Session/token issues → TikTok browser sidecar (`tiktok-console-ops`,
  `session-ops`).
- App is in audit — DIRECT_POST scopes must match the console config or
  posts fail with scope errors.
- TTS first-run downloads ~340MB of Kokoro model files into
  `/app/pipeline-assets/tts/` — one time per host, reused after.

## Media capabilities

Video-first channel — media REQUIRED. Full index: `media-pipelines`.

| Type | Constraint | Pipeline |
|---|---|---|
| Video (PRIMARY) | 9:16 vertical 1080x1920, ≥60s, narrated | **branded narrated slideshow** (`generate_branded_video_asset_task`) |
| Video (accent) | photoreal AI clip | ComfyUI Wan2.2 via `generate_video_asset_task` |
| Photo slideshow | Photo-mode post | Brand slides |
| `is_aigc` flag | Required for AI-generated video | — |
