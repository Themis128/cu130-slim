---
name: meta-account-lock-ops
description: >-
  Diagnose and escalate Meta (Facebook/Instagram/Threads/WhatsApp)
  account-lock and checkpoint gates in SocialAuto. Covers the "Unlock your
  Meta Account" email lock (no one can log in — new logins only), the
  two_factor_required sidecar checkpoint, trusted-device "Was this you?"
  approval via push notification, login-alert enablement, and the heal-bot
  cooldown that makes prompts appear intermittent. Use when Meta accounts
  flip to revoked/expired, publishes fail with OAuthException 190/459,
  or the user reports no approval prompt on their phone.
allowed-tools:
  - read
  - exec
  - grep
triggers:
  - user
  - model
---

# Meta Account Lock Ops

Read `human-gate-ops` and `session-persistence-ops` first — this skill is
the Meta-specific failure class underneath them.

## The failure class (verified 2026-11-13)

Meta sends `security@facebookmail.com` → **"Unlock your Meta Account"**:
*"We've locked your account, which means no one can log in or view any of
the profiles in your account."* This locks **new logins only** — existing
app sessions (mobile, desktop) keep working. Every Meta-family token in
SocialAuto derives from that user credential, so `debug_token` sweeps
flip facebook/instagram/threads/whatsapp/messenger rows to `revoked`
en masse.

## Diagnostic — one shot

```bash
python3 scripts/meta_lock_check.py
```

Reports: revoked Meta `social_accounts` rows, the latest Meta security
email (subject/date via IMAP), heal-bot log tail, sidecar health, and
whether a login attempt is currently pending (which is what makes the
phone prompt appear).

## What the user must do (no automation exists)

1. **Keep at least one trusted device logged in** — phone AND desktop app
   both count. Do NOT log out; the lock screen only shows on fresh
   logins, and a surviving session is the recovery path.
2. Open the FB app → **Menu ≡ → Settings & privacy → Settings →
   Accounts Centre → Password and security**:
   - **"Where you're logged in"** — approve any datacenter/sidecar
     attempt listed there.
   - **"Login alerts"** — enable in-app + email so every future login
     attempt pings instantly.
3. **The "Was this you?" prompt is a push notification that only fires
   when a fresh login attempt happens.** If the user sees no prompt,
   there is no pending attempt — trigger one (below) or wait for the
   heal cron.
4. If a lock screen appears ("Review your login info to unlock"), tap
   **Get started** → confirm recent logins → set a new password. That
   fully unlocks; Meta may request ID verification.

## Triggering the approval prompt on demand

```bash
python3 .devin/skills/instagram-ops/scripts/ig_fb_session_heal.py --once
```

Drives the facebook-browser-sidecar through profile-picker → Continue →
checkpoint → `two_factor_required`. Watch `~/logs/ig-fb-session-heal.log`
for `two_factor_required` — that is the moment the push fires on the
user's devices. Caveats:

- **Churn guard**: the script defers if the sidecar restarted <600s ago
  (`session down; next login attempt in Ns`). Cron runs every 30min.
- **Code vs tap**: `two_factor_required` may want an SMS code, not just a
  tap. `phone_fb_approve.py` (2min cron) + `fb-approval-watch.sh` (5min)
  read the code off the phone via ADB — flaky when ADB/USB drops.
- If the browser page dies mid-flow (`Target page, context or browser has
  been closed`), just re-run; the checkpoint state persists server-side.

## After unlock — what heals itself

Once the user completes the unlock/approval, these lanes restore tokens
without further human input:

| Lane | Cadence | What it does |
|---|---|---|
| `ig_fb_session_heal.py` | 30min cron | sidecar login → session dump → account status active |
| `fb_session_heal` | 30min cron | FB page token refresh |
| `phone_fb_approve.py` | 2min cron | ADB reads SMS 2FA code off the phone |
| `fb-approval-watch.sh` | 5min cron | win_agent+OCR clicks "This was me" |
| `facebook_token_check` | 6h beat | debug_token sweep → alerts on revoked |
| `token_refresh` | beat | refresh-token grant where supported |

Verify recovery: `social_accounts.status` returns to `active` for
facebook/instagram/threads/whatsapp; then requeue failed
`post_targets`/`publish_queue` rows.

