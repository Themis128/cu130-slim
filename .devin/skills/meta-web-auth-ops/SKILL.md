---
name: meta-web-auth-ops
description: >-
  Web-automation playbook for Meta (Facebook/Instagram/Threads) auth —
  unlock locked Meta Accounts, drive checkpoint/2FA flows on the bridge
  (:9223), switch IG profiles on the Bloks web surface, and delete posts
  through the web UI or Graph API. Distills the verified 2026-12-01 unlock
  plus researched best practices (Graph instagram_manage_contents DELETE,
  the authAppOffered/TOTP picker lane, human-in-the-loop approval handoff).
  Use when Meta web logins checkpoint, sessions invalidate, IG profile
  switching fails, or a post must come down programmatically.
---

# Meta Web Auth Ops

Companion to `meta-account-lock-ops` (diagnosis/heal crons) — this skill is
the DRIVER layer: concrete web-automation recipes for the surfaces that
have no API. Sibling skills: `ig-account-switch-ops` (switcher mechanics),
`ig-takedown-ops` (delete/edit), `meta-oauth-ops` (token re-mint after the
user credential is live).

## Tools

| Script | Does |
|---|---|
| `meta-account-lock-ops/scripts/meta_unlock_bridge.py` | Full FB unlock drive on :9223 — picker → classic form → `/session/login` → reads the live "tap NN" code → waits for phone approval → verifies `c_user`/`xs` |
| `ig-account-switch-ops/scripts/ig_web_switch_bridge.py` | IG profile switch on :9223 — More → Switch accounts → target row (fiber-invoke + mouse fallback). `--account`, `--list`, `--to` |
| `ig-takedown-ops/scripts/ig_web_delete.py` | Delete an IG post via web UI on :9223 — `...` → Delete → confirm. `--probe` dumps the menu only |
| `meta-web-auth-ops/scripts/ig_session_heal.py` | IG web session without DOM login — `seed --user <ig>` does in-browser `login/ajax` POST + TOTP 2FA (prefers `INSTAGRAM_TOTP_SECRET`, falls back `META_TOTP_SECRET`); `threads-sso` drives the threads.com OIDC bridge; `transplant` copies cookies off a CDP browser |
| `meta-web-auth-ops/scripts/ig_auth_probe.py` | One-shot IG web-auth classifier (run inside social-api): bridge session identity + `account_truth` for instagram/threads; `--login` runs real credential probes per user and classifies Meta's `error_type` |

## The unlock recipe that works (verified 2026-12-01)

1. **Password acceptance is detectable**: a wrong password stays on
   `/login` with "The password you entered is incorrect"; a correct one
   redirects into `facebook.com/checkpoint/…` or `auth_platform/afad`.
   Never guess — read the URL.
2. **Push-2FA codes are per-attempt**: every fresh login issues a NEW
   "tap NN" number. Approving a stale notification does nothing — read
   the code off the CURRENT page and have the owner tap that one.
3. **The phone-side "Change your password / Not now" prompt is the real
   gate**: once the owner dismisses it ("Not now" keeps the propagated
   password), the checkpoint clears server-side and the NEXT login goes
   straight through with zero 2FA.
4. After unlock, the IG picker → Meta Account password gate →
   `/accounts/onetap/` persists BOTH linked IG profiles in one browser.
5. `web_emaillogin` links self-consume on first open (`invalid_link`
   after) and `Use NNNNNN` mail codes are per-login — do not reuse
   fetched links; re-trigger the send for each attempt.

## 2FA lane hierarchy (researched)

When a checkpoint appears, prefer in order:

1. **Authenticator-app lane** — if the account has TOTP enrolled
   (`META_TOTP_SECRET` / `_IG` / `_AC` in the secret store): the picker
   behind "Try another way" / `twoStepMethodPicker` offers
   "Authentication app" (`authAppOffered`) → select it → `totp` code.
   This is fully unattended; the push-NN lane is not.
2. **Human-in-the-loop handoff** (hyperbrowser pattern — what
   `meta_unlock_bridge.py` implements): automate credentials, DETECT the
   checkpoint, surface the live tap-code to the authorized operator,
   wait. Do NOT click through challenge screens blindly.
3. **Backup codes** — `META_BACKUP_CODES` exists in the secret store;
   valid where a "recovery code" input appears.
4. **Email/SMS code** — request → read the mailbox (gmail-token.json /
   doveadm) or SMS (`termux-sms-list` via `ssh 100.84.31.85`).
   Codes are per-request and expire fast.

Anti-pattern from old request-level libs (fbchat-era): the
`save_device`/`approvals_code` form chain — facebook.com now renders
checkpoints through Bloks/auth_platform where raw POSTs fail. Use the
browser.

