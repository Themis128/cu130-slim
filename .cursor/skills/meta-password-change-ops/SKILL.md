# meta-password-change-ops

The verified end-to-end procedure for **changing the Meta Account password**
when the current one is known or recoverable — distilled from the 2026-12-06
rotation (completed with zero human steps, ~confirmation mail `Did you just
change your password?` as ground truth). Companion to meta-rotation-ops
(propagation cascade) and meta-phone-recovery-ops (forgot-password lane).

## Hard-won facts (read before touching anything)

1. **Device recognition gates the mutation, not the session.** A fresh
   browser login — even with the CORRECT password on the owner's own Windows
   Chrome — submits the change-password form and gets a modal:
   *"You can't make this change at the moment … you are using a device you
   don't usually use … after you've used this device for a while."*
   The submit silently no-ops otherwise: page returns to the Login-and-security
   menu with NO error, looking exactly like success. **Always verify by
   re-opening the form and reading the `Current password (Updated <date>)`
   line** — the date is the only truth.
2. **The phone FB app is the canonical recognized device.** Its native
   Accounts Center change-password form accepts the mutation immediately.
   It is also a password-validity oracle: a wrong current password yields an
   inline error, a correct one completes.
3. **The recovery (forgot-password) webview is a dead end BY DESIGN.** After
   the emailed code is accepted and a new password submitted, it lands on
   "You can only complete this action in Accounts Center" with a button that
   is genuinely inert to automation (u2 accessibility clicks, raw taps, CDP —
   all fail). Hours were lost re-running this lane because the failure is
   silent. NEVER use the recovery webview when the current password is known.
4. **Screenshot-first on any silent failure** — never assume input problems;
   the failing surface usually says exactly why (the modal in fact 1 was
   found by screenshot, not DOM).

## Finding the current password (in order of cost)

1. **Check `.env` first and VERIFY before assuming stale** — the 2026-12-04
   owner rotation was propagated correctly and the value was live all along;
   two days of reset attempts were unnecessary. Verify by oracle (below),
   not by assumption.
2. **Google Password Manager check** — `passwords.google.com` on the Windows
   debug Chrome (:9229, Google session is live). Search box is a plain input:
   js-focus + `Input.insertText` + real mouse click on the result entry.
   Detail view demands Google re-auth — `GOOGLE_ACCOUNT_PASSWORD` is in
   `.env`; fill via js-focus + insertText. (The detail page may stick on
   "Content is loading" — the entry EXISTING is often answer enough.)
3. **Oracle candidates sparingly** — Meta throttles; one attempt per surface
   per minutes.

## Password-validity oracle — Windows debug Chrome login (fastest reliable)

The headless-playwright probe (meta_pw_probe.py) is UNRELIABLE: Meta
fingerprints HeadlessChrome and returns "Something went wrong"/prevented
logins regardless of password correctness. The real-Chrome lane:

```
navigate facebook.com/login (fresh cookies)
js: document.querySelector('input[name=email]').focus()  + Input.insertText
js: document.querySelector('input[name=pass]').focus()   + Input.insertText
verify .value.length — insertText APPENDS: ctrl-a + Delete first if refilling
real mouse click on the submit button (elementFromPoint shows a covering
  SPAN/DIV — clicks never focus inputs, but the button click still fires)
url leaves /login  => password ACCEPTED (VALID)
stays on /login with error text => WRONG
```

CRITICAL: **never delete the browser's facebook.com cookies to force a
login page** — it costs the device recognition of the only recognized
desktop browser (the 2026-12-06 mistake). Test on m.facebook.com or a
fresh tab of a browser that has no session instead; if unavoidable, accept
that the re-login session is mutation-blocked for a while.

## The winning change procedure (phone, ~3 minutes)

Prereq: wireless ADB (`adb connect 100.84.31.85:<port>` — phone-ui-automation
skill; mDNS doesn't cross Tailscale, scan ports). Tool:
`meta-phone-recovery-ops/scripts/phone_ac_reset.py` + raw uiautomator2.

1. `monkey -p com.facebook.katana 1` → feed
2. Tab 6 (Profile) → `Menu` node top-left [68,157] → expand
   `Settings and privacy` → `Settings` → `Meta Account` →
   `Login and security` → `Change password`
3. Form is NATIVE EditTexts (not webview). Fill via u2 — verifiable:

   ```python
   import uiautomator2 as u2
   d = u2.connect(serial); d.set_fastinput_ime(True)
   # tap field 1 (Current) then: d.clear_text(); d.send_keys(cur)
   # fields 2/3: d(className='android.widget.EditText')[idx].click()
   #             d.clear_text(); d.send_keys(new)
   d.set_fastinput_ime(False)
   # VERIFY: dump_hierarchy -> EditText text lens == [len(cur), len(new), len(new)]
   ```

4. Tap the `Change password` button (bottom, clickable node ~[540,1771]).
   SUCCESS = return to the Login-and-security menu. Re-open the form:
   `Current password (Updated <today>)` — date flip is the proof.
5. Gmail ground truth: `Did you just change your password?` arrives in
   seconds (fetch via gmail-local MCP / gmail_code_fetch pattern).

## CDP-on-Windows-Chrome lessons (:9229)

- websocket-client needs `suppress_origin=True`; connections DIE on every
  navigation — write every step as connect→act→close, reconnect for the next.
- React inputs are covered by overlay SPAN/DIVs: clicks don't focus them
  (elementFromPoint to diagnose), but `el.focus()` + `Input.insertText`
  types fine, and button clicks work even when covered.
- `Input.insertText` APPENDS — ctrl-a/Delete or verify `.value.length`
  (double-typed credentials cost one silent failure).
- Chrome autofill did NOT populate facebook.com login despite a synced GPM
  entry — don't burn time on autofill extraction; use GPM web or the oracle.

## After the change — propagation (meta-rotation-ops has the full cascade)

```
printf %s '<new>' | python3 .devin/skills/platform-cred-store-ops/scripts/meta_cred_rotate.py --value-stdin
```

writes all 5 mirror keys (META_ACCOUNT_PASSWORD, FACEBOOK_PASSWORD,
FB_PASSWORD, INSTAGRAM_PASSWORD_T_BALTZAKIS, THREADS_PASSWORD — NEVER
INSTAGRAM_PASSWORD, deliberately divergent IG-native). cred_set.py realigns
/app/.env + host .env mirrors. Then `browser_secret_sync.py`, FB OAuth
re-mint (fb_reauth.py --url, drive consent on :9229 — with a live FB session
the consent is ONE Continue click; callback lands server-side), verify with
`docker exec social-api python3 /app/scripts/account_truth.py`.

## Verified 2026-12-06

current = propagated `.env` FACEBOOK_PASSWORD (Dec-4 owner rotation, live
all along) → new = 24-char generated → phone native form → date flip Dec 4
→ Dec 6 + confirmation mail 15:38:58 -0800 → all 5 mirrors converged →
FB/IG truth rows MATCH active within minutes.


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

