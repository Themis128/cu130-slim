---
name: meta-account-ops
description: Meta Account management for SocialAuto — the unified Gmail Meta Account (baltzakis.themis@gmail.com) that owns IG t_baltzakis + cloudless.gr, Threads cloudless.gr + t_baltzakis, and FB personal. Covers profile inventory via ADB, bridge IG login drives (the mouse-click trick), "Was this you?" approval surfaces, the never-rotate password rule, and the now-deleted second phone-number Meta Account that held the stray baltzakis_t profile (deletion flow in meta-profile-deletion-ops). Use for Meta Account inventory/logins/approvals, IG profile management, or credential questions about the shared Meta password.
---

# meta-account-ops — unified Meta Account management

## Ground truth (verified 2026-11-30 via FB app → Meta Account → Manage account)

The Gmail Meta Account (`baltzakis.themis@gmail.com`) holds exactly 6
profiles:

| Platform | Profile |
|---|---|
| Instagram | `t_baltzakis` |
| Instagram | `cloudless.gr` |
| Threads | `cloudless.gr` |
| Threads | `t_baltzakis` |
| Facebook | `Themistoklis Baltzakis` |
| AI/devices | `Model API` |

**`baltzakis_t` is NOT in this account** — the stray IG profile lived in
a second Meta Account (the +30 697 777 7838 phone-number one, where the
Samsung Pass passkey is registered). **DELETED 2026-11-30**: both the IG
and Threads `baltzakis_t` profiles plus the entire second Meta Account
are scheduled for permanent deletion (30-day window, cancels if logged
into before Dec 30, 2026). Flow + the throwaway password now on that
account: `meta-profile-deletion-ops` SKILL.md.

## Personal IG stays private (owner directive 2026-12-09)

- `t_baltzakis` (IG + Threads) is the owner's **personal** profile —
  it stays private and must never appear on any business-facing surface:
  no App Review demos/screencasts/instructions, no publish or engagement
  automation, no account-connect, no reviewer/test material.
- The only business-facing identity is `cloudless.gr` (business
  portfolio `1558125105019725`, IG `@cloudless.gr`).

## The one password rule

- The **Meta Account password** is a single owner-set credential for
  every profile above — FB, both IGs, both Threads.
- **NEVER ROTATE (owner directive, permanent)** — no agent may change,
  reset, or regenerate it. We only store/mirror: `social_secrets`
  (`META_ACCOUNT_PASSWORD`, `FACEBOOK_PASSWORD`, `FB_PASSWORD`,
  `INSTAGRAM_PASSWORD_T_BALTZAKIS`, `THREADS_PASSWORD` — all `enc:v1:`)
  → mirrors at `.env` + `deploy/socialauto-standalone/.env`.
- The IG-NATIVE login credential is DIFFERENT — a native form rejecting
  the Meta password is expected, not evidence of a wrong value.
  `INSTAGRAM_PASSWORD` left the shared set 2026-12-04: it is
  cloudless.gr's IG-native credential (`zx12as…`), not a Meta mirror.
- After every owner-initiated change: follow `meta-rotation-ops`
  (propagate → verify → purge stale copies). Old values were purged from
  all `.env.bak-*` + docs on 2026-11-30.
- One-command propagation:
  `platform-cred-store-ops/scripts/meta_cred_rotate.py` writes the new
  value to all five Meta mirrors canonically (never `INSTAGRAM_PASSWORD`).

## Live sessions (2026-11-30)

- **IG app on S22+**: `t_baltzakis` — feed live, Accounts Center reachable
- **FB app on S22+**: Themistoklis Baltzakis — Meta Account hub live
- **Phone Chrome**: fresh instagram.com session as `t_baltzakis`
  (minted with the new password — proves it works)
- **Bridge profile** (:9223): IG picker shows `t_baltzakis` saved
- **FB sidecar** (:9226): FB picker shows Themistoklis Baltzakis

## Tool — `scripts/meta_account.py`

```bash
# Meta Account profile inventory via phone ADB (IG app drive)
python3 meta_account.py --device <serial> profiles

# Shared bridge (:9223) current IG session/page
python3 meta_account.py bridge-status

# facebook-browser-sidecar (:9226) current page (Meta Account gate)
python3 meta_account.py fb-sidecar-status

# Scan both for a pending "Was this you?" / approval gate
python3 meta_account.py approve-scan

# Drive a full IG login on the bridge for a profile:
python3 meta_account.py bridge-login cloudless.gr
```

`bridge-login` uses `INSTAGRAM_PASSWORD` from `.env` (never printed),
then reports the post-submit page so the gate is visible.

## Drive notes (verified live)

- **Bridge profile picker resists clicks**: `/session/click` reports OK
  and JS `.click()` fires — but the Bloks picker does NOT advance. The
  working input is `/session/mouse-click` at the element's rect center
  (compute it via `/session/evaluate` `getBoundingClientRect`). One
  mouse-click on "Use another profile" → credential form renders
  (`input[name=email]` + `input[name=pass]`).
- **"Was this you?" approvals go to device-named surfaces**: a pending
  login that says "We sent a notification to your Linux" means a
  container browser (bridge/sidecars report as Linux) with a live Meta
  session received the alert. Approve from THAT surface or from the
  phone FB/IG app (same Meta Account) — the notified device gets it
  first.
- **IG profile deletion path** (when reachable): IG app → Settings →
  Accounts Center → Personal details → Account ownership and control →
  Deactivation or deletion → pick profile. Permanent, irreversible —
  always verify the handle on-screen before confirming.
- **Meta Account hub ADB path** (IG app): profile → `Options`
  (content-desc) → `Meta Account` row → `Manage account` → scroll;
  profile names appear as `Manage <name>, Manage` content-descs.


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

