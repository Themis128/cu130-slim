---
name: instagram-lane-ops
description: >
  Diagnose and repair the two Instagram credential lanes in SocialAuto —
  business_login (graph.instagram.com, canonical publish lane) vs
  fb_onboarding (Page-linked token, needs Page Publishing Authorization).
  Covers the Graph #10 "Requires instagram_content_publish" error (which
  means PPA/linkage incomplete, NOT a missing scope), the lane-doctor
  probe tool, target re-pointing, token refresh without password, the
  passwordless email-login-link recovery lane, SMS 2FA via ADB, and the
  duplicate-publish hazard when retrying queue rows.
---

# Instagram lane ops — business_login vs fb_onboarding

One IG profile (@cloudless.gr, ds_user_id `36910035385`) can be reachable
through **two different Meta credential products**, each stored as its own
`social_accounts` row. They are NOT interchangeable — picking the wrong
one is the entire #10 incident class.

## The two lanes

| | `login_type=business_login` | `login_type=fb_onboarding` |
|---|---|---|
| Token | Instagram User access token | Facebook Page token |
| Host | `graph.instagram.com` | `graph.facebook.com` |
| Scopes | `instagram_business_*` | `instagram_*` + `pages_*` |
| Publish dep | none — works standalone | Page↔IG link + **PPA confirmed** |
| Refresh | `GET graph.instagram.com/refresh_access_token` (beat: weekly, **no password**) | FB token lifecycle |
| App | "Cloudless - IG" (`INSTAGRAM2_CLIENT_ID` `1462851805249610`) | FB app `1936126137016578` |
| OAuth | `/api/v1/auth/oauth/instagram2/authorize` → `/callback` | `instagram-onboarding` → facebook callback |

`publishing.py` chooses the client per row via
`meta_data["login_type"] == "business_login"` → `use_business_login_api=True`.
Post-creation auto-select (`app/api/content.py`) **prefers the
`business_login` row** — it is the canonical publish lane.

Current rows (2026-11-22):

- `38ddbd44` business_login — **canonical, proven live** (published
  `instagram.com/p/DgBaCPZilma/`). IGSID `28747382798219804`.
- `d2215106` fb_onboarding — valid token, Page links the right IG, but
  `#10` persists → PPA incomplete. Keep `active` (reads work); never
  publish through it.
- `9eded1e5` fb_onboarding — expired, points at a different IG object;
  cosmetic drift (`UNDERSTATED` in account-truth).

## Error #10 is a linkage state, not a missing permission

```
POST graph.facebook.com/v26.0/{ig-user-id}/media
→ (#10) Requires instagram_content_publish permission to manage the object
```

`debug_token` will show `instagram_content_publish` already granted — the
message lies. Per Meta's Content Publishing doc: *"an Instagram
professional account connected to a Page that requires Page Publishing
Authorization (PPA) cannot be published to until PPA has been completed."*

Diagnostic matrix (all verified live 2026-11-22):

| Probe | Means |
|---|---|
| `debug_token` scope granted + `/{page}?fields=connected_instagram_account` returns the right IGSID + `/{ig}/media` → #10 | **PPA incomplete** — link exists but publish not authorized. "linked-ok ≠ authorized". |
| `connected_instagram_account` empty | Page↔IG link missing entirely |
| `connected_instagram_account` = different IGSID | Token's Page links another IG — wrong object |
| `graph.instagram.com/me` 200 | business_login lane usable |

## Tools

```bash
# Lane doctor — the canonical probe (run in social-api)
docker exec social-api python3 /app/scripts/ig_lane_doctor.py report
docker exec social-api python3 /app/scripts/ig_lane_doctor.py pending
docker exec social-api python3 /app/scripts/ig_lane_doctor.py repoint <acct-id-prefix>
docker exec social-api python3 /app/scripts/ig_lane_doctor.py publish-probe <acct-id-prefix>
```

- `report` — per-row token validity on the correct host + Page↔IG linkage
  + publish-lane verdict.
- `pending` — pending IG post_targets grouped by lane.
- `repoint` — move ALL pending IG targets to an account (the fix used for
  the 5 stranded fb_onboarding targets).
- `publish-probe` — creates a media container and **never publishes it**
  (containers expire server-side). Definitive publish-lane check without
  shipping a post. This is how fb_onboarding's lingering #10 was proven.

Sibling tools: `instagram_tool.py` (host-aware — business_login rows hit
graph.instagram.com), `instagram_reauth.py` (FB-login lane reauth),
`account_truth.py` (db-vs-live drift).

## Fixing a publish-broken lane — decision order

1. **business_login row exists + token refreshable** → done. The weekly
   `refresh_instagram_tokens` beat refreshes `graph.instagram.com` tokens
   with NO password/session needed — this is how `38ddbd44` healed itself
   once the Meta lock lifted. Check `token_expires_at`; a live beat refresh
   flips status back to `active` automatically.
