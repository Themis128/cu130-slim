# LinkedIn sidecar session truths (validated 2026-12-09, web-verified + production evidence)

1. **li_at is NOT a portable bearer token** — it is bound to the browser/device
   fingerprint that minted it. A transplanted li_at verifies briefly (minutes)
   then dies under re-evaluation. Tell: works, then starts failing. Never treat
   transplant as more than a minutes-scale bridge; never as the fix.
2. **The only durable session is native**: interactive login inside the sidecar's
   own persistent profile (`/login/start` two-phase flow or manual noVNC login).
   Even the flagship open-source linkedin-mcp-server does interactive-login-once.
3. **429 wall blocks EVERYTHING at network level** — login page, feed, all of it,
   regardless of session validity. Diagnose with a page-content peek
   (`/debug/eval` innerText) BEFORE theorizing about credentials (logs-first).
   The wall is fingerprint/IP-specific, not account-wide: the owner's normal
   browser and phone app keep working. Only cure: total quiet (hours), every
   probe extends it — stop hammering, push retries forward.
4. **Device approval needs the phone app OPEN** — the approval banner appears
   inside the LinkedIn app, not necessarily as a push notification. Owner's
   phone is a trusted device; the lane works once the login page actually loads.
5. **noVNC lane is baked into the image** (start.sh: Xvfb fixed display + x11vnc
   + websockify). One click: http://localhost:6090/vnc.html?autoconnect=1&resize=scale.
   Never re-inject binaries into a running container — the grafted/x11vnc lane
   crashed repeatedly; native apt binaries only.
6. Newsletters are desktop-web-only (no mobile composer) and media attachments
   hard-require the dedicated sidecar — the engagement bridge can't substitute.
7. **Phone Chrome is a THIRD live LinkedIn surface (2026-12-10)** — the
   Galaxy S22+ Chrome holds a valid session independent of the app and the
   dead sidecars. Full CDP via `adb forward tcp:9333
   localabstract:chrome_devtools_remote`; existing tabs freeze (Memory
   Saver) so drive fresh targets via browser-level ws
   (Target.createTarget → attachToTarget flatten → sessionId). li_at
   harvested but NOT transplantable (rule 1). Engagement acts can run
   in-page via Voyager fetch on this lane — see
   human-gate-ops/scripts/li_phone_cdp.py.

## Publish-window memory gate (validated 2026-12-09)

- Host RAM is 12 GB at ~90% steady state; chromium renderers die mid-publish
  (`RemoteProtocolError`, silent about:blank) when free memory drops during
  the media-upload phase. The crash restarts the composer flow from zero —
  this is why attempts failed inconsistently at different steps.
- Gate: `publish_memory_gate.sh open` pauses `ollama` +
  `tiktok-browser-sidecar` (~1.4 GB), verifies a 1500 MB floor, `close`
  restores. Wired into `newsletter_diag_fire.sh` stages 3+watch.
- Xvfb zombie class: pgrep alive but xdpyinfo cannot open :99 — x11vnc
  accepts websockets yet serves nothing (noVNC "failed to connect").
  Repair = kill -9 + rm /tmp/.X99-lock /tmp/.X11-unix/X99 + restart Xvfb,
  x11vnc, websockify. Automated in `xvfb_repair.sh`.
- li_at transplant is a dead lane (fingerprint-bound, rejected on first
  navigation regardless of freshness) — never retry it; session must be
  minted in the sidecar's own browser via noVNC login. Persistent profile
  survives container restarts (verified).
- Step traces: server.js publish-flow throws now append
  `[steps: a>b>c @ url]` — one failed attempt pins the exact composer stage
  (newsletter-scope / cover / title / body / media / seo / next / review).
  Read `last_error` before theorizing; do not probe blindly — every probe
  against a 429 wall extends the throttle.
- The diagnostic chain validated end-to-end 2026-12-09 (article
  java-gap-hackers-use-enter-company-systems published): xvfb repair →
  session health check → memory gate open → clear circuit → requeue →
  fire → watch. Encoded in `newsletter_diag_fire.sh`.

## Unattended-publish automation (owner directive 2026-12-09)

"Next time the newsletter must automatically follow the right path and be
published directly." The automation now carries:

- `memory_floor_watchdog.sh` — WSL cron every 5 min (INSTALLED
  2026-12-09): pauses ollama + tiktok-browser-sidecar below 1200 MB free,
  restores above 2000 MB. Continuous — no publish-window manual gate
  needed. Worker containers cannot manage host memory; only a host cron
  can. Never remove this cron entry.
- Xvfb self-healing supervisors in the sidecar image (start.sh) —
  container restarts self-repair the display; no manual intervention.
- Step traces on publish-flow throws — first failure is self-diagnosing.
- `_ensure_sidecar_ready` preflight already probes session+throttle before
  publishing; combined with the above, the only remaining non-automatable
  step is the once-per-months noVNC relogin when LinkedIn expires the
  session (fingerprint-native sessions last months, not days).
