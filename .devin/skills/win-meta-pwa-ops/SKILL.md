---
name: win-meta-pwa-ops
description: >-
  Drive the Windows 11 Meta apps/PWAs (Facebook, Instagram Beta, Threads,
  WhatsApp Desktop) from WSL — launch, screenshot (PrintWindow works under
  occlusion), classify login-wall vs authenticated, blind-fill credential
  login, QR passwordless login, and password-validity probing. Use when the
  Windows Meta apps are logged out after a Meta account lock or password
  rotation, when checking which PWA is on a login wall, or when verifying
  which stored password Meta actually accepts.
---

# win-meta-pwa-ops — Windows Meta app/PWA login driver

## App inventory (this host, `Get-StartApps`)

| App | Kind | AppsFolder AppID | Window title match |
|---|---|---|---|
| Facebook | Chrome PWA (Personal profile) | `FACEBOOK.FACEBOOK_8xx8rvfyw5nnt!App` | `Facebook` |
| Instagram Beta | MS Store webview | `Facebook.InstagramBeta_8xx8rvfyw5nnt!App` | `Instagram` |
| Instagram | Chrome PWA | `Chrome._crx_akpamiohjfjfndmaldlcfphjmp` | `Instagram` |
| Threads | MS Store app | `Instagram.ThreadsanInstagramapp_j6x8nmkwhnr18!App` | `Threads` |
| WhatsApp Desktop | MS Store app | `5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App` | `WhatsApp` |

PWAs run inside the user's **Personal** Chrome profile — they share its
cookie jar, so a facebook.com login anywhere on that profile fixes the
PWA, and IG/Threads can chain "Log in with Facebook" off it.

WhatsApp Desktop is **not** password-based: it links via QR from phone
WhatsApp → Settings → Linked devices. A Meta password change does not
unlink it — check state before assuming it's broken.

## Prereqs

- `uiautomation` + `PIL` on Windows Python312 (already installed; the
  `devin-scripts/` BitLocker/UIA scripts depend on it).
- Stage scripts: `bash .devin/skills/win-meta-pwa-ops/scripts/deploy.sh`
  copies `win_uia.py` to `C:\Users\tbaltzakis\devin-scripts\` (canonical
  in-repo; deployed copy on the host — same convention as other ops
  scripts).
- `source ~/scripts/win-hidden.sh` for `winps`/`wincmd` (no conhost flash —
  required by popup-free-host rule).

## Daily ops

```bash
D=.devin/skills/win-meta-pwa-ops/scripts

# launch + classify
bash $D/pwa_drive.sh launch facebook
bash $D/pwa_drive.sh state  facebook      # => login-wall | authenticated-or-unknown

# screenshot even when occluded/minimized (PrintWindow)
bash $D/pwa_drive.sh shot   facebook /tmp/fb.png
```

`win_uia.py` subcommands (call via `winps -NoProfile -Command 'python
C:\Users\tbaltzakis\devin-scripts\win_uia.py <cmd> ...'`):

- `windows` / `wait-title <substr> [secs]` — enumerate / poll windows
- `shot <substr> <out.png>` — PrintWindow capture (occlusion-proof;
  plain `ImageGrab` screenshots return whatever window is on top)
- `dump <substr> [depth]` — named controls with rects
- `text <substr>` — visible text → state classification input
- `activate <substr>` / `click <x> <y>` / `type <s>` / `key {TAB|ENTER}`

## Password truth — never guess, probe

Before typing any candidate into a login form, verify it. One attempt
max per surface — Meta silently throttles repeat failures and a wrong
password can re-poison an active unlock flow.

```bash
META_PW='candidate' ~/.venv-igreset/bin/python \
  .devin/skills/win-meta-pwa-ops/scripts/meta_pw_probe.py
# verdicts: VALID_SESSION | VALID_GATED (pw correct, checkpoint next)
#           WRONG | AMBIGUOUS
```

Devin-session fast lane (toolbox playwright, no local browser):

```js
// mcp-docker → browser_navigate facebook.com/login, then
// browser_run_code_unsafe: fill input[name=email]+input[name=pass],
// click "Log in", read page.url() + body text — same verdicts.
```

Key history (verified live 2026-12-04):

- `META_ACCOUNT_PASSWORD=<redacted-stale-meta-candidate>` → **WRONG** (store stale after
  owner's same-day re-rotation)
- `INSTAGRAM_PASSWORD=<redacted-ig-native-password>` → **WRONG** as Meta Account password —
  it is cloudless.gr's *IG-native* credential (see meta-account-ops dual-
  credential split; native IG forms wanting it are expected, not a bug)
