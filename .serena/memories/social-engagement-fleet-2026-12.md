# Social engagement fleet — canonical state (2026-12-10)

## Owner directives
- **PWA = main** for TikTok (Windows MS Store app via UIA). Phone-ADB is backup 1×/day. Meta PWAs expose no DOM to UIA — phone-ADB is the only Meta engagement surface.
- **Facebook scheduled engagement: DO NOT re-add** — owner reverted it (PR #3347 closed unmerged). FB stays manual-only (`fb_phone_engage.py`, `fb_comment.py`).
- **X free tier only** — free tier is WRITE-ONLY (~500 posts/mo, no read access to others' content). Engagement impossible even free; `engagement_ingest_x_feed` stays disabled; no `like.write` re-auth. X posting via API still works.

## Rotating-hours dispatcher (the contract)
- All engagement crons fire HOURLY at each lane's minute; `~/home-ops/scripts/engagement_daily_vary.py` (hardlinked into repo scripts/) runs the lane only on today's md5-seeded rotated slot hours, window 08:00–22:00 local.
- Slot math must stay in sync with `engagement_report.py::CRON_LANES` (note: that file lives on an unmerged branch — verify before assuming it's on master).
- Ops watcher: `cron-engagement-daily-vary-py`.

## Lanes
| Lane | Runs/day | Surface | Notes |
|---|---|---|---|
| tiktok-pwa-engage | 3 | Windows TikTok PWA | main; `tiktok_pwa_engage_pass.sh`, UIA+clipboard-paste for Greek |
| tiktok-engage-pass | 1 | phone-ADB | backup; duplicate `tt-engage-daily.sh` cron was paused |
| ig-engage-pass | 1 | phone-ADB | `ig_phone_engage.py` |
| threads-engage-pass | 1 | threads PWA-first, phone fallback | `threads_pwa_engage_pass.sh` |
| engagement-ingest-bsky-feed | hourly :10 (celery) | Bluesky API | PIPELINE lane — candidates → score/gate → capped acts. Direct-act script retired. |
| LinkedIn | celery engine | API/sidecar | ingest → score → 3C-comment dispatch |

## Bluesky specifics
- Canonical path is the celery ingest→candidate→actor pipeline, NOT direct scripts. `bluesky_engage.py` + `bluesky_engage_pass.sh` are retired artifacts — do not re-add cron for them.
- `BlueskyClient.xrpc()` exists in `app/services/bluesky_api.py`; session/JWT persisted in `social_accounts.meta_data["bsky_session"]`; `bsky_backoff_until` 429 gate (120 min).
- `social-api`/`social-worker` `/app` is image-only (no bind mounts) — ad-hoc scripts need `docker cp` until next image rebuild.
- Bluesky DMs (`chat.bsky.*`) unbuilt — needs scope setup.

## Battle-test status
- TikTok PWA + phone: real passes verified (likes/comments/follows rc=0).
- IG + Threads: dry-run verified rc=0 (01:51–02:00); first real scheduled passes pending.
- Bluesky pipeline: ingest task registered on workers; populates candidates once beat healthy (see celery-beat incident memory).

## Gotchas
- Shared checkout HEAD gets switched by other agents — run `git branch --show-current` before EVERY commit.
- Phone-ADB lanes contend with minute-level phone crons (fb approve, x bridge, ig 2fa watch) → intermittent rc=4; wrappers retry once after 90s, alert TG #ops deduped 20h.
- `/mnt/c` drvfs flakes (EIO) kill all Windows interop — self-recovers; `deploy.sh` in tiktok-pwa-engage documents the check.
- uiautomator2 agent wedges occasionally — `preflight_u2_agent` self-heals.
