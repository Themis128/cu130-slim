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
4. SECOND DOCKER FLAP ~17:05Z: engine died again (Cannot connect to
   docker.sock), Docker Desktop processes stayed alive, engine recovered
   ~17:15Z on its own; all containers auto-restarted healthy via restart
   policies. The restart tripped a `redirect_loop` circuit on the dev
   sidecar (until ~18:20Z); it self-cleared by ~17:26Z — page_ok:true,
   has_session:true, rate_limited:false. Lesson: check /health
   rate_limited before assuming the schedule is safe.

## Final configuration (canonical = dev sidecar)
- `docker stop linkedin-browser-sidecar` (standalone, dead session anyway)
- dev-linkedin-browser-sidecar RUNNING, healthy, session live, circuit clear.
- docker-compose.yml: `127.0.0.1:9225:9225` publish was added then REVERTED
  by owner — dev sidecar has NO host port publish; reach it via
  `docker exec dev-linkedin-browser-sidecar curl localhost:9225` or the
  in-network alias `linkedin-browser-sidecar` (resolves to dev on
  cu130-backend). Do NOT re-add the publish without asking.
- Workers resolve linkedin-browser-sidecar -> dev IP (cu130-backend alias).
- Newsletter skill scripts retargeted to `dev-linkedin-browser-sidecar`
  in .devin AND .cursor copies (newsletter_diag_fire.sh, xvfb_repair.sh,
  newsletter_recover.py, newsletter_verify.py, newsletter_pipeline.py,
  newsletter_publish_direct.sh, probe_editor.py,
  newsletter_publish_autopilot.sh, session-ops/li-device-approve-watch.sh).
- Cron sidecar-relogin.py targets engagement-browser (bridge) — unaffected.
  li-portal-sidecar.sh execs inside social-api — unaffected.
- The daily `docker restart linkedin-browser-sidecar` bounce cron is
  DISABLED (li-sidecar-off) — good, it would revive the dead container.

## Issue state
neuralese-2026-12-10 (fe2de952): status=queued attempts=1
scheduled_for=2026-12-10 17:45Z. Beat picks it up automatically.
If editor-render fails AGAIN on a clear session+circuit, the remaining
suspect is LinkedIn DOM drift -> patch sidecar server.js EDITOR_SEL
(div.ProseMirror[contenteditable="true"] ~line 4610).
java-security-gap-2026-12-07 shows failed but has live article_url —
verifier lag, not a real failure.
