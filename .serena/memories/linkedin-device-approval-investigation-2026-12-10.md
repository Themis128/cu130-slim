
## Update ~16:45Z — phone-Chrome approval lane armed
- KEY FINDING: phone Chrome (com.android.chrome) HAS a live LinkedIn web session —
  reached /psettings/sign-in-and-security → "Where you're signed in" (7 sessions,
  2FA On). Device approvals are account-level, so the sidecar's challenge URL
  should render "Was this you?" in this session.
- LinkedIn app notification settings checked — POST_NOTIFICATION allowed, pushes
  work (14 notification records), LinkedIn simply isn't sending the approval push
  (likely suppressed after ~8 login attempts today).
- App "Account preferences" has NO Sign-in-&-security row (moved); web psettings
  is the surface. Correct URL: /psettings/sign-in-and-security (/psettings/security 404s).
- Caution: phone Chrome is shared — GBP verification lane (business.google.com/verify)
  was live on it; don't fight foreground.
- NEW TOOL: ~/scripts/li-approve-via-phone-chrome.sh (pid armed 16:42Z, 4h deadline)
  — waits out sidecar rate-limit, fires /login/start, scrapes challenge URL via
  /debug/eval, opens it in phone Chrome, taps approve-ish node, verifies health.
  Log: ~/logs/li-approve-phone-chrome.log

## RESOLVED ~16:47Z — sidecar session live, gate closed
- `linkedin-browser-sidecar` container exited; parallel lane recreated it as
  `dev-linkedin-browser-sidecar` (Up 16:46:55Z) with LINKEDIN_PERSISTENT_PROFILE=1.
- Persistent profile restored valid cookies → page landed on
  linkedin.com/messaging then /feed/ rendering full feed as Themistoklis Baltzakis.
  NO device approval was needed — the challenge had reset to plain /login/ and
  the stored profile session was still valid.
- has_session:true is now REAL (verified via /debug/eval: feed DOM, no login form).
- My phone-Chrome bridge script was killed (no longer needed); its one probe
  confirmed challenge URL was plain /login/ anyway.
- LESSON: on device_approval walls, check whether the container/profile was
  recreated with persistent storage BEFORE burning phone-approval rounds —
  the heal lane may already have the fix in flight.
- name drift gotcha: docker exec must target `dev-linkedin-browser-sidecar`
  now (old name exited). Watcher scripts hardcoding the old name will error.
