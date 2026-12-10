---
name: bridge-session-ops
description: >
  Check and seed platform sessions on the shared browser bridge
  (browser-novnc:9223). `status` shows which platforms hit a login wall vs
  a live session; `seed-x` injects X_WEB_AUTH_TOKEN + ct0 cookies (X's
  session is cookie-based — bypasses the login wall entirely); `eval`
  is a raw /session/evaluate passthrough. Handles 409 shared-session
  contention with retry. Use before li_export_request / x_oauth_approve /
  skool_ops when they hit "login wall". Tool: scripts/bridge_sessions.py
  (run inside social-api).
---

# Bridge Session Ops — which platform is logged in, and fix the walls

The shared browser bridge holds one session at a time — each platform
needs its own login state inside it. This tool makes the state visible
and seeds sessions where the creds exist.

## Commands

```bash
bridge_sessions.py status      # x / linkedin / tiktok / threads / skool
bridge_sessions.py seed-x      # auth_token + ct0 → x.com cookies
bridge_sessions.py eval <js>   # raw /session/evaluate
```

## Getting the script into social-api

The script is **not** baked into the social-api image — copy it in first,
and re-copy after every stack recreate (the `/tmp` copy dies with the
container):

```bash
docker cp .devin/skills/bridge-session-ops/scripts/bridge_sessions.py \
  social-api:/tmp/bridge_sessions.py
docker exec social-api python /tmp/bridge_sessions.py status
```

## Session sources

- **X** — `X_WEB_AUTH_TOKEN` + `X_WEB_CT0` in `.env` are the real session
  cookies (`ct0` is JS-settable; `auth_token` needs the bridge's cookie
  endpoint or CDP — the script tries both). Once seeded, X surfaces work.
- **LinkedIn** — `seed-linkedin` injects `LINKEDIN_LI_AT` (+ optional
  `LINKEDIN_JSESSIONID`) via the bridge cookie endpoint — the same
  HttpOnly-injection path as X's auth_token. Get `li_at` once from a
  logged-in browser (DevTools → Application → Cookies → linkedin.com)
  or by a manual login on the sidecar; after that the session persists.
  The 401 "Not logged in to LinkedIn" on scrapes = a dead li_at, seed it.
- **Other platforms** — session_healer relogs via stored
  `*_EMAIL`/`*_PASSWORD` creds on expiry; if `status` shows LOGIN_WALL
  and no creds exist, that's a user-input gap (add to secret store).

## Bridge contention

409 "busy with <platform> session" is normal — the bridge is shared.
All scripts here and in `human-gate-bridges` retry; if a platform's
session persistently holds it, its healer flow is running — that's good.

## form_fill.py — generic web-form driver

    form_fill.py '<url>' '{"#email":"me@x.com","[name=company]":"Cloudless"}' [submit_sel]

Pins keepawake → navigates → waits for first field → fills each
selector via input+change events → clicks submit when all fields land.
Use for Qualtrics verification forms, dev-portal request forms, or any
unauthenticated web form — the field-map is a JSON object of
selector->value pairs.

## Credential-login runbook (verified 2026-12-03, threads.com→IG)

When a platform's bridge session is logged out and cookie seeding can't
help (`IG_COOKIES_JSON` has no `sessionid` — injection alone never
authenticates), drive a real credential login on the bridge:

```bash
B=/tmp/bridge_sessions.py
docker exec social-api python3 $B nav https://www.threads.com/login/
docker exec social-api python3 $B click 'a' 'Use your Instagram account'   # SPA → IG-style form
docker exec social-api python3 $B fill 'input[placeholder*="Username"]' <user>
docker exec social-api python3 $B fill 'input[placeholder="Password"]' <pw>
docker exec social-api python3 $B click 'div[role=button]:has-text("Log in")'
# IG usually bounces to instagram.com/accounts/login (real named inputs):
echo "$PW" | docker exec -i social-api python3 $B login <user>
docker exec social-api python3 $B shot /tmp/shot.png && docker cp social-api:/tmp/shot.png .
```

Gotchas that cost time:

- **`/session/login` helper fails on threads.com** — its inputs carry
  `placeholder` only, no `name`/`id`. Fill via placeholder selectors.
- **`input[type=submit]` is invisible** on Meta surfaces — the visible
  submit is a `div[role=button]`; `:has-text("Log in")` is a SUBSTRING
  match and hits "Log in with Instagram" first. Prefer `clickxy` on the
  element's `getBoundingClientRect()` center (eval to compute it) — React
  ignores synthetic `el.click()`/Enter events (`isTrusted` gate).