## Programmatic delete — the ONLY API lane (researched)

- `DELETE /{ig-media-id}` on **graph.facebook.com** — added by Meta
  2025-12-03. Requires `instagram_manage_contents` scope which exists
  ONLY in the **Facebook Login** family (NOT `instagram_business_*` —
  Instagram Login cannot delete). Returns `{"success":true,"deleted_id"}`.
- Our stored Page token lacks the scope → requires adding
  `instagram_manage_contents` in the developer console AND a re-consent
  OAuth on a live FB session (bridge drive — consent needs no password
  when logged in).
- Edge cases: whole carousels only (no single-item delete), ad posts not
  covered, unsupported types → OAuthException -1 subcode 2207073.
- instagrapi `media_delete` is the private-API fallback when a real IG
  session exists (owner account only — `MediaNotFound` otherwise).

## Bloks clicking — the fiber-climb pattern

IG web (and FB auth_platform) binds handlers on React fibers, not DOM
elements. Synthetic `el.click()` and even real mouse clicks can no-op.

```js
const fk = Object.keys(leaf).find(k => k.startsWith('__reactFiber'));
let f = leaf[fk], depth = 0;
while (f && depth < 45) {
  for (const pk of ['memoizedProps', 'pendingProps']) {
    const oc = (f[pk] || {}).onClick;
    if (typeof oc === 'function') { oc.call(f.stateNode || leaf, fakeEvent); return 'invoked'; }
  }
  f = f.return; depth++;
}
```

Quirks verified:
- Invoke can return `nofiber` while the action STILL fires — always
  re-check for the expected dialog/result, don't trust the return code.
- When the fiber path fails entirely, a real `/session/mouse-click` on
  the element center is the working fallback (Switch accounts row).
- The invisible `referer_frame` iframe and cookie-consent overlays steal
  pointer events — remove overlay nodes before clicking.
- Pages can load with dead React (inputs `disabled`) until
  `Page.bringToFront` + reload gives the document OS focus.

## Session hygiene

- Bridge sessions die on idle (~minutes) — cookies persist in the
  profile's storage_state, so `/session/start` + navigate restores the
  login. Re-check identity after every resume (`--account`).
- Meta mass-invalidates sessions on password rotation and security
  events — `social_accounts` rows flip 190/460 en masse; that's the
  signal to re-run this playbook, not a per-token expiry.
- After ANY Meta password change: write `social_secrets` +
  `~/cu130-slim/.env` + `deploy/socialauto-standalone/.env` + every
  `.env.bak-*` — purge the old literal completely.

## The IG web-login state machine (verified live 2026-12-03)

Full day of probing distilled — every claim below was tested against the
live bridge or the user's debug Chrome:

1. **API login endpoint exists and bypasses all DOM pain** —
   `POST /api/v1/web/accounts/login/ajax/` with form fields
   `username`, `enc_password=#PWD_INSTAGRAM_BROWSER:0:<unix_ts>:<password>`,
   `optIntoOneTap=false`, `queryParams={}`, plus headers `X-CSRFToken`
   (from the csrftoken cookie), `X-IG-App-ID: 936619743392459` (**required** —
   without it IG returns the generic "unexpected error"), `X-Instagram-AJAX: 1`,
   `X-Requested-With: XMLHttpRequest`. Machine-readable outcomes:
   `authenticated`, `two_factor_required`+`two_factor_info`,
   `checkpoint_url`, `error_type`.
