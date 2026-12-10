# LinkedIn sidecar split-brain — CORRECTED resolution 2026-12-10

## Root cause of today's publish failures (all evidence in)
1. SPLIT-BRAIN: two sidecars. Workers dual-homed on cu130-backend +
   socialauto-standalone_default resolved `linkedin-browser-sidecar`
   to the DEV container; host tooling hit the STANDALONE one.
2. SESSION TRUTH (Cookies sqlite, decisive):
   - dev-linkedin-browser-sidecar profile HAS li_at valid to 2027-12-09
     + fresh bcookie/bscookie — LIVE session (verified logged-in
     /messaging page via /debug/eval).
   - linkedin-browser-sidecar (standalone) profile has ZERO li_* cookies
     — session DEAD. has_session:true was a false positive (checks
     file existence only). The 15:42Z "unattended relogin" wrote
     li-session.json but never landed cookies in the persistent profile
     (profile-lock errors: "Opening in existing browser session").
3. THROTTLE WALL: sidecar circuit reason navigation_http_error =
   ERR_HTTP_RESPONSE_CODE_FAILURE (LinkedIn HTTP error status, 429-class
   soft block). Under the wall /article/new never hydrates -> "Article
   editor did not render within 240s". Both sidecars tripped it; every
   probe/attempt extends it (memory rule 3). Two live profiles on one
   account+IP doubled the automation footprint — likely contributed.
4. DOCKER FLAPS: engine died ~17:05Z and ~17:39Z and ~17:58Z (vsock/
   Docker Desktop instability). Each flap restarts all containers via
   restart policies. The 17:58Z flap killed the in-flight newsletter
   dispatch mid-publish.

## Final configuration (canonical = dev sidecar)
- `docker stop linkedin-browser-sidecar` (standalone, dead session anyway)
- dev-linkedin-browser-sidecar RUNNING, healthy, session live, circuit clear.
- docker-compose.yml: `127.0.0.1:9225:9225` publish was added then REVERTED
  by owner — dev sidecar has NO host port publish; reach it via
  `docker exec dev-linkedin-browser-sidecar curl localhost:9225` or the
  in-network name `dev-linkedin-browser-sidecar` / alias
  `linkedin-browser-sidecar` (resolves to dev on cu130-backend from
  social-api and workers). Do NOT re-add the publish without asking.
- Newsletter + session skill scripts retargeted to
  `dev-linkedin-browser-sidecar` in .devin AND .cursor copies
  (newsletter_diag_fire.sh, xvfb_repair.sh, newsletter_recover.py,
  newsletter_verify.py, newsletter_pipeline.py,
  newsletter_publish_direct.sh, probe_editor.py,
  newsletter_publish_autopilot.sh, session-ops/li-device-approve-watch.sh,
  SKILL.md docs).
- home-ops/scripts retargeted: li_archive_watch, li-session-verify2,
  li-approve-via-phone-chrome, li-device-approve-watch,
  newsletter_dedup_resume, newsletter_publish_direct/autopilot,
  ops-ledger-watch.py.
- ops-ledger-watch.py: LinkedIn lane now probes
  `docker exec dev-linkedin-browser-sidecar curl localhost:9225/health`
  and drives the API via sidecar_http() (urllib inside social-api).
  Previously it probed 127.0.0.1:9225 and would docker_restart the
  RETIRED standalone container every 15 min — split-brain resurrection
  hazard, now fixed.
- Cron sidecar-relogin.py targets engagement-browser (bridge) — unaffected.
  li-portal-sidecar.sh execs inside social-api — unaffected.
- Daily `docker restart linkedin-browser-sidecar` bounce cron is DISABLED
  (li-sidecar-off) — good, it would revive the dead container.

## Newsletter issue state
neuralese-2026-12-10 (fe2de952):
- 17:45Z scheduled -> claimed 17:47Z (attempt 2) -> publish killed by
  17:58Z docker flap.
- 18:16Z manually requeued (status=queued, scheduled_for=now) + deleted
  redis `newsletter:issue-dispatch:lock` (container `redis`, auth via
  REDIS_PASSWORD in cu130-slim/.env).
- Re-claimed 18:18Z as attempt 3/3 — LAST allowed attempt.
- Queue self-heals stale claims after 45min anyway
  (_recover_stale_claims in newsletter_issue_queue.py).
- If it fails at editor-render on clear session+circuit -> suspect
  LinkedIn DOM drift -> patch sidecar server.js EDITOR_SEL
  (div.ProseMirror[contenteditable="true"] ~line 4610).
- Worker "unhealthy" docker status is cosmetic: healthcheck calls pgrep
  which is missing from the image; tasks run fine.
- java-security-gap-2026-12-07 shows failed but has live article_url —
  verifier lag, not a real failure.
