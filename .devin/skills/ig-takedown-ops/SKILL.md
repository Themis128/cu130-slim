# ig-takedown-ops — delete Instagram organic posts programmatically

IG Graph API gained `DELETE /{ig-media-id}` on 2025-12-03 (changelog)
— it deletes organic posts/reels/stories/carousels but requires the
`instagram_manage_contents` permission granted via **Facebook Login**
(Instagram-Login `business_login` tokens can't use it). `ig_delete.py`
tries that fast lane first; until a token carries the scope it falls
through to the browser+instagrapi chain below (the old universal path): When a bad post must come down (garbled media,
wrong account, policy fix), the working path is:

1. `POST /session/start {"platform":"instagram"}` on `browser-novnc:9223`
   — opens the IG login page (kill whichever platform holds the shared
   session first via `/session/stop`).
2. The bridge remembers the `cloudless.gr` profile — a single
   `role=button` ancestor click on the profile span logs in
   (no credential form needed).
3. IG then challenges with **WhatsApp 2FA** (+**********38) — the code
   lands in **WhatsApp Business** (`com.whatsapp.w4b`, not
   `com.whatsapp`) on the Galaxy S22+. Read it via ADB `uiautomator
   dump` regex `([0-9]{6}) is your Instagram login code` — newest = last.
4. Enter the code: the text input + the `Continue` control is a
   `div[role=button]`, NOT a `button` — query both.
5. `/session/cookies` → fresh `sessionid` → `instagrapi
   login_by_sessionid` → `media_delete(pk)`. `MediaNotFound` = already
   deleted on-platform (verify, don't retry).

After a platform-side delete, force-remove the stale local row
(`post_targets` then `posts`) — the API delete route 502s because the
external delete "fails" on an already-deleted post.

Tool: `scripts/ig_delete.py <media_pk> [--row <post_uuid>]` — runs the
whole chain (session → profile login → ADB 2FA → delete → optional row
cleanup). Run via `docker exec -i social-api python ...` (needs httpx +
instagrapi); `adb` must reach the phone from the WSL host.

**Real incident 2026-11-03**: post `18189629230413062` — all API paths
exhausted (Graph no-delete, instagrapi `publickeys` bug kills password
login, stored sessionid expired, CDP real-Chrome blocked by dead WSL
interop). This flow worked end-to-end.

## Caption edits (`scripts/ig_edit.py`)

IG Graph API **cannot edit organic captions either** —
`POST /{ig-media-id}?caption=` returns 400 "(#3) Unknown method" (verified
2026-11-22). Options ranked:

1. `instagrapi media_edit(pk, caption)` — works when a valid private-API
   session exists. Gotchas: `login_by_sessionid` with a **web-extracted**
   sessionid gets 403 `login_required` on `i.instagram.com` (web cookies
   don't authorize the mobile surface); password login can die with
   `ClientNeedsUpgradeError` when the bundled app version goes stale.
2. Bridge web UI edit: post ⋯ "More options" → dialog "Edit" → the
   caption field is `div[role=dialog] [contenteditable="true"]` (Lexical,
   NOT a textarea). `/session/fill` on it is the lane that fires trusted
   input; `execCommand('insertText')`/innerText writes are ignored by
   Lexical's model (counter stays 0/2200, Done saves nothing).
3. `/session/extract` POST — forces cookie extraction and flips a
   "waiting" session to done, bypassing the `/session/cookies` state gate.
   Use when the session is logged in but stuck in `waiting`.
4. Last resort: delete + repost (dedup guards by media_id — needs a new
   media asset; loses permalink + engagement).

Fresh-bridge gotcha (2026-11-22): after a container restart the bridge
profile loses the remembered `cloudless.gr` login AND the login form may
not render inputs — verify `[name=email]`/`[name=pass]` exist before
driving, and expect the stored `INSTAGRAM_PASSWORD` to be stale; the
forgot-password + user-supplied code lane is the fallback.

## Bridge web delete — ig_web_delete.py (2026-12-01)

`scripts/ig_web_delete.py <shortcode>` deletes through the IG web UI on the
shared bridge: post → header '...' → Delete → confirm. Fiber-invoke first,
real mouse-click fallback. Requires an active session AS THE POST OWNER —
non-owner sessions only see Report/Unfollow. Switch owner first with
`ig-account-switch-ops/scripts/ig_web_switch_bridge.py --to cloudless.gr`.
`--probe` dumps the menu without deleting.
