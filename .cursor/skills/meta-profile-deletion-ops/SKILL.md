---
name: meta-profile-deletion-ops
description: Permanently delete an Instagram or Threads profile via the Meta Accounts Center "Deactivation or deletion" flow, driven over CDP. Covers the second-Meta-Account trap (the profile's password is that account's, NOT the Gmail Meta Account's), the Forgot-password reset lane when that password is unknown, the deletion-cancellation hazard (logging into the surface you deleted restores it), and the whole-account wipe when the last profile goes. Use for "delete this IG/Threads profile/account", stray/duplicate profile cleanup, or Meta Account deletion. Tool: scripts/meta_delete_drive.py.
---

# meta-profile-deletion-ops — Accounts Center profile deletion over CDP

Verified end-to-end **2026-11-30**: deleted `baltzakis_t` Instagram
profile AND Threads profile + the entire second (phone-number) Meta
Account that held them — all on the debug Chrome `:9229`.

## The flow (identical on every accountscenter host)

```
https://accountscenter.<platform>.com/manage/deletion_and_deactivation/
  → click the profile row                (expands its section)
  → "Delete profile" radio  + Continue   (radio needs el.click, NOT mouse)
  → "Before you delete" reason picker    (e.g. "Created another profile")
  → "Another profile on X" interstitial  + Continue
  → "Review the following information"   + Continue
  → password gate                        (Meta Account password)
  → "Confirm permanent deletion"         + Delete profile / Delete
```

- Result: profile "Scheduled for deletion" — 30-day cancellation window,
  then permanent. Confirmation email arrives ("Your Instagram profile is
  scheduled for deletion in 30 days").
- **Last profile standing deletes the whole Meta Account.** When we
  deleted the Threads profile (the only remaining one after the IG
  deletion), the confirmation read "Since this is the only profile in
  this Meta Account, this Meta Account will be automatically deleted."
- Immediate signatures of success: session torn down → bounced to the
  logged-out login picker, and the deleted profile disappears from the
  saved-profile list.

## Scripted drive

```bash
python3 .devin/skills/meta-profile-deletion-ops/scripts/meta_delete_drive.py \
    --cdp http://192.168.96.1:9229 \
    --host accountscenter.threads.com \
    --profile baltzakis_t --platform THREADS \
    --password '<meta-account-password>' \
    --execute          # omit for dry-run (stops at final confirm)
```

## The second-Meta-Account trap (the trap that cost us a session)

- A stray profile may live in a **different Meta Account** than the
  Gmail one — `baltzakis_t` lived in the phone-number (+30 697 777 7838)
  Meta Account, NOT `baltzakis.themis@gmail.com`'s.
- The deletion password gate validates the password of **the Meta
  Account holding the profile** — `<redacted-retired-meta-password>` (Gmail Meta Account) gets
  "Current password is incorrect" and that is expected.
- Recovery: the gate's **"Forgot password?"** sends a reset email to the
  account's contact address (which WAS the Gmail we control even for the
  phone-number account). The button needs `el.click()`; mails arrive in
  ~1 min ("Somebody requested a new password for your account").
  Extract the `password/reset/confirm` link from the HTML body
  (gmail-local strips HTML — call the Gmail API `format=full` +
  decode `text/html` parts; token via `gmail_mcp.read_token()`).
  Set ANY throwaway password on that account — it's being deleted anyway.
- Then log back into the surface (threads.com / instagram.com) with
  `profile-name + new-password` and re-run the flow.

## Deletion-cancellation hazard — pick the right host surface

Logging back in cancels a pending deletion **for that surface's
profile**. After deleting the `baltzakis_t` IG profile we logged into
**threads.com** (same Meta Account, different profile) to delete the
Threads one — a Threads login does NOT touch the pending IG deletion.
Do NOT log into instagram.com while an IG deletion is pending.

| To delete… | log in at | login form |
|---|---|---|
| IG profile | instagram.com (or accountscenter.instagram.com) | picker → "Use another profile" → creds |
| Threads profile | threads.com/login → inline credential form | username + Meta-Acct password |

## CDP gotchas (Meta Bloks DOM)

- **ws dies on every navigation** — reconnect + re-query `/json` each step.
- `el.click()` works on radios, Continue, reason rows, and the final
  Delete; `Input.dispatchMouseEvent` is unreliable here (radios ignored
  every real-mouse click; the input center can sit under an overlay div).
- React inputs: native `value` setter + `input`/`change` events.
- Deleted-profile rows show "Scheduled for deletion" — the picker lists
  every profile in the Meta Account, deleted ones included.

## Post-state (2026-11-30)

- `baltzakis_t` IG + Threads + the second Meta Account: **scheduled for
  deletion**, cancels if logged into before **Dec 30, 2026**.
- Throwaway password set on that account: `Del9temp4x` (only relevant if
  a cancellation/inspection is ever needed).
- The Gmail Meta Account (t_baltzakis, cloudless.gr, FB personal) was
  never touched — different account entirely.
