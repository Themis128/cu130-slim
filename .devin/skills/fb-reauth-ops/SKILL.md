---
name: fb-reauth-ops
description: >-
  Re-auth a dead Facebook/IG token — mints the FB OAuth consent URL
  (FACEBOOK_CLIENT_ID + redirect + scopes) and drives it on the bound debug
  Chrome (:9229 — :9222 is claimed by a Lenovo WebView2 on this host)
  like the LinkedIn path. Tool: scripts/fb_reauth.py —
  --url prints the consent URL, no-args drives it on CDP. Fires after the
  CloudlessDebugChrome logon task binds :9222. Includes
  fb_recover_drive.py, a passwordless login lane via the emailed recovery
  code.
---

# FB re-auth

`fb_reauth.py` → FB OAuth URL → CDP consent → fresh token. The dead-token
heal flag clears once consent lands.

## fb_session_heal.py — keep the debug-Chrome FB session alive

The OAuth-consent and Meta-Business lanes (fb_reauth, meta_billing_watch,
meta_payment_helper) all die when the chrome-debug-profile's facebook.com
session logs out. `scripts/fb_session_heal.py` closes that loop:

- `status` / `capture` / `heal` — probe → cookie re-inject (c_user+xs) →
  credential login via **FB_LOGIN_ID** (phone `306977777838`; falls back to
  FACEBOOK_USERNAME)/FACEBOOK_PASSWORD → checkpoint
  click-through → 2FA code pulled off the phone (phone-2fa-ops fb_code.py)
  → cookie jar re-stored. TG #ops alert on human-needed (deduped 6h).
- **Login identifier (verified 2026-11-27/29)**: the FB profile lives on
  the Meta Account bound to phone `306977777838`. `baltzakis.themis@gmail.com`
  resolves to a DIFFERENT Meta Account with no FB profile — FB answers
  "isn't connected to an account" for it on both /login and /identify.
- **Hidden-window viewport (root cause of "inert clicks", 2026-11-29)**:
  the debug Chrome runs minimized — `innerWidth/Height = 0`, every
  `getBoundingClientRect` box is degenerate, and mouse clicks land
  nowhere. `_ensure_viewport` (Page.bringToFront +
  Emulation.setDeviceMetricsOverride 1280x800) runs on every attach /
  navigate / reload. This was THE blocker behind the all-night
  click-failures — not `isTrusted`.
- **Inert-click fallback**: Meta's newer SPA surfaces (saved-profile
  chooser, /recover/initiate Meta-Account picker) accept
  `Input.dispatchMouseEvent` without advancing. Keyboard activation works:
  focus the role=button, send real Enter (rawKeyDown/char/keyUp).
  `_key_enter_text`/`_key_enter_label` implement it; the heal retries the
  chooser (previously clicked once and gave up — `no-login-form` loop).
- **Chooser escape**: "Continue" on the remembered-profile card loops
  forever when the stored session is stale. The heal now cycles
  Continue → Enter → "Use another profile" (reaches the credential
  form).
- Reuses an existing facebook.com CDP tab when present — fresh FB tabs
  take ~60-90s before Runtime.evaluate responds on this RAM-tight host;
  the script polls for eval liveness instead of fixed sleeps.
- **Renderer stalls ≠ dead tabs (root cause of the 2026-12-05
  session-clobber incident)**: under host RAM pressure the feed's main
  thread blocks `Runtime.evaluate` for 80s+ while tiny evals still land
  in gaps. Probing via evals alone misread the live session as logged
  out and cookie-heal clobbered fresh `c_user`/`xs` with the stored set
  — twice in one night. `probe_state` is now browser-level first:
  `Storage.getCookies` + the `/json` target URL are answered by the
  browser process and immune to renderer stalls; the DOM eval is
  best-effort enrichment (`dom: ok|stalled` in `status`). Tab liveness
  (`_wait_cmd_live`) also uses Storage.getCookies, so stalled renderers
  are kept, not replaced; `Target.activateTarget` still runs before
  attach to wake Memory-Saver'd tabs. Total probe failure
  (`eval-failed`) defers the heal — it can never inject over a
  possibly-live session again.
