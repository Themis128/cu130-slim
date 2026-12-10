# fb_onboarding / unified_login PPA — healed 2026-12-10

Row: `instagram/cloudless.gr` [4f8be548] login_type=unified_login, IG `17841436821573754`.

## Outcome
Publish lane OK — `ig_lane_doctor.py publish-probe 4f8be548` creates a media
container; `connected_instagram_account` on the real Page `116436681562585`
(cloudless.gr, 8 followers) = `17841436821573754`.

## Working phone drive (Galaxy S22+ ADB)
1. Switch IG to **cloudless.gr** (profile-tab → header username → account row).
2. Edit profile → scroll → Public business information → **Facebook** row.
   Disconnect once if it shows a linked Page (commit makes it read "Connect").
3. Connect or create → Continue → "Connect to Facebook" → **Login to Facebook**
   opens an m.facebook.com Edge CustomTab (NOT FB-app SSO).
4. Profile picker "Continue as Themistoklis" → password-only form → type
   `META_ACCOUNT_PASSWORD` (secret store, 24 chars plaintext — NOT the 9-char
   `META_PASSWORD` decoy) → "Log in".
5. "Check your notifications on another device" — `fb-phone-login-watch` cron
   auto-approves within ~60s; just wait (FB app shows "You approved a login" → Finish).
6. Page picker: select the **cloudless.gr** radio, tap big Connect.
   **The commit does not navigate** — verify via `publish-probe`, never the UI.

## Gotchas
- `adb shell input text` drops chars on long secrets; write base64 to
  `/data/local/tmp/.x` then `input text "$(cat /data/local/tmp/.x | base64 -d)"`.
- `SecretStore().get()` is **async** — await it; `.list_keys()` too.
- Screenshot→tap scale on the S22+ is ×1.4917 (1080px real / 724px sent).
- LinkedIn engagement crons steal foreground mid-drive — check `mCurrentFocus`
  before each tap batch; `am force-stop com.linkedin.android` first.
- Secret store also holds `INSTAGRAM_USERNAME/PASSWORD/TOTP_SECRET` (cloudless.gr
  defaults) — the IG-app web login is automatable if needed.

## lane-doctor probe bug (fixed)
`_fb_page_link_state` resolves `/me` on the row token → here that's the
Business **system user** "Cloudless System User" (122105782725570278), not a
Page — `connected_instagram_account` errors (#100 nonexisting field) and got
flattened to "unlinked"/BROKEN, a false PPA diagnosis. Patched to fall back to
`/{id}/assigned_instagram_accounts` (system users expose that edge; it lists
`17841436821573754`). Repo + container copies patched — doctor now says
`linked-ok`.
