---
name: meta-phone-recovery-ops
description: >-
  Drive the Meta Accounts Center password-recovery lane on the owner's
  Galaxy S22+ over ADB — the phone's logged-in FB/IG apps make it a
  recognized device, which is the ONLY surface Meta allows the
  email-code "Forgot password" flow on (fresh browsers/PWAs hit the
  can't-match-device wall). Includes the ADB UI driver
  (phone_ac_reset.py) and the Gmail code bridge (meta_mail_code.sh).
  Use when the stored Meta password is stale/unknown, when Meta
  recovery demands a recognized device, or when re-establishing
  password truth after a lock — feeds meta_cred_rotate.py propagation.
---

# meta-phone-recovery-ops — phone-side Meta password recovery

## Why the phone lane

Meta's recovery (`Forgot password?` / `No longer have access to
these?`) only offers the **send-a-code-to-email** option on devices
that have logged into the account before. Verified 2026-12-04:

- FB PWA on Windows (never-completed login) → "use a device you've used
  before … it's not safe to go any further" (lrr_limbo wall). Dead end.
- The Galaxy S22+ FB/IG apps are still logged in → recognized → the
  Accounts Center "Forgot password?" lane sends a code to
  `baltzakis.themis@gmail.com`, which this skill reads back via Gmail.

## Tools

### `scripts/phone_ac_reset.py` — ADB UI stepper

Raw `adb uiautomator dump` + `input` taps; `uiautomator2` fastinput for
typing when available (handles passwords/special chars reliably;
`input text` fallback mangles them).

```bash
P=.devin/skills/meta-phone-recovery-ops/scripts/phone_ac_reset.py
python3 $P state                  # foreground app + first nodes
python3 $P texts --with-bounds    # what's on screen
python3 $P tap-text "Settings"    # tap node containing text (case-insensitive)
python3 $P tap-idx "Continue" 0   # n-th match when labels repeat
python3 $P type 'NewP@ssw0rd'     # into the focused field
python3 $P wait-text "Choose" 30  # poll-until-screen
python3 $P shot /tmp/phone.png    # screencap (works while screen is on)
python3 $P swipe-up / back / key KEYCODE_ENTER
```

Device: auto-picks the Tailscale `100.x` wireless-ADB serial
(`$ADB_SERIAL` override). No console popups — plain adb.

### `scripts/meta_mail_code.sh` — Gmail code bridge

Stages `mail-code-fetch/scripts/gmail_code_fetch.py` to the Windows
host (OAuth token lives in `%APPDATA%\devin\secrets`) and polls the
Meta code senders in turn:

```bash
bash .devin/skills/meta-phone-recovery-ops/scripts/meta_mail_code.sh \
  --timeout 180 --exclude 911250
# -> prints e.g. 483920, or NONE
```

Senders covered: `security@/notification@/noreply@facebookmail.com`,
`security@/no-reply@mail.instagram.com`, `accounts@meta.com`, plus
domain fallbacks. `--exclude` skips stale codes you've already burned.

## The recovery recipe (verified path layout, drive step-by-step)

1. `adb -s $DEV shell am start com.facebook.katana` (or
   `phone_ac_reset.py`-adjacent `phone_app_start` via the phone MCP).
2. ☰ Menu (top-right) → **Settings & privacy** → **Settings** →
   **Meta Accounts Center** → **Password and security** →
   **Change password** → pick the profile.
3. On the current-password screen tap **"Forgot password?"** —
   do NOT guess into the field (throttling + the stored value is
   already proven stale).
4. Choose **email** → code lands in Gmail → `meta_mail_code.sh`.
5. Enter code → set the NEW password → complete.
6. If a "Change your password / Not now" checkpoint appears on the
   phone afterwards, **Not now** clears it server-side
   (meta-web-auth-ops, verified 2026-12-01).

Each screen: `texts` → `tap-text` → `wait-text` next screen's anchor.
When a label repeats (multiple "Continue"s), `node` to list bounds and
`tap-idx` the right one. On any unexpected screen, `shot` and read it.

## After the reset — propagation (non-optional)

```bash
python3 .devin/skills/platform-cred-store-ops/scripts/meta_cred_rotate.py \
  --password '<new>'
```

Writes all five Meta mirror keys (FACEBOOK_PASSWORD, FB_PASSWORD,
INSTAGRAM_PASSWORD_T_BALTZAKIS, THREADS_PASSWORD,
META_ACCOUNT_PASSWORD) in `social_secrets` + both `.env` files.
**Never** touches `INSTAGRAM_PASSWORD` (IG-native cloudless.gr cred —
see meta-account-ops dual-credential split). Then
`browser_secret_sync.py` for the browser CSV import. NEVER ROTATE:
agents propagate/verify, only the owner picks the value.

## Watch-outs

- One code request at a time; each new request may invalidate the
  previous email's code — always `--exclude` codes already tried.
- Tap-NN push approvals are per-attempt: read the CURRENT number on
  screen, stale approvals no-op.
- `input text` can't type `&<>'"` reliably — `type` prefers
  uiautomator2 fastinput for that reason.
- The recovery lane may set a cooldown between attempts; if screens
  stop offering "Forgot password?", stop and escalate to the owner —
  don't hammer.
- WhatsApp Desktop/PWA is unrelated to this lane (phone Linked-devices
  QR, not the Meta password) — see win-meta-pwa-ops.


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

