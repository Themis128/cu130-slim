# LinkedIn sidecar split-brain — CORRECTED resolution 2026-12-10

## Root cause of today's publish failures (all evidence in)
1. SPLIT-BRAIN: two sidecars. Workers dual-homed on cu130-backend +
   socialauto-standalone_default resolved `linkedin-browser-sidecar`
   to the DEV container; host tooling hit the STANDALONE one.
2. SESSION TRUTH (Cookies sqlite, decisive):
   - dev-linkedin-browser-sidecar profile HAS li_at valid to 2027-12-09
     + fresh bcookie/bscookie — LIVE session.
   - linkedin-browser-sidecar (standalone) profile has ZERO li_* cookies
     — session DEAD. has_session:true was a false positive (file-exists
     check only). Retired: `docker stop`ped, stays stopped.
3. THROTTLE WALL: navigation_http_error = LinkedIn HTTP error statuses.
   Under it /article/new never hydrates. Every probe extends it.
4. DOCKER FLAPS: engine died ~17:05Z, ~17:39Z, ~17:58Z (vsock/DD
   instability). 17:58Z flap killed the in-flight newsletter dispatch.
5. PHONE PROXY: dev sidecar egress = LINKEDIN_PROXY=
   socks5://100.84.31.85:18080 = microsocks ON THE GALAXY S22 (mobile-IP
   egress for LinkedIn trust — deliberate, do NOT swap to warp-proxy:
   different IP reputation, checkpoint risk). ~18:35Z Termux/microsocks
   died (doze); sshd :8022 also refused, ADB dead — phone needs physical
   wake or doze window. warp-proxy container ALSO OOM-exited (137) and
   was restarted; it is NOT the sidecar's proxy anyway.

## Canonical config
- dev-linkedin-browser-sidecar = ONLY LinkedIn sidecar. No host port
  publish (owner reverted compose line — do NOT re-add). Reach via
  `docker exec dev-linkedin-browser-sidecar curl localhost:9225` or
  in-network name from social-api/workers.
- All skill scripts retargeted (cu130-slim .devin+.cursor, home-ops
  scripts incl. ops-ledger-watch.py which now probes via docker exec +
  sidecar_http() through social-api — it previously would have
  docker_restart-ed the retired standalone every 15min).

## server.js patch (hot-deployed 2026-12-10 ~18:30Z, uncommitted in repo)
- handleNewsletterPublish: editorUrl captured at editor-ready; new
  ensureEditor() (goBack → goto fallback, 120s) called before each media
  item and before publish step. Fixes observed drift: after media-1 the
  SPA bounced tab to /in/<member>/recent-activity/all/ → media-2/3
  "image/video insert button not found" → "Next/publish button" missing.
- File lives at linkedin-browser-sidecar/server.js in repo AND was
  docker cp'd to /app/server.js + container restarted (image is stale —
  repo HEAD already had keep-open login patch #3426 the container lacked).

## Newsletter issue state
neuralese-2026-12-10 (fe2de952): FAILED at 3/3 attempts.
- Attempt 3 (18:18Z) reached media-done then publish-button-not-found
  due to the editor drift above; backend refused (media gate).
- Manual requeue watcher running: ~/logs/li-proxy-watch.sh polls
  100.84.31.85:18080; on open + logged_in session it resets
  status=queued attempts=1 and dispatch fires automatically.
- Dedup guard (findPublishedArticleByTitle) protects against
  double-publish on retry.
- java-security-gap-2026-12-07 "failed" has live article_url — verifier lag.