2. **Pending targets stuck on fb_onboarding** → `ig_lane_doctor repoint`
   to the business_login row (or SQL equivalent). No queue-row edits —
   `publish_queue` binds (post_id, social_account_id) at claim time.
3. **fb_onboarding must publish** → complete PPA (below). Until then any
   new reauth via `instagram_reauth.py` produces another #10-broken row —
   the fast path only mints the token, it does not complete the link.

## PPA completion (fb_onboarding publish unblock)

Two paths, both end at "Confirm Your Facebook Page and Instagram
connection":

- **FB web**: facebook.com → switch to the Page → Settings → Linked
  accounts → Instagram row → Review → "Confirm connection". May ask for
  the IG password — the Meta Account password in `INSTAGRAM_PASSWORD`
  (rotated 2026-12-04, see credentials note below) may satisfy it since
  2026 Meta Accounts unify the credential).
- **IG phone app**: profile → Edit profile → Page → "Review your Page and
  Instagram connection" → Confirm. Errored with "Something went wrong"
  during the 2026-11-21 lock window; retry is cheap via ADB.

Verify after: `ig_lane_doctor publish-probe <fb row>` — container create
must succeed, not merely `linked-ok` on the Page edge.

## Recovery ladder for IG login itself

Ranked by prerequisites (use lowest that works):

