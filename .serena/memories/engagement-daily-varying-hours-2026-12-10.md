# Engagement strategies — rotating daily hours + daily summary (2026-12-10)

Owner directive: every engagement strategy runs at DIFFERENT hours each day (fixed-hour automation is a bot signature), plus a daily summary email of the strategies via the cloudless.gr email pipeline.

## Implementation (cu130-slim PR #3348, branch feat/engagement-rotating-hours)

- `social-automation/backend/app/worker/schedules.py` — `RotatingPhaseSchedule(period_hours, minute, salt, window_start, window_end, nowfun, app)`: deterministic per-day phase via md5(salt:ISO-date); same day = same slots (auditable), hours rotate daily. KEY DETAIL: `remaining_estimate(last_run_at)` measures against first slot AFTER last_run_at (celery is_due fires only when <=0) — do not "fix" it to use now().
- `celery_app.py` converted lanes: engagement-scout-li-prospects (6h lattice :50), engagement-warm-li-prospects (4h :55), engagement-tiers (24h :30, window 8-22), linkedin-community-moderation (2h :07), send-linkedin-invites (24h :30, 8-22), send-linkedin-profile-invites (24h :15, 8-22). New beat `daily-engagement-summary` crontab 23:50 Athens.
- `app/worker/tasks/engagement_report.py` — builds summary from live DB (engagement_actions, engagement_candidates, ops_watchers) + slots_for() math; sends via `send_email(category="digest")` with `claim_report_send(redis, "engagement_daily", "owner")` dedupe. Uses `run_async`/`task_session` from `app.worker._async` (persistent-loop async DB — never SessionLocal directly).
- Host-cron lanes: `~/scripts/engagement_daily_vary.py` (home-ops bd980db) — crontab fires HOURLY at each lane's minute; dispatcher runs the pass only on today's rotated hours. LANES: ig-engage-pass(1x,:23), threads-engage-pass(1x,:47), tiktok-engage-pass(1x,:07), tiktok-pwa-engage(3x,:41), bluesky-engage-pass(2x,:17). Selection MUST mirror `engagement_report._today_slots_cron` (md5 "cron:<lane>:<date>" → random.Random shuffle → first N hours sorted) — drift shows as wrong report.
- ~~fb-engage-pass~~ REMOVED 2026-12-10 ~23:47Z: owner CLOSED PR #3347 unmerged and reverted the FB scheduled engagement lane entirely (deleted fb_engage_pass.sh + SKILL.md section; canned-comment pool was an engagement-quality violation). Cron line, dispatcher LANES entry, and report CRON_LANES row all removed — do NOT re-add unless owner re-approves. home-ops 9c2982d.

## Multi-agent collision notes (2026-12-10 night)

- Parallel Devin sessions share this checkout: branch was switched master→fb-engage-lane mid-session; engagement_report.py lived only on `fix/li-org-engage-dry-run-journal` (PR #3346) — restored identical blob into the feature worktree. Always `git branch --show-current` + `git worktree list` before assuming file state; untracked files survive switches but committed-on-other-branch files do not.
- Used `/tmp/wt-rotating` worktree off origin/master for the PR to keep the parallel agent's fb-engage-lane checkout clean.

## Pipeline audit 2026-12-10 ~02:00 EEST

- **dispatch_engagements starvation bug FIXED** (PR #3348): actor transport errors (httpx.ReadError/OSError — e.g. sidecar socket drop) escaped `except InterfaceError` and killed the whole */10m sweep, starving all other platforms' pending rows. Now caught per-row → rollback + last_error + row stays pending. Regression test in test_engagement_tasks.py.
- **threads-engage-pass now points at threads_pwa_engage_pass.sh** (PWA-first wrapper w/ phone fallback) in both dispatcher LANES and report CRON_LANES label — matches threads-engagement SKILL.md lane priority.
- **bluesky-engage-pass BLOCKED-COMPLIANCE**: script never existed on master; PR #3341 draft had direct replies bypassing the SocialAuto pipeline → crontab line commented by parallel agent, lane removed from dispatcher + report CRON_LANES. Re-add both sides if #3341 lands compliant.
- **Live lane inventory now**: celery 6 rotating lanes + cron 4 lanes (ig :23, threads-PWA :47, tiktok :07, tiktok-pwa :41). fb + bluesky out.
- LinkedIn sidecar rate-limited until ~00:57 UTC 2026-12-10 (navigation_http_error cooldown) — LI acts pause by design; other platforms now unaffected thanks to the dispatch fix.
- celery-beat/workers restarted ~23:50Z (post-merge image sync); ops_watchers repopulate as lanes hit slots.

## Conflict watch

- RESOLVED: #3346 merged 23:51Z but its squash contained ONLY li_org_engage.py — engagement_report.py never reached master, so #3348 adds it cleanly with no conflict.

## Bluesky lane rework 2026-12-10 (PR #3341)

The draft's direct-act script (backend/scripts/bluesky_engage.py + bluesky_engage_pass.sh wrappers, .devin/.cursor) was RETIRED for BLOCKED-COMPLIANCE and replaced with a first-class pipeline citizen on branch bluesky-engage-lane (commit 5cb8ed847):
- `app/worker/tasks/engagement_ingest_bsky.py` — beat `engagement-ingest-bsky-feed` hourly :10; timeline + one md5-rotated niche searchPosts query -> engagement_candidates; batched getProfiles for is_followed; meta_data carries cid/author_did/query/source.
- `app/services/engagement_actors/bluesky_actor.py` — act() like/repost/comment via com.atproto.repo.createRecord; target_post_id = record at-uri, cid resolved fresh via app.bsky.feed.getPosts; comment drafts pass normalize_llm_comment + existing preflight/serena/human gates; 429 -> {skip} + apply_429_backoff.
- Registered: actors map "bluesky", LIKE_PLATFORMS, daily cap 25, deeplink bluesky://. NO follow acts (pipeline has no follow action type).
- 14 tests in tests/unit/test_bluesky_engage_pipeline.py; 199 engagement tests pass; ruff clean.
- Still DRAFT — owner review before ready/merge. Once merged+deployed, bluesky re-enters the lane inventory as a CELERY platform (not a cron lane — nothing to add to engagement_daily_vary or CRON_LANES).

## Deploy note

Merged code reaches prod via GHCR image rebuild + stack-image-sync (socialauto-standalone is image-only, no bind mounts). celery-beat + workers need the new image before schedules/report go live; crontab dispatcher lanes are live NOW (host-side, independent of deploy).