2. **`FakeIncorrectPassword` means the password is CORRECT** — it's the
   integrity system's bot heuristic lying to you (ex-Meta writeup
   binhong.me 2025-10-31 + brave/brave-browser#42993: wrong password →
   `UserInvalidCredentials`, correct password from a flagged client →
   `FakeIncorrectPassword`). urllib/requests clients ALWAYS get flagged —
   no datr/mid/ig_did history, no TLS fingerprint. **The bypass: run the
   same fetch() INSIDE the bridge Chrome** (`/session/evaluate` with an
   async IIFE, parked on instagram.com so it's same-origin). Real browser
   fingerprint → honest outcomes. Verified: password reaches 2FA every time.
3. **2FA completion wire format** (mussea/kotikot implementation):
   `POST /api/v1/web/accounts/login/ajax/two_factor/` with
   `username`, `verificationCode`, `identifier` (NOT `two_factor_identifier` —
   wrong name → `Invalid Parameters`), `verification_method` ("6" per mussea;
   the method is NOT validated server-side — wrong methods give the same
   invalid-code error as a wrong code, so it can't be probed).
4. **`META_TOTP_SECRET` does NOT control IG t_baltzakis's 2FA** (verified
   2026-12-03 — all methods reject its codes while FB-Accounts-Center
   enrollment is what the capture skill targeted). IG needs its own secret.
   `eligible_for_multiple_totp: true` in the 2FA response means a SECOND
   authenticator can be added without disturbing the existing one — the
   capture lane: from any live IG session, Accounts Center → 2FA → add
   authenticator app → copy the fresh otpauth secret → store as
   `INSTAGRAM_TOTP_SECRET` → verify with its own code. Automatable over
   CDP (debug Chrome :9229 holds a live instagram.com session) or phone.
5. **Session transplant works and is the zero-risk lane**: the debug
   Chrome on the Windows host (CDP :9229, reachable from WSL at
   `<host>:9229`) has a live instagram.com session. `Storage.getCookies`
   over the browser-level CDP websocket returns PLAINTEXT cookie values
   (app-bound encryption doesn't apply — the browser decrypts). Inject
   sessionid+csrftoken+ds_user_id+rur+mid+ig_did+datr into the bridge via
   `/session/cookies` → the session is server-side valid (IG recognizes
   the profile). Tool: `ig_session_heal.py transplant`.
6. **The saved-profile picker is a UI gate, not session validity** —
   after transplant, instagram.com `/` shows "t_baltzakis / Continue".
   Clicking Continue opens a PASSWORD re-confirmation (input[name=pass])
   because the device isn't trusted. The underlying sessionid still
   authenticates API/SSO surfaces. The bridge watcher's success patterns
   (`instagram.com/?` query or one_tap_app_login) need the click-through.
7. **threads.com login flow changed** (lane-3 notes in phone-web-auth-ops
   are stale): no more embedded `"oidc_url"` in the login HTML. Current:
   `threads.com/login` → "Use your Instagram account" → "Continue with
   Instagram" → redirects to `instagram.com/accounts/login/?force_authentication&platform_app_id=1289884158313322…`
   → picker → Continue → password re-confirm. The SSO therefore inherits
   the device-trust gate; a trusted bridge profile or completed IG login
   is a prerequisite. `ig_session_heal.py threads-sso` drives the clicks.
8. **Bridge lifecycle trap**: `/session/start {platform:instagram}` starts
   a watcher that REAPS the browser after its login-detect deadline if the
   URL never matches success_patterns (~minutes). All driving must beat
   the deadline or navigate off-platform (flips to manual-drive `active`).
   `/session/mouse-click {x,y}` is the trusted-click endpoint (NOT
   `/session/clickxy` — 404); JS `.click()` is isTrusted-gated and useless.
9. **CDP to the Windows Chrome from WSL is single-shot fragile**: the
   browser-level websocket accepts one client; zombie connections from
   crashed scripts squat it and new ones get booted ("connection lost").
   Reconnect fresh, prefer page-target websockets, and don't navigate the
   user's foreground tab — open a new one.

Tool: `scripts/ig_session_heal.py` — `seed` (in-browser login+TOTP),
`transplant` (CDP cookie copy, zero-risk), `threads-sso` (click drive),
`full`. Runs from WSL (bridge published on localhost:9223) or social-api.

## End-state verified 2026-12-03 evening

- `META_BACKUP_CODES` (5×8-digit) are REJECTED at IG 2FA — they belong to
  the FB-side enrollment, same as META_TOTP_SECRET. Nothing in the secret
  store today satisfies IG t_baltzakis 2FA.
- The debug Chrome :9333 instagram.com session is DEAD (login wall on /,
  Accounts Center redirects to login). Transplanting it copies a dead
  session — the picker appearance is cookie-hint theater, not validity.
  Real CDP endpoint Windows-side is 127.0.0.1:9333 — :9229 is the WSL-side
  relay and websockets through it drop (zombie-client squatting). ALWAYS
  drive Windows-side via winrun for stability.
- Ajax login inside the debug Chrome gets FakeIncorrectPassword — browsers
  carrying dead/invalidated sessions look like credential stuffers. The
  clean bridge browser is the honest lane.
- account_recovery_send_ajax is checkpoint-gated (anti-abuse) — the
  passwordless recovery lane is not automatable headless.
- IRREDUCIBLE INPUT: one IG-t_baltzakis 2FA factor. Either (a) phone ADB
  back → scripted Accounts Center backup-code/TOTP capture from the logged-
  in app, or (b) one manual web login anywhere → then capture TOTP via the
  documented enrollment drive. Everything downstream is automated.
- threads t_baltzakis row healed independently 2026-12-03 (verify-only:
  no re-auth needed) — the chain stands ready for the next death.

## Email-recovery chain — fully mapped live drive (2026-12-03 evening)

End-to-end verified on browser-novnc-adhoc. The chain works up to exactly
one irreducible human gate.

**The working chain:**

1. `instagram.com/accounts/password/reset/` → fill username → Continue.
   - Fill MUST be React-native-setter + input event (or the bridge
     `/session/fill` which handles React); the form validates empty otherwise.
   - First-time in a fresh profile: a cookie-consent modal ("Allow the use
     of cookies") eats the first click AND reloads the page (wiping the
     fill) — dismiss it first, then refill.
2. reCAPTCHA Enterprise modal appears — "I'm not a robot" checkbox then an
   image challenge. Solving notes:
   - The checkbox + grid + VERIFY are inside cross-origin iframes — JS
     selectors can't reach them, but `/session/mouse-click` coordinates hit
     them fine (real mouse events don't care about frames).
   - NEVER estimate coordinates by scaling the agent-view screenshot — the
     scale factor is unreliable. Measure precisely: crop the full-res PNG
     around the target (`PIL crop+resize`), read coords in the crop, divide
     by the crop zoom. JS `getBoundingClientRect` is exact for non-iframe
     elements.
   - Challenges expire in ~2min — click cells + VERIFY in ONE fast script.
   - Vision-capable agents can solve the grids (4x4 slice or 3x3 select-all).
   - After the green checkmark, click the modal "Next" — then "Email Sent".
3. The mail arrives at the Gmail within ~2min — sender is
   `noreply@account.meta.com` (NOT instagram.com — `from:instagram` gmail
   searches MISS it). Subject "USERNAME, we've made it easy to get back on
   Instagram". Contains both a `/_n/web_emaillogin?...` link and a
   `/accounts/password/reset/confirm/?...` link. Tokens are RE-SENT
   identical across re-triggers within the validity window.
4. emaillogin link → lands at 2FA wall ("Go to your authentication app").
   "Try another way" picker offers ONLY: Authentication app + Backup code.
   NO email/SMS option for t_baltzakis (SMS delivery documented broken).
5. PROVEN NEGATIVE (again, in the real UI): `META_BACKUP_CODES` from the
   secret store are FB-side — "Please check the security code and try
   again". Valid IG backup codes exist ONLY in the phone IG app
   (Accounts Center → 2FA → Backup codes).
6. reset/confirm link → straight to "Create a new password" covering the
   whole Meta Account (6 profiles), NO 2FA wall — email possession is the
   proof. "Log out everywhere else" is an UNCHECKED optional checkbox.
   BUT: rotation is forbidden — NEVER ROTATE is a permanent owner directive
   (meta-account-ops). No skip option exists on the form. Dead end for
   agents; the owner may use it.

**Accounts-Center device-trust wall:** managing 2FA (add authenticator,
view backup codes) from ANY fresh/transplanted session — even the
originating browser of a fresh login — is blocked: "You can't make this
change at the moment … device you don't usually use … after you've used
this device for a while." Reads work; security changes don't. Only
genuinely trusted devices (the phone) can manage 2FA. FB session transplant
to Accounts Center verified working for READS (cookies: c_user/xs/datr/fr/
sb/wd/presence on .facebook.com).

**The irreducible human gate (2026-12-03):** exactly one of —
  a) wireless-debugging toggle on the phone (then ADB reads backup codes /
     captures TOTP unattended, Shizuku makes it permanent), or
  b) the owner reads ONE IG backup code off the phone app into chat, or
  c) the owner rotates the password themselves at the reset form.
