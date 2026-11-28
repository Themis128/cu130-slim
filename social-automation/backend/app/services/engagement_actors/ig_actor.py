"""Instagram engagement actor — like via in-page UI on the post page.

Navigates to the post permalink first (the old version searched whatever
feed page happened to be loaded — a logged-out or stale page meant the
like silently never happened), then clicks Like and confirms the
button flipped to Unlike. Comments stay human-gated and are not
auto-acted. Skips cleanly when the shared browser is busy.
"""

import asyncio
import logging
import os
import re

import httpx

logger = logging.getLogger(__name__)

BRIDGE = os.environ.get("ENGAGEMENT_BROWSER_URL", "http://engagement-browser:9223")

# bare shortcode, /p/<sc>/ or /reel/<sc>/ path, or a full post URL.
_SC_RE = re.compile(r"(?:^|/(?:p|reel|reels)/)([A-Za-z0-9_-]{5,20})(?:/|$|[?&#])")

# True only on the logged-out / login-wall pages.
LOGGED_OUT_JS = (
    "(() => location.pathname.startsWith('/accounts/login')"
    " || !!document.querySelector('form input[name=username], form input[name=password]')"
    " || /Log in to Instagram|Log into Instagram|Log in to see photos/i.test((document.body && document.body.innerText) || ''))()"
)

LIKE_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  if (!new RegExp('/(p|reel|reels)/{SC}').test(location.pathname)) return 'wrong-page';
  const btn = document.querySelector('svg[aria-label="Like"], [aria-label="Like"]');
  if (!btn)
    return document.querySelector('svg[aria-label="Unlike"], [aria-label="Unlike"]') ? 'already-liked' : 'no-like-btn';
  (btn.closest('button') || btn.closest('[role=button]') || btn).click();
  await sleep(900);
  return document.querySelector('svg[aria-label="Unlike"], [aria-label="Unlike"]') ? 'liked' : 'click-unverified';
})()"""


def _shortcode(target: str) -> str | None:
    """Post shortcode from a stored candidate id or URL.

    The ingest stores the bare shortcode, but /p/ and /reel/ paths and
    full instagram.com URLs resolve to the same identifier.
    """
    m = _SC_RE.search(target or "")
    return m.group(1) if m else None


REPOST_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const share = document.querySelector('svg[aria-label*="Share"], [aria-label*="Share" i]');
  if (!share) return 'no-share-btn';
  (share.closest('[role=button]') || share).click();
  await sleep(1500);
  const story = [...document.querySelectorAll('[role=button], span, div')]
    .find(b => /add post to your story|add to.*story/i.test(b.innerText || ''));
  if (!story) return 'no-story-option';
  (story.closest('[role=button]') || story).click();
  await sleep(1200);
  const confirm = [...document.querySelectorAll('[role=button]')]
    .find(b => /^share|^done$/i.test((b.innerText || '').trim()));
  if (confirm) { confirm.click(); return 'shared-to-story'; }
  return 'no-confirm';
})()"""


async def act(action, db) -> dict:
    if action.action not in ("like", "repost"):
        return {"error": f"ig: {action.action} not auto-acted", "skip": True}
    sc = action.target_post_id
    if action.action == "like":
        sc = _shortcode(sc)
        if not sc:
            # Nothing to navigate to — fail fast instead of liking
            # whatever page the browser happens to be on.
            return {"error": "target is not an IG post shortcode/url"}
    async with httpx.AsyncClient(base_url=BRIDGE, timeout=60) as c:
        try:
            # Routine starts must NOT force-restart the shared
            # engagement-browser — a 409 means another platform holds it;
            # skip and retry on the next sweep.
            started = await c.post("/session/start", json={"platform": "instagram"})
        except Exception:
            return {"error": "browser busy", "skip": True}
        if started.status_code >= 400:
            return {"error": f"browser busy: HTTP {started.status_code}", "skip": True}
        if action.action == "repost":
            await c.post("/session/navigate", json={"url": f"https://www.instagram.com/p/{sc}/"})
            await asyncio.sleep(6)
            r = await c.post("/session/evaluate", json={"expression": REPOST_JS})
            res = r.json().get("result", "")
            if res == "shared-to-story":
                return {"ok": True, "resp": {"via": "share-to-story"}}
            return {"error": res or "share sheet failed", "skip": True}
        # Open the post page first — the feed may not even contain the
        # target, and a login wall means the click never happens.
        nav = await c.post("/session/navigate", json={"url": f"https://www.instagram.com/p/{sc}/"})
        if nav.status_code >= 400:
            return {"error": f"browser busy: HTTP {nav.status_code}", "skip": True}
        await asyncio.sleep(6)
        logged_out = await c.post("/session/evaluate", json={"expression": LOGGED_OUT_JS})
        if logged_out.json().get("result") is True:
            return {"error": "instagram session logged out", "skip": True}
        r = await c.post("/session/evaluate", json={"expression": LIKE_JS.replace("{SC}", sc)})
        res = r.json().get("result", "")
    if res == "liked":
        return {"ok": True}
    if res == "already-liked":
        return {"ok": True, "resp": {"note": res}}
    if not res or res in ("wrong-page", "no-like-btn", "click-unverified"):
        # empty eval = browser stolen mid-call; the rest mean the like
        # state is unconfirmed — retry next pass rather than claim success.
        return {"error": res or "browser busy", "skip": True}
    logger.warning("[ig-actor] like %s: %s", sc, res)
    return {"error": res}