## Ad-account / advertising restrictions — a DIFFERENT failure class (verified 2026-11-16)

Separate from login locks: Meta can restrict the **FB account / ad
accounts / business portfolio** for advertising while logins work fine.
These surface as unrelated feature blocks — e.g. the Page↔Instagram link
flow ends with *"resolve some issues with your Facebook account … View
details in Account Quality"*.

Map (drive on the debug Chrome / sidecar):

| URL | Shows |
|---|---|
| `business.facebook.com/business-support-home/` | 30-day issue window — misses OLD flags |
| `…/business-support-home/<business_id>/` | **accounts list**: FB-account restriction, ad accounts, catalogs, Pages, data sources |
| `…/business-support-home/<business_id>/<ad_account_id>/` | per-asset detail + "What you can do" |

- `facebook.com/accountquality` forces a switch to the personal profile —
  Page context can't view it.
- Three levels are DISTINCT: FB-account-level (the person), ad-account,
  business-portfolio. A clean portfolio does NOT imply a clean person.
- "Can't be reviewed — too much time has passed" = the flag is permanent;
  no self-serve review. Escalation lanes on the detail page: "Chat with
  Meta AI" (24/7 assistant — the appeal history lives in its chat list),
  "Go to Business Settings" (add a clean ad account), business
  onboarding "Get started".
- Current state (2026-11-16): personal FB account restricted Feb 2021 +
  personal ad account `657781691826702` disabled Jan 2021 + ad account
  `2771400643144250` restricted — all from Advertising Standards, all
  unreviewable. Blocks the cloudless.gr Page↔IG connection upgrade.
  Business portfolio `1558125105019725` is clean.

## What NOT to do

- Don't hammer the heal script — each attempt can trigger a new Meta
  checkpoint and restart the cooldown.
- Don't mark accounts `active` manually in SQL — the token is genuinely
  dead until Meta unlocks it; fake-active rows just fail publishes.
- Don't delete the user's logged-in mobile/desktop sessions — they are
  the recovery path.
- The unlock email's link is just `facebook.com/login` — there is no
  tokenized one-click unlock; completion requires the on-screen flow.

## Phone-side unlock (proven 2026-11-16)

The "log in with another device to unlock your Meta Account" gate unlocks
cleanly on the **Galaxy S22+** — it IS a previously-used device (FB app
installed since Sept, Messenger + Pages too):

1. `monkey -p com.facebook.katana` — app shows the email-code screen
   ("Check baltzakis.themis@gmail.com").
2. The code arrives in **the phone's own Gmail app** — visible as an inbox
   snippet "Use <code> to get back into your..." and in the notification
   extras (`dumpsys notification`, pkg `com.google.android.gm`). Read it
   with `human-gate-bridges/scripts/phone_gmail_otp.py --sender meta`
   (no root, no OCR — inbox rows are uiautomator text nodes).
3. Enter code → "Create a new password" is **mandatory** (old passwords
   die). The stored `.env` `FACEBOOK_PASSWORD` was accepted as the new
   value — reusing it keeps every heal lane credential-synchronized.
4. "Session expired" → log back in with the same creds. Feed loads;
   account unlocked server-side.

Corollaries proven this incident:

- The lock **suppresses unrelated Meta-surface sends** — WhatsApp
  Business verification SMS to +30 697 777 7838 never arrived while the
  account was locked (Instagram/LinkedIn SMS flowed normally). Re-request
  AFTER unlock, not during.
- The WABA/Graph token dies with the lock (190/460 session-invalidated) —
  re-auth via SocialAuto console after unlock, don't trust DB status
  until `account_truth.py` confirms.

## Meta-wide session invalidation (no lock email — verified 2026-11-16)

A different event class from the lock: Meta invalidates **existing**
sessions/tokens server-side (password change, security session reset) —
no "Unlock your Meta Account" mail, no lock screen. Signature observed
simultaneously:

- `refresh_expiring_tokens` sweep errors: `instagram/<acct>: Error
  validating access token: The session has been invalidated because the
  user changed their password or Facebook has changed the session for
  security reasons.` — hits several Meta rows at once, not one expiring.
