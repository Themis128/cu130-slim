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
