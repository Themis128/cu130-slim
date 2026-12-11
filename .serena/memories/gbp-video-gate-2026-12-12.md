# GBP video verification — human gate (ledger: gbp-video-verification)

Google Business Profile verify wizard driven to the camera step on phone
Chrome CDP (adb forward tcp:19333) on 2026-12-11/12. Address form filled
with registered business address (Thermopilon 15, Koropi 19441) + name
Themistoklis Baltzakis + org Cloudless; progress reached "Start
recording" (27%).

- Wizard state is PER-TAB ephemeral — a fresh page load resets to 7%.
  Re-staging ~30s via ~/scripts/gbp_fill.py + gbp_next.py + gbp_next2.py
  in order (they pick the business.google.com/verify tab by URL).
- OWNER ACTION: tap "Start recording" in the GBP tab on the phone and
  film the business per Google's rules — promptly, before the tab dies.
  Never upload pre-recorded video or automate the camera.
- Phone-side WS needs suppress_origin=True; wedged renderers revive via
  Target.closeTarget + Target.createTarget on ws://localhost:19333/devtools/browser.
- Watcher `gbp-verify-watch.sh` self-heals serial + tab (dynamic
  `adb devices` serial, opens the verify URL when no tab exists).

Canonical item: `mem:meta-brain-ledger` → gbp-video-verification.