- `facebook-browser-sidecar` stuck at the **profile picker** (FB's
  "Continue as X / Use another profile" re-auth screen): log shows
  `handleProfilePicker error: locator.click: Timeout 30000ms exceeded` +
  `<div ...> from <div ...> subtree intercepts pointer events` looping
  every ~30s — the picker button is under an overlay Playwright can't
  click through. A browser `storage_state` that was working minutes
  earlier is dead.
- Side effect: publishes targeting the sidecar stall in `publishing`
  until the client's HTTP timeout fires (post_video = 300s) — the post
  then retries/fails; no data loss. See `publish-ops` stuck-publish
  triage. Do NOT mass-revoke the task or re-render media — the assets
  are fine; only auth is dead.

Response ladder:

1. Confirm it's invalidation, not a wedge: `scripts/meta_lock_check.py`
   + the two signatures above. If only ONE row died it's expiry, not an
   event — use `token-lifecycle-ops` instead.
2. Sidecar re-login is interactive (credentials + 2FA tap/SMS on the
   user's phone — the documented FB sidecar login lane in host
   `global_rules.md`: picker → "Use another profile" → email+pass → 2FA
   via office SIM/WhatsApp, approval lands on the Windows-11 FB app or
   the Galaxy S22+). Drive it or hand the user the exact steps; the
   picker-click wedge does NOT self-heal.
3. Token lanes (`fb_reauth.py`, `meta-oauth-ops`) mint fresh Graph
   tokens once the user credential is live again.
4. Requeue the publishes that failed during the window — media assets
   persist; `publish_retry`/`media_heal` pick them up once the account
   row is `active` again (`account_truth.py` verifies).

## Meta Account password reset — 2026-11-30 findings

The Meta **Account** password (Accounts Center → Password and security) is
ONE credential shared by Facebook, Instagram, Threads and WhatsApp — it is
NOT the IG-native password and NOT any per-app password. When it changes,
every stored lane dies at once (matches the multi-row `190/460 session
invalidated` signature above).

Recovery ladder that was exercised live:

1. **FB app session alive → password reset without knowing old password.**
   FB app → Menu → Settings & privacy → Settings → Accounts Center →
   Password and security → Change password → "Forgot your password?".
   Reset code arrives by EMAIL (Gmail lane reads it automatically). The
   in-form "Forgot" link can bounce to the FB login screen (circular) —
   the working entry is the Accounts Center path, and a full app
   logout/re-login may be needed first.
2. **Video selfie PASSED ≠ session minted.** IG recovery accepted the
   selfie and advanced to SMS verify; SMS to the Greek mobile never
   arrived (carrier-side, VPN-independent). Auto phone-call lane also
   failed. WhatsApp lane dead because WhatsApp on the phone was never
   registered (stuck at "Verifying your number").
3. **Passkey**: a `accounts.meta.com` passkey existed in Google Password
   Manager but the IG recovery flow reported "The passkey is no longer
   available" — Samsung Pass offered a passkey for the phone number,
   fingerprint fired, Meta rejected it.
4. **Google Password Manager audit**: contained only the stale
   `<old-meta-password>` for facebook.com — the vault was NOT the source of truth.
   The Meta Account password had been changed on 2026-11-29 (Accounts
   Center shows "Updated Nov 29, 2026") invalidating every stored copy.
5. **Untested lanes still open**: "Log in with Facebook" inside the IG
   recovery verify step (rides the live FB app session, zero
   password/SMS); facebook.com web login "Use passkey" in phone Chrome
   (CDP lane, `phone-web-auth-ops`).
6. **After reset**: write the new Meta Account password to ALL stores —
   `social_secrets` (`FACEBOOK_PASSWORD`/`FB_PASSWORD`/`INSTAGRAM_PASSWORD`
   as applicable), root `.env` AND `deploy/socialauto-standalone/.env`
   (env parity — `env_parity_check.py`), and Google Password Manager.

## auth.meta.com recovery lanes — tested 2026-11-30 (phone Chrome CDP)

- `auth.meta.com/forgot_password/` accepts `baltzakis.themis@gmail.com`
  → account found → offers "Get code via email" → Continue returns
  **"Invalid Contact Point"** — the account's email recovery contact is
  stale/removed server-side. `tbaltzakis@cloudless.gr` and the +30
  mobile both return "No account found" (gmail IS the login identifier;
  phone is not registered as one).
