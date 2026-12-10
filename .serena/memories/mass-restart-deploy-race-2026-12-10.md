# mass-restart-watch DEPLOY-WAVE fix + deploy recreate race (2026-12-10 eve)

## mass-restart-watch classifier bug — FIXED (home-ops commit 1454671, main)

`~/scripts/mass-restart-watch.py` (symlink → `home-ops/scripts/`) alerted
UNEXPLAINED on legit deploy waves during the merge treadmill. Root cause:
it only matched the `deployed <sha> healthy` DONE line in deploy-watch.log,
which lands ~1-2min AFTER the compose recreate — `wave_epoch - deploy_ts`
went negative, and chained deploys left only the latest (post-wave) marker.

Fix shipped:
- `recent_deploy_markers()` collects BOTH deploy START (`— deploying`) and
  DONE (`deployed … healthy`) markers from deploy-watch.log + pr-land-watch.
- Compares the wave's REAL earliest member StartedAt (not the floored
  120s bucket) — all classifiers now use `wave_ts`.
- DEPLOY-WAVE requires >=50% of wave members in `APP_TIER` set — infra waves
  near a deploy still alert.
- Verified live: correctly classified the 15:54 UTC ENGINE-RESTART wave
  (61 containers, Docker Desktop backend restart) and would classify the
  15:25 wave (deploy of bc5303250) as DEPLOY-WAVE.

## Deploy recreate race — 3 services stranded ~5min (self-healed + manual converge)

Deploy of `189b35c00` (#3453) at 16:12 UTC recreated the app tier but left
`social-worker-media-fast`, `social-worker-reports`, `social-frontend` as
hash-prefixed `Created`-not-started containers while 5 workers ran under
mangled `<id>_service` names (the documented recreate removal race).

Coverage that exists: `compose-watchdog.sh` detects `created|restarting|
exited|dead` past `CREATED_GRACE_S` and restarts them (10min cadence);
`compose-healer` container runs `compose-converge.sh` every 600s.

Manual converge applied: `docker compose -f deploy/socialauto-standalone/
docker-compose.yml --project-directory deploy/socialauto-standalone up -d
<svcs>` then `docker start` for stragglers; renamed
`7db5e4c3f32c_celery-beat`→`celery-beat` and `9e7c91eb3b88_social-frontend`
→`social-frontend` (other workers converged to plain names via compose).

Diagnostic gotcha hit: `docker ps -a --format '{{.Names}}' | grep -qx
social-worker-media` BLOCKED false-positive — `-x` exact match still hit
because... actually it was substring `social-worker-media-fast`; use
`grep -x` on the names column carefully or compare full names.

## ingest_ig_feed critical alert — transient, resolved

`[ops-agent/critical] Worker task failed ingest_ig_feed` (16:01Z,
"Server disconnected without sending a response") = worker fork killed
mid `/session/evaluate` by the 15:54 UTC Docker Desktop backend restart.
NOT missing task registration (ops-agent RCA was wrong — both tasks show
in `celery inspect registered`). `sync_all_analytics` sibling failure was
`CannotConnectNowError: database system is starting up` — Postgres still
recovering. max_retries=0, hourly beat at :35 — self-heals next run.
Manual rerun sent via `celery_app.send_task` → queued on `default`
(47→54 deep post-outage backlog, draining ~2-3 tasks/min).

## Session state at close

- All 9 workers + api + beat + frontend Up (healthy), plain names restored.
- linkedin-browser-sidecar: rate_limited cleared post-restart,
  browser_connected=true (fresh container reset the 16:28 circuit).
- LI phone-CDP portal lane still the working dev-portal path.
- Member DP: token live, changelog/snapshot verified, tool merged (#3445)
  + full-JSON fix merged (#3450) + deployed (bc5303250).
- Matched Audiences: read OK (5 segments), write 403 pending LinkedIn
  identity vetting — needs owner ΓΕΜΗ certificate; 5 cases in flight.