1. **Passwordless email link** — Meta's "we've made it easy to get back
   on Instagram" mail to `baltzakis.themis@gmail.com` contains
   `instagram.com/_n/web_emaillogin?uid=…&token=…`. Fetch it via
   gmail-local MCP or raw Gmail API
   (`/mnt/c/Users/tbaltzakis/AppData/Roaming/devin/secrets/gmail-token.json`,
   scope gmail.readonly; read `format=full`, decode `text/html` part —
   gmail-local's reader returns `body:""` for HTML-only mails). Open in
   the sidecar → IG session without password.
   **Automated:** `.cursor/skills/ig-business-login-ops/scripts/ig_emaillogin_session.py`
   does fetch → 2FA picker → TOTP → cookie dump + `--inject` into CDP
   Chrome in one run (verified end-to-end 2026-11-22).
2. **Saved-profile picker + SMS 2FA** — instagram.com picker →
   cloudless.gr → "Try another way" → "See more options" → **Text
   message** → code arrives on the Galaxy S22+ SMS inbox within ~10s;
   read it via `adb shell content query --uri content://sms/inbox`
   (`instagram_reauth.py` does this automatically). Instagram reuses the
   same 6-digit code across resends for a while.
3. **TOTP** — `META_TOTP_SECRET_IG` in `.env` (enrolled on @cloudless.gr,
   verified working 2026-11-20 AND 2026-11-22 via emaillogin+TOTP —
   earlier "rotated" read was wrong). Re-enroll via accountscenter →
   password_and_security → two_factor only if it ever truly fails.
4. **WhatsApp 2FA — DEAD LANE** — the phone's WhatsApp is stuck at
   "Verifying your number"; no WA codes ever arrive. Always switch to
   Text message in the method picker.
5. **`INSTAGRAM_PASSWORD`** — updated 2026-11-30 to the owner-rotated
   Meta Account password (verified live on instagram.com web login as
   `t_baltzakis` via phone Chrome CDP). Covers Meta-Account surfaces
   (web login, Accounts Center, OAuth). The IG-NATIVE private-API
   credential (instagrapi) may still differ — if `login.py` rejects it,
   that is the native password, not the Meta Account one; never rotate
   the Meta Account password to chase it (owner directive).

## Sidecar driving gotchas (learned live)

- `/debug/activate` takes **`{"index": N}`** — NOT `urlPart` (silently
  defaults to last page → evals land on the wrong tab).
- `/debug/pages` lists all context pages with `active` flag — re-list
  after every popup; **stale OAuth/OIDC popups hijack tabs** and navigate
  them to facebook.com mid-flow.
- Synthetic `el.click()` selects radios but does NOT submit Meta React
  forms — use `/debug/click` real-mouse events (coordinate clicks) for
  submits. The reauth script encodes this (`_CLICK_POS_JS`).
- `/debug/navigate` on the ACTIVE page only; a flapping sidecar
  (429s/browser restarts) drops all pages — check `/debug/pages` first.
- Meta throttles login attempts (~1/hr soft). `instagram_reauth.py`
  self-throttles via `/tmp/instagram-reauth-state.json` — don't fight it.

## Duplicate-publish hazard

A post can hold targets on BOTH IG rows. When one lane published and the
twin's queue row failed, **do not requeue the failed row** — success
would ship the same post to the same profile twice. Check
`post_targets.platform_url` for a live URL first. (Post `4f822b64`,
2026-11-22: published via business_login while its fb_onboarding twin
failed — left failed on purpose.)

## Config state

`.env`: `INSTAGRAM2_CLIENT_ID=1462851805249610`, `INSTAGRAM2_CLIENT_SECRET`,
`INSTAGRAM2_REDIRECT_URI` (default
`http://localhost:8083/api/v1/auth/oauth/instagram2/callback` — must be
whitelisted in the "Cloudless - IG" app → Instagram product → "API setup
with Instagram login"). The dev-dashboard "Generate access tokens" table
can mint a token for @cloudless.gr directly once an IG web session
exists — but our own `instagram2` authorize URL reaches the same OAuth
consent and stores the row end-to-end.

## 2026-12-04 findings — password-rotation recovery session

- **Token-graft repair pattern**: the `instagram` FB-dialog OAuth consent
  binds the FIRST IG professional object in the Meta Account (was
  t_baltzakis's, `17841463022505300`), NOT necessarily the page-linked
  cloudless.gr one (`17841436821573754`). After minting, verify
  `row.account_id == page.linked_ig` with the lane doctor; if wrong, graft
  the fresh token onto the correct-existing row:
  `update social_accounts … set access_token_enc=(…from new row…),
   status='active' where id=<correct-row>` then revoke the mis-bound row.
  Unique constraint `uq_social_account(team,platform,account_id)` blocks
  repointing by UPDATE — graft tokens, not account_ids.
- **Password paradox RESOLVED**: cloudless.gr has an IG-NATIVE password
  (phone Google Password Manager holds an 8-char entry, distinct from the
  12-char Meta Account password). Meta-Account password works on
  facebook.com but is REJECTED for cloudless.gr on every IG surface,
  including Meta-Account-card gates. The 8-char autofill entry did not
  demonstrably pass either (possibly stale).
- **PPA confirm path (verified live in the IG app)**: profile → Edit
  profile → scroll → *Public business information* → row
  `Facebook — cloudless.gr — Confirm` → review screen
  "Review your Page and Instagram connection" → Confirm → **demands an
  instagram.com login in a Chrome custom tab**. Automated logins hit
  `auth_platform/recaptcha` (empty-body wall) after 1-2 scripted attempts —
  the wall did not appear on the FIRST humanlike (autofill) attempt.
  PPA cannot be completed via Graph API (confirmed — UI-only identity flow).
- The `enable_fb_login` IG login surface does NOT render a
  "Log in with Facebook" button in the OAuth chain — federated-login
  shortcut is not available there.
- Threads OAuth chains (`threads.com/login/?next=…oauth/authorize…`)
  surface spontaneously during IG-app confirm flows; their `state` is
  single-use and goes stale in minutes — complete immediately or ignore.

## PPA SOLVED — disconnect/reconnect beats confirm (verified live 2026-12-04)

The confirm wizard's final commit fails reproducibly with Meta's
server-side "something went wrong — there's an issue on our end" (the step
that internally unlinks commerce/account assets). **The working fix is to
NOT confirm at all — disconnect the Page↔IG link and reconnect it fresh:**

1. IG app (as the IG account) → Edit profile → *Public business
   information* → Facebook row → wizard → step through the Continues to
   the "Confirm your Facebook Page and Instagram connection" screen →
   **Disconnect Page** → confirm the dialog. The edit-profile row then
   reads "Connect".
2. Tap **Connect** → "Connect or create a Facebook Page" → Continue →
   Login to Facebook (uses the FB app session via SSO — no password) →
   "Review your Facebook account" → Continue → pick the Page (radio
   pre-selected) → tap the big bottom **Connect** button (bounds approx
   y=1806-1924; the tap lands but the UI does NOT navigate away — a
   spinner shows, then the screen looks unchanged. **The connect still
   commits server-side** — verify with the lane doctor, not the UI).
3. `ig_lane_doctor.py report` shows `linked-ok` again and
   `publish-probe` passes: a FRESH connection carries full publishing
   authorization — the separate PPA confirm handshake is not needed.
   First verified container: 18115149704227386.

Corollaries verified in the same pass:

- **`repoint` needs the active-row guard** — run with no acct prefix it
  moved targets onto the REVOKED wrong-object row `c1c44274`. Guard added
  2026-12-04: refuses non-active targets. Correct repoint target is the
  active cloudless.gr row `4f8be548`.
- The connect-commit spinner state means automated drives must verify
  via Graph, never via the app UI.
- business.facebook.com/settings is gated by a business-level 2FA
  step-up ("cloudless.gr requires a security code") — Commerce Manager
  is NOT gated and showed two legacy "Products for Θεμιστοκλής personal
  catalog" catalogs (the commerce-link boilerplate the wizard warns
  about; they did not block the fresh connect).
- META_TOTP_SECRET in .env is stored with grouping spaces — strip them
  before pyotp (`sec.replace(' ','')`).