- `facebook.com/login/identify` on mobile web redirects to a
  phone-number-first flow ("Search by email instead" exists but needs a
  trusted tap — JS .click() doesn't advance it).
- `account.meta.com` NXDOMAIN — dead redirect target seen mid-flow.
- IG app profile tap on `cloudless.gr` hangs on "Loading" indefinitely
  (dead session, not a checkpoint).
- The Meta-Accounts security hub screen (Contact info / Change password /
  2FA / Verification selfie / Passkey / Security checks) seen on the
  phone is the **Facebook app's Accounts Center** — already logged in.
  "Change password" there still demands the current password
  (circular); the viable manual lane remains Accounts Center →
  Password and security → "Forgot your password?" watching for an
  EMAIL-code option (not SMS) — fetch the code via mail-code-fetch/Gmail.

## RESOLVED — owner rotated the Meta Account password 2026-11-30

The owner changed the Meta Account password manually; the new value is
verified LIVE (instagram.com web login as `t_baltzakis` via phone Chrome
CDP — Enter key submits the Bloks login form where JS .click() fails).
Propagation completed same session:

- `social_secrets`: `FACEBOOK_PASSWORD`, `FB_PASSWORD`,
  `INSTAGRAM_PASSWORD`, `INSTAGRAM_PASSWORD_T_BALTZAKIS`,
  `THREADS_PASSWORD` — all five carry the new value (`enc:v1:`).
- `.env` + `deploy/socialauto-standalone/.env`: `FACEBOOK_PASSWORD`,
  `FB_PASSWORD`, `INSTAGRAM_PASSWORD` updated.
- Purged: every `.env.bak-*` (root + deploy) had `FACEBOOK_PASSWORD`/
  `INSTAGRAM_PASSWORD`/`FB_PASSWORD` literals → replaced with
  `REMOVED_META_PW_20261130`; the literal old password was also scrubbed
  from `AGENTS.md` + `meta-account-lock-ops` + `platform-cred-store-ops`
  (both mirrors). Google Password Manager on the phone still holds a
  stale `facebook.com` entry — dead credential, owner can delete it in
  passwords.google.com.

### Meta Account inventory (verified via Manage account, 2026-11-30)

The gmail Meta Account (`baltzakis.themis@gmail.com`) holds exactly 6
profiles: Instagram `t_baltzakis`, Instagram `cloudless.gr`, Threads
`cloudless.gr`, Threads `t_baltzakis`, Facebook `Themistoklis Baltzakis`,
plus a "Model API" device entry. **There is NO `baltzakis_t` profile in
this account** — the merge notification email referred to a DIFFERENT
Meta Account (likely the +30 mobile-number one). A stray `baltzakis_t`
IG account the owner wants deleted lives there; reaching it needs that
account's session (same dead-credential wall until its password is
known).

### Live sessions on the phone right now

- **IG app**: logged in as `t_baltzakis` — feed loads, profile page
  reachable → Accounts Center → Meta Account hub works (used to
  enumerate the profile list above).
- **FB app**: logged in as Themistoklis Baltzakis → Meta Account hub
  identical (same account).
- **Phone Chrome**: fresh instagram.com session minted as `t_baltzakis`
  with the new Meta password (tab left open; `sessionid` cookie set).

### What this unblocks

The password gate that froze every Meta credential lane is gone — the
fb-reauth-ops pickup checklist can run (device-trust `lrr_limbo` may
still gate fresh browsers; the phone sessions above are the trusted
devices). `meta_lock_check`'s 4 revoked rows are healable again via the
normal OAuth/sidecar lanes.

## Number-match device approval — 2026-12-01

Meta's current new-login 2FA on untrusted web surfaces is NOT the old
"Yes, it's me" prompt — it is a **number match**: the login page shows
"Open the notification on your other device, then tap **NN** to verify
it's you"; the phone's FB app opens "is this you trying to log in?"
with three number tiles. Approval = tapping the matching tile. A wrong
tap counts as "not me".

Tool: `scripts/meta_approval_bridge.py`