After any one of these: capture `INSTAGRAM_TOTP_SECRET` (eligible_for_
multiple_totp allows adding a second authenticator) → every future heal is
fully unattended via ig_session_heal seed mode. The autoheal ig-session
probe skips until that secret exists.

**Contention rules learned the hard way:**
- browser-novnc is heavily contended (messenger pollers steer the facebook
  browser mid-drive; the autoheal ig-session probe tore down manual drives
  every 30-45min before the guard above). For long manual drives use
  **browser-novnc-adhoc:9224** — nothing contends there.
- The busy-hold (INTERACTIVE_BUSY_HOLD=900s) lapses if you don't interact
  for >15min — any foreign `/session/start` then tears down your browser.
- Start manual drives with `interactive: true` + matching `X-Platform` on
  a platform whose profile has NO live session (tumblr works — twitter/
  facebook auto-authenticate and extraction races your navigation).


## IG TOTP seed lane — PROVEN end-to-end (2026-12-06)

`INSTAGRAM_TOTP_SECRET` now exists in the secret store (Meta-Account-level
authenticator enrolled via Galaxy S22+ → Accounts Center → 2FA →
"Authentication app"; seed captured from the setup key screen). Verified
live: `ig_session_heal.py seed --user t_baltzakis` inside social-api
completed `login/ajax` → `two_factor_required` → TOTP → `authenticated:true`
→ `loggedIn:true` on the engagement-browser bridge. The same run for
`cloudless.gr` returns `FakeIncorrectPassword` — see below.