- Cookie jar: ~/.local/state/fb-debug-session/ (outside repo, 0600).
- Cron: */30 `heal` (flock-guarded). Companion to ig_fb_session_heal.py
  which covers the facebook-browser-SIDECAR session — this one covers
  the :9229 debug Chrome used for OAuth/Business pages.

## fb_recover_drive.py — passwordless login via the emailed recovery code

When the session is dead AND the stored cookies + credential login both
fail (Meta anti-retry flags repeated password submits — do NOT retry the
password lane, use this instead):

- `drive` — full pass: /login/identify (identifier = `FB_LOGIN_ID` env or
  default phone — NOT the mailbox) → Meta-Account picker → "No longer
  have access to these?" → "Get code via email" → poll the
  mailbox for the fresh 8-digit code (`ssh omv-ha doveadm`, newest uid) →
  submit → report end-state. `code <8digits>` re-submits a known code;
  `status` reports the current gate.
- New gate handled 2026-11-29: /recover/initiate shows a "Choose a way to
  log in — Meta Account — Themistoklis Baltzakis and 5 more" picker whose
  only options are password and the no-access link. The link's click is
  inert; keyboard Enter activates it.
- End states: `waiting-device-approval` = a human must tap "Was this
  you?" on the trusted phone (Galaxy S22 FB app) — cannot be driven.
  `password-reset` = accepted; set the Meta Account password from the
  user's credential store. `logged-in` = run `fb_session_heal.py capture`
  to store the fresh jar.
- Live-verified 2026-11-24: the Meta Account password was accepted on
  the picker gate but the 2FA SPA rendered blank; the recovery lane
  bypassed it entirely and reached the device-approval gate in one pass.
- Mail facts: codes live on **omv-ha** (not omv); Meta RE-USES the same
  code across sends in one recovery session — a bounce to the picker
  means the submit failed, not that the code is stale; `SINCE 15min`
  doveadm search + grep `[0-9]{8}` on the newest uid gets it.

## fb_login_via_ddmcp.py — credential login through the toolbox playwright

Alternate lane for when the debug Chrome is RAM-starved (renderer dies on
FB's React login repeatedly — 2026-11-29: host at ~1.8GB free, every CDP
eval dropped mid-page). The DD MCP toolbox's playwright server runs
browser-side inside Docker and rendered the full flow cleanly.

- Boots `dd_mcp_daemon` (dd-mcp-toolbox skill, ~2.5min boot), navigates
  /login, dismisses the consent overlay, fills FB_LOGIN_ID + password,
  submits, polls the 2FA interstitial for a code field (fills
  META_TOTP_SECRET-derived pyotp code) or device-approval navigation, then
  dumps c_user/xs/fr/datr/sb cookies. ONE session — the playwright
  browser dies with the gateway connection.
- `--dump-cookies PATH` writes the session jar for injection via
  fb_session_heal.py's cookie-store helpers.

## New gate findings (2026-11-29, playwright lane)

- **/two_step_verification/authentication/?encrypted_context=... renders
  BLANK for 40s+ in BOTH lanes** — it is FB's device-approval hold ("Was
  this you?" push to the trusted phone), not a broken page. No code input
  ever appears there. Poll the URL for resolution or approve on the phone
  (FB app → ☰ → Settings & privacy → Password and security → Login
  alerts / "Where you're logged in").
- **`/two_step_verification/two_factor/` direct-nav = "Not Found"** — the
  TOTP form is bound to the authentication/ interstitial's context; you
  can't shortcut past the hold.
- **Consent overlay swallows the submit**: "Decline optional cookies" /
  "Only allow essential cookies" sits ABOVE the Log in button —
  `elementFromPoint` on the button returns the overlay. Dismiss first or
  every click/Enter/JS-submit silently no-ops.
- Identifier confirmed: `+306977777838` works; both gmail and
  tbaltzakis@cloudless.gr get "isn't connected to an account".