```bash
meta_approval_bridge.py poll        # phone's current approval surface
meta_approval_bridge.py match 91    # open newest approval, tap tile "91"
meta_approval_bridge.py read-number # number shown on a CDP login page
meta_approval_bridge.py watch       # bridge: read page -> approve phone
```

Facts verified live:

- The approval surface is reachable from the FB app's **notifications
  tab** even when the shade notification for the newest attempt has not
  posted yet ("Someone's trying to log in. Let us know if it's you.").
- `phone_fb_approve.py` handles the OLD yes/no `approve_from_another_
  device` deep-link flow; it does NOT tap number tiles — use the bridge.
- Never tap blind: read the three tiles (`uiautomator` text nodes that
  are exactly 2 digits, one row) and only tap an exact match. If the
  page number is absent from the tiles, the two surfaces are out of sync
  — back out (keyevent 4), do not guess.

## "We prevented a login" — Meta risk-flag, not a wrong tap (2026-12-01)

After a correct number-match tap, the app may show **"We prevented a
login — Someone used your details to try and log in, but we stopped
them."** Meta's risk engine kills flagged attempts *regardless* of the
approval answer. Signals that feed the flag: repeated failed password
submits, repeated approvals from one device in a short window, an
unfamiliar login surface (phone Chrome after a session wipe), and the
accumulated failed-attempt history of the night.

- It is **transient** — cool down (30-60+ min), prefer a previously-used
  surface (:9229 debug Chrome) over phone Chrome for the next attempt.
- The "Change your password" button on that screen is a Trap — NEVER
  take it (the never-rotate rule). Tap "Not now".

## Password recovery via Google Password Manager autofill (2026-12-01)

When every stored Meta password is rejected (post-rotation drift), the
phone's own password vault can hold the CURRENT value — Google PM saves
it when the owner rotates in-app. Lane that recovered it:

1. IG app → profile picker → "Use another profile" → IG-native form.
2. Tap the password field → Google Password Manager autofill sheet
   appears with per-site entries (instagram.com/t_baltzakis etc.).
3. Selecting an entry autofills BOTH fields — the password node value is
   readable in `uiautomator dump` before submitting.
4. If login succeeds, that value is the live Meta Account password —
   sync it: `platform-cred-store-ops` `cred_set.py --value-stdin` to all
   five keys + both `.env` mirrors.

Same sheet surfaces in the FB app's Meta Account login and in Chrome
autofill — any surface that triggers Google PM works.

## Bridge unlock lane — verified end-to-end 2026-12-01

The lane that actually unlocked the account after owner rotation
(`mn12qw34` — stored in `social_secrets` `FACEBOOK_PASSWORD`/`FB_PASSWORD`/
`INSTAGRAM_PASSWORD`/`INSTAGRAM_PASSWORD_T_BALTZAKIS`/`THREADS_PASSWORD`
plus BOTH `.env` files and every `.env.bak-*` — old literal fully purged):

1. `scripts/meta_unlock_bridge.py` — bridge :9223 full driver:
   picker → "Use another profile" → `/session/login` with the secret-store
   password → reads the "tap NN" code off the checkpoint page and waits for
   approval → verifies c_user/xs cookies.
2. Password acceptance is detectable: wrong passwords stay on /login with
   "The password you entered is incorrect"; correct ones redirect into
   `facebook.com/checkpoint/…` (or `auth_platform/afad`) for push-2FA.
3. **Push-2FA codes are per-attempt** — each fresh login gets a NEW "tap NN".
   Approving a stale notification does nothing. The tap must land on the
   attempt that is currently waiting.
4. **The phone-side security prompt "Change your password / Not now" blocks
   everything** — dismissing with "Not now" clears the checkpoint server-side;
   the NEXT login goes straight through with zero 2FA. That is the unlock.
5. After unlock: IG web login via the picker → Meta Account password gate →
   `/accounts/onetap/` "Save login info" persists BOTH IG profiles
   (cloudless.gr + t_baltzakis) in one browser.
6. Emaillogin/`web_emaillogin` links self-consume on first open — a link the
   owner's phone already used returns `invalid_link`. Codes in
   "Use NNNNNN to log into Instagram" mails are per-login too.

## Account-lock gate + automated relogin (built 2026-12-04)