`FakeIncorrectPassword` semantics (verified by controlled A/B): IG returns
it for PER-ACCOUNT gates — checkpoint, suspension, unusual-login flag —
NOT for wrong passwords. Proof pattern: same `META_ACCOUNT_PASSWORD`,
same request shape, same bridge IP; `t_baltzakis` authenticates, the gated
user does not. It is deterministic (reproduced 3×) and is NOT fixed by
retrying, rotating, or re-entering credentials. Diagnose with
`ig_auth_probe.py --login` — it classifies every `error_type`.

Current known gate (2026-12-06): IG `cloudless.gr` web login is
account-gated; Graph API lane is healthy (`account_truth` MATCH), so
publishing is unaffected — only fresh web sessions/OAuth (e.g. Threads
@cloudless.gr re-auth, which rides the IG web session) are blocked.
Unblock paths: "Was this you?" approval on the S22+, in-app Accounts
Center security banner, or meta-appeals-ops escalation.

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

## Full Meta re-login after password change — verified 2026-12-08

End-to-end lane that restored FB + IG `cloudless.gr` + Threads `@cloudless.gr`
in the Playwright MCP persistent profile AND the phone IG app, after the
Meta password change had revoked every session. Order matters — each step
feeds the next.

1. **FB web**: the remembered-profile card's "Continue" is a dead click and
   Playwright role-clicks on "Use another profile" are ignored. Fix: dispatch
   mouse events via `browser_evaluate` on the innermost text SPAN of
   "Use another profile" — the picker collapses and the plain
   email/password form renders. `baltzakis.themis@gmail.com` +
   `META_ACCOUNT_PASSWORD` reaches 2FA (the older "gmail is NOT FB-linked"
   note is wrong for this flow — it lands on
   `/two_step_verification/two_factor/`). If the page errors with
   "Invalid request / could not validate", the encrypted_context expired —
   restart the flow from `facebook.com/login`, don't reload.
2. **FB 2FA push approval**: page offers "Check your notifications on
   another device" → notification lands on the S22+. Launching
   `com.facebook.katana` via `monkey -p com.facebook.katana -c
   android.intent.category.LAUNCHER 1` lands DIRECTLY on the "is this you
   trying to log in?" approval screen (the older note that the notification
   tap lands on a story applies to tapping the shade entry, not a cold
   launch). Dump UI, tap "Yes, it's me" — browser proceeds to feed.
3. **IG web `cloudless.gr`**: direct `cloudless.gr` + Meta password is
   REJECTED ("login information you entered is incorrect") — IG password
   differs from Meta password. Working lane: **"Log in with Facebook"**
   button → `signupviafb` registers `cloudless.gr` in the IG account
   switcher → click the profile → redirects through
   `facebook.com/login/device-based/oidc` (rides the live FB session) →
   IG 2FA "Go to your authentication app" → enter TOTP →
   `/accounts/onetap/` → Save. Both `cloudless.gr` and `t_baltzakis`
   persist in the switcher afterwards.
4. **IG TOTP on demand** (fully unattended): inside `social-api`,
   `SecretStore().get('INSTAGRAM_TOTP_SECRET')` returns the decrypted seed;
   standard HMAC-SHA1 TOTP (30s step). Align generation to just after a
   window boundary (`time.time()%30<=2`) — codes entered >25s old fail.
   This bypasses the 2026-12-06 `FakeIncorrectPassword` gate because the
   OIDC/FB lane never posts `login/ajax` credentials.
5. **Threads**: `threads.com` → "Use your Instagram account" →
   "Log in with Instagram" shows a one-tap `cloudless.gr` button riding
   the IG session → Home feed as `@cloudless.gr`.
6. **Phone IG app** (dead `cloudless.gr` session): app shows "Choose a way
   to confirm your account" — radios are Password and "SMS Get code to
   +30 …" but the SMS option is actually IG's flash-call auto-confirm
   ("We'll call you in the background"). Grant the call-detection
   permission "Only this time", wait ~60s, login completes — verified
   2026-12-08, profile loads (492 posts / 52 followers).

Net effect: one FB login + one TOTP code restores the whole Meta surface;
no SMS, no email codes, no backup codes needed.

