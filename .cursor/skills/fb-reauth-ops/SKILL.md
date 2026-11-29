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