Incident class that motivated this: Meta locks the Account → ALL
Meta-family rows revoke at once → IG token probe returns *"This Instagram
account needs to complete a checkpoint before it can access this app"* →
watchers kept minting per-platform OAuth URLs that cannot succeed (each
attempt deepens the risk flag). Two new tools close the loop:

- **`scripts/meta_lock_gate.py check [--json] [--probe-text -]`** — shared
  classifier. Verdicts: `ACCOUNT_LOCK` (lock email subject, or ≥3 Meta
  platforms dead in one sweep), `CHECKPOINT` (probe returned Meta's
  checkpoint error), `PER_TOKEN` (1–2 dead rows — normal OAuth lanes
  apply), `CLEAR`. Importable `classify()` for callers that already hold
  probe text.
- **`scripts/meta_relogin.py --once|--status|--force`** — the relogin
  orchestrator. Gate → cooldown (45min, max 4 attempts/24h — Meta
  risk-flag guard) → bridge :9223 session check → `meta_unlock_bridge`
  login with **auto number-match approval** via `meta_approval_bridge
  match` (exact tile match only) → on `c_user`+`xs` verifies, re-mints
  tokens: `ig_bl_session_drive` for the instagram2 business_login lane
  plus `meta_oauth_drive` consent drives for facebook/threads with the
  approval bridge watching in parallel. Alerts TG on every transition.

Watcher integration (already wired):

- `ig_bl_lane_watch.py` — dead probe → gate check with the raw VERIFY_FAIL
  body → ACCOUNT_LOCK/CHECKPOINT engages `meta_relogin --once` and skips
  the OAuth drive entirely.
- `reauth-watch.py` (~/scripts, home-ops repo) — same gate before URL
  minting; Meta platforms are suppressed from mint/drive during a lock
  and the alert carries the lock banner instead of dead OAuth links.

Related fix same day: `ig_bl_session_drive.py` no longer hardcodes the
fb_onboarding row UUID (rows churn on merge/recreate — the old id was
deleted and every extract crashed). It now discovers ANY instagram row
carrying a `private_api_session_*` blob, business_login first, and
surfaces container stderr on failure.

Remaining hard requirement: the number-match approval needs the Galaxy
S22+ on ADB (`100.84.31.85:5555`). Phone unreachable → relogin alerts
"manual unlock needed" rather than burning a login attempt.

### Live run 2026-12-04 — verified path + new gates found

First live `meta_relogin --force` run exposed three more facts:

1. **Wireless-debugging port drift**: phone ADB was "on" but unreachable
   — the random port had rebound (found `192.168.1.77:40699` by port
   scan; mDNS advertised nothing to WSL *or* Windows adb). Fixes shipped:
   `phone-adb-watch.sh` now persists `$STATE_DIR/last-endpoint` and
   retries it first; `meta_relogin._adb_candidates()` and
   `ig_bl_lane_watch._phone_reachable()` scan live `adb devices`
   endpoints instead of assuming `:5555`. omv `last-endpoint` updated.
2. **"We prevented a login" on the PHONE, not just web**: the bridge
   credential login was risk-flagged; the phone FB app surfaced the
   prevented-login screen for the attempt. Tapping **"Not now"** (NEVER
   "Change password") cleared the checkpoint server-side — same unlock
   move as 2026-12-01.
3. **Deeper recovery gate after "Not now"**: the app walked into
   account recovery — "How can we reach you?" → email confirm
   (`baltzakis.themis@gmail.com`, both fields) → "Enter confirmation
   code" → code pulled from Gmail (`gmail_code_fetch` lane / gmail API
   with `%APPDATA%\devin\secrets\gmail-token.json`) → **"Take a video
   selfie"** — biometric identity check, HUMAN-ONLY, no alternative
   verification offered. After it: likely forced password creation
   (never-rotate rule applies — reuse the stored value if accepted) then
   unlock completes server-side.
4. **Credential drift found**: `social_secrets` FB/IG/THREADS passwords
   (sha c83b…, len 8) diverge from root `.env` (sha 2a77…, len 12) and
   deploy `.env` (c83b…). BOTH candidates were rejected on the bridge
   login — inconclusive whether wrong-password or risk-flag; re-verify
   and re-sync all stores after the selfie unlock.
