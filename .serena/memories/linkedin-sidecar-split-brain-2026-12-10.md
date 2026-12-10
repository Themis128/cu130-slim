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

## Final configuration (canonical = dev sidecar)
- `docker stop linkedin-browser-sidecar` (standalone, dead session anyway)
- dev-linkedin-browser-sidecar RUNNING, healthy, circuit clear.
- docker-compose.yml: added `127.0.0.1:9225:9225` port publish to the dev
  sidecar (comment marks it canonical; do NOT run both sidecars).
- Workers resolve linkedin-browser-sidecar -> dev IP (cu130-backend alias).
- localhost:9225 -> dev sidecar.
- Newsletter skill scripts retargeted to `dev-linkedin-browser-sidecar`
  in .devin AND .cursor copies (newsletter_diag_fire.sh, xvfb_repair.sh,
  newsletter_recover.py, newsletter_verify.py, newsletter_pipeline.py,
  newsletter_publish_direct.sh, probe_editor.py,
  newsletter_publish_autopilot.sh). URL forms still resolve via network.
- OTHER skills still `docker exec linkedin-browser-sidecar` (session-ops,
  messaging, etc.) — those now hit the STOPPED container; retarget them
  to dev-linkedin-browser-sidecar or localhost:9225 when touched.

## Issue state
neuralese-2026-12-10 (fe2de952): requeued status=queued attempts=1
scheduled_for=2026-12-10 17:45Z. Beat picks it up; publish should now
hit the live-session sidecar after the throttle cooldown (~17:31Z).
If editor-render fails AGAIN on a clear session+circuit, the remaining
suspect is LinkedIn DOM drift -> patch sidecar server.js EDITOR_SEL.