- **mbasic.facebook.com is retired** (redirects to www; requests lane
  needs FB's encrypted token flow — abandoned).

## Gate findings (2026-11-30)

- **auth_platform/lrr_limbo** — "Try another device to continue / must be a device you've used to log in before." Fires on BOTH :9229 and the facebook-browser-sidecar after the Nov-29 password rotation invalidated sessions everywhere — device trust does NOT survive a session wipe. Only a device with a live/recent FB session passes (the phone's FB app is the only one left).
- **m.facebook.com identify resolves a DIFFERENT Meta Account than desktop** — same phone-number search: desktop shows the "Themistoklis Baltzakis and 5 more" Meta Account picker (the FB-profile account); mobile auto-resolves to the gmail Meta Account ("Your Meta Account doesn't have a Facebook profile — use Instagram to reset"). The m-site result is the WRONG account for FB recovery.
- **Desktop-UA spoof on phone Chrome fails silently** — Emulation.setUserAgentOverride gets the desktop identify page to render, but submit returns "No account found" / no-ops (Meta consistency check on UA vs device fingerprint).
- **katana won't open dev-console URLs** — `am start -d <developers.facebook.com url> com.facebook.katana` = "unable to resolve Intent"; facebook.com URLs get routed to the native feed, not the in-app browser.
- **Accounts Center via IG session works** — `accountscenter.instagram.com/home/` on :9229 renders authenticated for the gmail Meta Account (2 IG profiles, no FB). Dev console still bounces to business loginpage (needs FB identity; "Log in with a managed Meta Account" → work.meta.com = Work Accounts only).
- **Threads OAuth progressed furthest** — threads.com/login → extract `oidc_url` from HTML → instagram.com/threads/sso card click → onboarding → live session → authorize → consent → callback all driven on :9229. Exchange fails deterministically: `threads_basic` requires tester/app-review — `baltzakis_t` is NOT a Threads tester on app 1236823015256887 and no pending invite exists in Threads web Settings → Website permissions (Active|Expired|Removed only; /invites 404s).

## Pickup checklist — after the user does the Meta password step (2026-11-30)

The :9229 Chrome tab sits at `facebook.com/recover/initiate` picker → "Continue
with password" for the CORRECT Meta Account (Themistoklis Baltzakis FB profile).
Once the user types the Nov-29 password (or a fresh one they reset in the FB
app — then hand it to us), run in this order:

1. Complete the login on :9229 (TOTP secret already available via secret store
   `FACEBOOK_TOTP_SECRET` — approve `two_step_verification` with
   `fb_device_approver.py` if it pushes to the phone instead).
2. Verify session: check `c_user` + `xs` cookies on :9229.
3. Export the session → `FB_COOKIES_JSON` in all 4 secret stores (cloudless.gr
   repo secret store has the canonical writes; see credential-reset-ops).
4. Dev console: `developers.facebook.com/apps/1936126137016578/roles/roles/` →
   Threads Testers → add `baltzakis_t` → user accepts in Threads →
   Settings → Account → Website permissions → Invites.
5. Re-drive Threads authorize (the full SSO bridge → consent → callback is
   turnkey — worked twice; exchange then succeeds once tester is registered).
   Heals rows `c0c6bf77` + `1071dcd5`.
6. FB OAuth mint + drive on :9229 (now authed) → heals facebook rows.
7. IG `business_login` authorize (facebook callback) → heals 3 instagram rows.
8. Verify all 7 `social_accounts` rows flip to `active`.

Everything else (API mints, CDP drive, TOTP, phone approver) is already
automated and proven — the password is the ONLY missing input.


## Passkey reality (2026-12-06)

The owner activated **passkey** on their Meta accounts (FB/IG). Interactive
login/checkpoint surfaces may now present a passkey-first UI (device biometric
prompt). Rules for automation:

- Do NOT treat a passkey prompt as a wall — use the fallback link ("Try another
  way" / "Use password instead") and continue the documented password/OTP lane.
- The password lane remains valid: the standing rule is the Meta password is
  NEVER rotated, so password + SMS/email OTP remains the automatable path.
- On the Galaxy S22+, a passkey prompt is a biometric gate only the user can
  complete — never block on it; route around it.