- **IG saved-profile picker** (`t_baltzakis / Continue / Use another
  profile`): click Continue → a *transient* password field appears on the
  LEFT of the viewport (x≈368) — fill THAT one (there may be a hidden
  `input[type=password]` decoy; verify `getBoundingClientRect().width>0`)
  → click the adjacent "Log in" (x≈633,y≈510).
- **Passwords**: canonical values live in `social_secrets`
  (`secret_store.get('INSTAGRAM_PASSWORD')` inside social-api) — `.env`
  is a mirror and CAN be stale (verified 2026-12-03: env held an old
  password, store's `<redacted-retired-meta-password>` was also rejected → owner checkpoint).
  Strip quotes off .env values before filling.
- `click`/`fill`/`clickxy`/`shot`/`login` are now bridge_sessions.py
  commands — `fill` masks the value in output; `login` reads the
  password from stdin.

## 2026-12-03 — full bridge heal without noVNC (verified)

All LOGIN_WALL platforms healed unattended:

- **X/twitter** — `/session/login` 400s on X's unified flow (input is
  `name=username_or_email`, not `username`; page needs ~12s to render).
  Working chain: force-start → `/session/fill` username_or_email →
  mouse-click Continue → at the verification wall do NOT click "Use
  password" (the `.env` TWITTER_LOGIN_PASSWORD is STALE — wrong-password
  error) — the default lane emails a code to baltzakis.themis@gmail.com
  → read it off the phone's Gmail app via uiautomator → fill → Continue
  → `x.com/home`. X web cookies (X_WEB_AUTH_TOKEN/ct0) are dead too —
  the email-OTP lane is currently the ONLY working X web auth.
- **LinkedIn** — persistent-profile li_at was still valid: force-start
  alone extracted 6/6 cookies; verified live at linkedin.com/feed.
- **Skool** — was never dead: profile session persisted; LOGIN_WALL was
  a false probe. Verify with a feed render before driving creds.
- `/session/start` needs `force:true` + retries — healer daemons
  re-grab the bridge constantly (tumblr/facebook sessions).
- `/session/fill` echoes the secret value back in its JSON response —
  never log the raw result.

## X-Platform busy-hold mechanics (verified 2026-12-10)

The 409 is not a simple lock — it is a per-platform busy-hold
(`browser-bridge.py` `_ensure_live_page`):

- Callers tag themselves with the **`X-Platform` header**. While the hold is
  active, foreign-platform AND untagged calls get 409; calls carrying the
  owning platform's tag pass through and SHARE the page.
- Every page interaction re-extends `busy_until` (900s interactive) — a
  poller lane that touches the page every few minutes holds the bridge
  forever, and a container restart does NOT help because the lane re-tags
  immediately.
- `/session/status` answers regardless (it is not page-touching);
  `/session/page-info` and `/session/evaluate` 409.
- So: a 409 is never a reason to restart the container — it means another
  platform lane is live. Either tag your calls with the same platform (when
  sharing is safe, e.g. read-only probes) or wait for the lane to finish.
- Steering the page (navigate) while a lane is mid-compose breaks that
  lane's work — only navigate after checking page-info first.

## The adhoc lane — uncontended multi-minute drives (verified 2026-12-10)

The shared bridge is unusable for multi-minute console drives: messenger
and other poller lanes re-steer the page mid-work and every touch
re-extends their busy-hold. `browser-novnc-adhoc:9224` is a second bridge
instance (own `adhoc_profile`/`adhoc_cookies` volumes) — zero contention.

**Session transplant** — `scripts/adhoc_transplant.py` (run inside
social-api): pulls `<platform>_storage_state.json` from
browser-novnc:/app/cookies, starts a force session on adhoc, POSTs the
domain-filtered cookies to `/session/cookies`, verifies login. Verified
end-to-end: facebook → developers.facebook.com SSO, no checkpoint wall.
Refresh the source artifacts first with browser-novnc's extract-cookies.py
if stale.

**Driving** — `scripts/bridge_drive.py`: nav/eval/shot/info with the
`X-Platform` header on every call and a 409 retry loop. Tag the platform
that owns the session — tagged calls answer in ~0.1s even while another
lane holds the shared bridge.

Rules: never run multi-minute drives on the shared :9223 bridge while
engagement lanes are active; the adhoc lane is the canonical surface for
console work (dev consoles, wizards, one-off form drives).