- `<redacted-retired-meta-password>` → retired pre-2026-11-30 value; Meta's contested-lock
  "current password" fields sometimes validate against it

## Login lanes (in preference order)

1. **QR passwordless (owner hand, 30 s)** — facebook.com/login shows
   "Logged in on your phone? Scan the QR code" + a `XXX-XXX-XXXX` code.
   On the phone: FB app → ☰ menu → QR Code scanner (or camera) → scan
   → Confirm/Allow. Works per-PWA: each app's own login page shows its
   own QR. No password at all — best lane while the store password is
   unverified.
2. **Credential fill** — `pwa_drive.sh login <app>` with a probe-verified
   `META_PW`. Blind-fill: facebook.com/login autofocuses email → type →
   TAB → type password (staged via Windows temp file, never on a command
   line) → ENTER → re-classify.
3. **Emailed links** — "Log in without password" / web_emaillogin links
   (gmail) self-consume once and are per-request — fetch fresh, open in
   the target profile; stale links land on `one_click_login_error`.
4. **"Log in with Facebook" chain** — once FB is logged in on the
   Personal profile, IG PWA + Threads login via FB/IG session without
   any password.


## OAuth consent lane (VERIFIED 2026-12-09 — the canonical mint path)

The Meta PWAs on this host are **Edge** apps (MS Store wrappers) sharing the
**Edge default profile** cookie jar — NOT the CDP debug Chrome (:9229 is a
separate `chrome-debug-profile`; personal sessions do not exist there).
The Threads PWA session was found already logged in as `@cloudless.gr`.

To complete any Meta-platform OAuth consent (threads/instagram/facebook):

1. Mint the authorize URL in social-api (docker cp script + exec — never
   heredoc-through-docker-exec stdin, it mangles).
2. Launch Edge with it: `Start-Process msedge.exe -ArgumentList '--new-window "<url>"'`
   — same profile as the PWA, so the consent screen resolves the correct
   account session with zero credentials.
3. Click `Continue As <account>` via `win_uia.py` (dump → rect center → click).
4. The callback writes the social_accounts row; verify by decrypting with
   `app.core.security.decrypt_token` + a live `graph.threads.net/v1.0/me` call.

Verified end-to-end: cloudless.gr Threads connected (row active, 60-day token,
me-endpoint identity match) in under 3 minutes unattended.

**Hazards:**
- `ctrl+l` does NOT focus an omnibox inside a PWA — typed text lands in the
  post composer (near-leak of the authorize URL into a draft). NEVER type
  URLs into a PWA; launch Edge with the URL instead.
- If a draft accident happens: composer Cancel → "Don't save" discards it.
- The desktop device-based OIDC chain (IG chooser → facebook.com/login/
  device-based/oidc) is a dead lane ("Sorry, something went wrong") — do not
  retry it; this Edge lane replaces it.

## Checkpoint handling

- A `VALID_GATED` probe means password is right — next page is push-2FA
  ("tap NN") or 2FA picker. Push codes are per-attempt: read the CURRENT
  code and have the owner tap that exact number; stale approvals no-op.
  `phone-2fa-ops/scripts/phone_fb_approve.py` (cron) auto-approves
  allowlisted device strings.
- The phone-side "Change your password / Not now" prompt after an unlock
  is the real gate — "Not now" clears it server-side, next login passes
  clean (verified 2026-12-01, see meta-web-auth-ops).
- Meta mass-invalidates sessions on rotation AND during "Unlock your
  Meta Account" locks — all PWAs showing login walls after an incident
  is expected; fix order: phone unlock → password truth → PWA logins.

## After an owner rotation

- Run `platform-cred-store-ops/scripts/meta_cred_rotate.py` — writes the
  new value to all five Meta mirror keys (FACEBOOK_PASSWORD, FB_PASSWORD,
  INSTAGRAM_PASSWORD_T_BALTZAKIS, THREADS_PASSWORD, META_ACCOUNT_PASSWORD)
  — NEVER `INSTAGRAM_PASSWORD` (IG-native, separate).
- Then `browser_secret_sync.py` → regenerate the Chrome/Edge CSV import.
- NEVER ROTATE rule stands: agents store/mirror/verify, only the owner
  sets the value.
