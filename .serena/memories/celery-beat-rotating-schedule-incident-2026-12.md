# celery-beat RotatingPhaseSchedule incident — RESOLVED 2026-12-10

## What happened
- celery-beat crash-looped ~1h+: `TypeError: '<' not supported between datetime.timedelta and int` at `app/worker/schedules.py:48`.
- Cause: beat schedule shelve held `RotatingPhaseSchedule` pickles written with stock `schedule.__reduce__` (timedelta arg). PR #3354's `__reduce__` fix merged ~10:00 UTC but running image predated it — every boot wrote bad pickles, crashed unpickling on next tick. ALL scheduled tasks dead (publish queues, reports, Bluesky ingest).

## Resolution (verified live)
- Standalone `celery-beat` (project `socialauto-standalone`) was recreated ~10:23 UTC on the fixed image — `__reduce__` present in `app.worker.schedules.RotatingPhaseSchedule`, 0 restarts, dispatching due tasks normally.
- The earlier `docker cp` hot-patch + shelve delete is now MOOT — do not repeat; the image carries the fix.
- If it ever recurs: check `docker exec celery-beat python -c "import inspect,app.worker.schedules as s; print('__reduce__' in inspect.getsource(s.RotatingPhaseSchedule))"` → False means stale image; fix = pull `ghcr.io/themis128/cu130-slim:social-backend-latest` + recreate in `deploy/socialauto-standalone` (NOT repo root).

## TOPOLOGY TRAP (cost me a duplicate scheduler)
- Repo-root `docker compose` = project `cu130-slim` = INFRA ONLY. Running `docker compose up -d celery-beat` there created `dev-celery-beat` — a SECOND beat dispatching the same schedule (duplicate tasks). Removed it.
- ALL runtime compose commands MUST run from `deploy/socialauto-standalone/` (see AGENTS.md "Compose project topology"). `docker compose pull` from repo root also works for the shared image tag but `up` there is wrong.
- `docker cp` into a restarting container silently doesn't land — grep-verify after copy.

## Engagement fleet state (post-incident)
- Bluesky engagement is PIPELINE-COMPLIANT: `engagement-ingest-bsky-feed` celery beat (hourly :10) → engagement_candidates → score/gate → capped likes via bluesky_actor. The direct-act `bluesky_engage.py` cron lane was correctly retired (BLOCKED-COMPLIANCE comment in crontab; out of engagement_daily_vary LANES). Do NOT re-add.
- Cron lanes via `~/home-ops/scripts/engagement_daily_vary.py` (hourly fire → md5-rotated daily slots): tiktok-pwa-engage 3/day, ig-engage-pass 1/day, threads-engage-pass 1/day (PWA-first wrapper w/ phone fallback), tiktok-engage-pass 1/day phone backup.
- Facebook scheduled engagement: REVERTED by owner — do NOT re-add unless asked. FB manual-only.
- X: free tier is write-only (no read access) — engagement impossible; stays out of rotation. Memory: see x-engagement-free-tier note (rewritten below if missing).
- LinkedIn: celery engagement engine + org-page CM REST lane.
- Ops watcher for the dispatcher: `cron-engagement-daily-vary-py`.
