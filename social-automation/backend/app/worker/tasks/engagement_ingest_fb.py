"""Facebook group-feed ingestion via the dedicated Facebook browser bridge.

Scrapes whitelisted group feeds for new discussion posts. Groups come
from FACEBOOK_GROUP_URLS (comma-separated full URLs); empty = skip.
Hourly :00/:30 sweep. Meta caps: max 5 comments/hour enforced at queue.

Candidates are stored with the post's canonical permalink URL as
``post_id`` — the actor navigates straight to it. (It used to store a
regex fragment of the href, e.g. an ``__cft__`` tracking token, which
the actor then tried to "navigate" to, so every comment failed.)
"""

import asyncio
import datetime as dt
import json as js
import logging
import os
import re
from urllib.parse import urlsplit

import httpx
from celery import shared_task

from app.services.engagement_actors.fb_actor import navigate

logger = logging.getLogger(__name__)
# Dedicated Facebook engagement browser — FB ingest/actor must not share
# the engagement-browser bridge with Instagram (every /session/start on the
# shared bridge kills the other platform's session).
BRIDGE = os.environ.get("FB_BROWSER_URL") or "http://facebook-engagement-browser:9223"
HEADERS = {"X-Platform": "facebook"}
FB_ORIGIN = "https://www.facebook.com"
MAX_POST_ID = 120  # engagement_candidates.post_id is String(120)

# True only on the logged-out / account-chooser pages.
LOGGED_OUT_JS = (
    "(() => !!document.querySelector('input[name=email]')"
    " || /Continue as|Use another profile|Log in to Facebook/i.test((document.body && document.body.innerText) || ''))()"
)

# Empty string on a normal feed page; a short reason on logged-in-but-
# no-access group gate pages (join wall, members-only, pending membership).
GROUP_GATE_JS = """(() => {
  if (document.querySelector('div[role=feed]')) return '';
  const txt = (document.body && document.body.innerText) || '';
  if (/membership (request )?(is )?pending|request sent|pending approval|awaiting approval/i.test(txt)) return 'membership pending';
  const join = [...document.querySelectorAll('div[role=button],button,a[role=button]')]
    .some(b => /^(join group|request to join)$/i.test((b.innerText || '').trim()));
  if (join) return 'join required';
  if (/only members can see/i.test(txt)) return 'members only';
  return '';
})()"""

# Feed posts on the current group layout are plain `div[role=feed] > div`
# children — NOT div[role=article] (those only appear for nested comments
# inside a post and for Messenger chat-dock messages outside the feed).
# The feed is virtualized: scrolling hydrates posts, and the timestamp
# anchor's href materialises from a ?__cft__-only link into the canonical
# /groups/<g>/posts/<id>/ permalink once the post is fully rendered.
EXTRACT_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const feed = () => document.querySelector('div[role=feed]');
  const REAL = /\\/groups\\/[^/]+\\/(?:posts|permalink)\\/\\d+|story_fbid=\\d+|multi_permalinks=\\d+|\\/permalink\\.php/;
  const ANYLINK = /__cft__|permalink|story_fbid|multi_permalinks|\\/posts\\//;
  const TS = /^(\\d+\\s?[smhdwy]\\b|just now|yesterday|a few|about an? |\\d+\\s?min)/i;
  const acc = new Map();  // text signature -> {href, author, txt}
  const collect = () => {
    const f = feed();
    if (!f) return;
    // Nudge timestamp anchors so FB materialises real permalink hrefs.
    f.querySelectorAll('a').forEach(a => {
      if (TS.test((a.innerText || '').trim()))
        a.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
    });
    [...f.children].forEach(el => {
      const txt = (el.innerText || '').trim().slice(0, 1200);
      if (txt.length < 20) return;
      let perma = '';
      const links = [...el.querySelectorAll('a[href]')];
      for (const a of links) {
        const h = a.getAttribute('href') || '';
        if (REAL.test(h)) { perma = h; break; }
      }
      if (!perma) for (const a of links) {
        const h = a.getAttribute('href') || '';
        if (ANYLINK.test(h)) { perma = h; break; }
      }
      const author = (el.querySelector('h2 a, h3 a, h4 a, strong a')?.innerText || '').trim();
      let ts = '';
      for (const a of el.querySelectorAll('a')) {
        const tt = (a.innerText || '').trim();
        if (TS.test(tt)) { ts = tt.slice(0, 40); break; }
      }
      const key = txt.slice(0, 100);
      const prev = acc.get(key);
      if (!prev) acc.set(key, {href: perma.slice(0, 300), author, txt, ts});
      else {
        if (perma && !prev.href) prev.href = perma.slice(0, 300);
        if (ts && !prev.ts) prev.ts = ts;
      }
    });
  };
  for (let i = 0; i < 6; i++) {
    collect();
    window.scrollBy(0, 1600);
    await sleep(2000);
  }
  collect();
  return JSON.stringify([...acc.values()].slice(0, 15));
})()"""

# Logged-in SPA anchor hydration: timestamp anchors keep `?__cft__`-only
# hrefs forever — untrusted events (mouseover/mousedown/click) never
# materialise the canonical permalink. The ONLY thing that resolves it is
# a real trusted click, which routes to /groups/<g>/posts/<id>/. This
# snippet re-finds a post by its text signature (the same
# txt.slice(0,100) key EXTRACT_JS dedupes on), scrolls through the
# virtualised feed until the post is visible, and returns the timestamp
# anchor's viewport centre so the caller can fire a trusted
# /session/mouse-click and read location.href.
RESOLVE_RECT_JS = """(async (sig) => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const TS = /^(\\d+\\s?[smhdwy]\\b|just now|yesterday|a few|about an? |\\d+\\s?min)/i;
  const PLACEHOLDER = /^\\?__cft__|^https?:\\/\\/[^/]+\\/?\\?__cft__/;
  const find = () => {
    const f = document.querySelector('div[role=feed]');
    if (!f) return null;
    for (const el of [...f.children]) {
      if (!(el.innerText || '').includes(sig)) continue;
      const links = [...el.querySelectorAll('a[href]')];
      const a = links.find(a => TS.test((a.innerText || '').trim()) && PLACEHOLDER.test(a.getAttribute('href') || ''))
        || links.find(a => TS.test((a.innerText || '').trim()))
        || links.find(a => PLACEHOLDER.test(a.getAttribute('href') || '') && (a.innerText || '').trim().length < 12);
      if (a) return {el, a};
    }
    return null;
  };
  window.scrollTo(0, 0);
  await sleep(1200);
  for (let i = 0; i < 10; i++) {
    const hit = find();
    if (hit) {
      hit.a.scrollIntoView({block: 'center'});
      await sleep(400);
      const r = hit.a.getBoundingClientRect();
      return (r.width > 0 && r.height > 0) ? {x: r.x + r.width / 2, y: r.y + r.height / 2} : null;
    }
    window.scrollBy(0, 1400);
    await sleep(900);
  }
  return null;
})"""

# Trusted clicks are expensive (~10s each: scroll-scan + click + reload).
# Cap per group so a DOM variant that never yields canonicals can't
# stall the sweep.
_RESOLVE_MAX = 8

_GROUP_POST = re.compile(r"/groups/([\w.-]+)/(?:posts|permalink)/(\d+)")
_GROUP_MULTI = re.compile(r"/groups/([\w.-]+)/?\?[^#]*?multi_permalinks=(\d+)")
_PAGE_POST = re.compile(r"/([\w.-]+)/posts/([\w.-]+)")
_STORY = re.compile(r"[?&]story_fbid=(\d+)")
_STORY_OWNER = re.compile(r"[?&]id=(\d+)")
# Legacy fragment extraction — only used to avoid re-ingesting rows that
# were stored before permalinks were canonicalised.
_LEGACY = re.compile(r"(?:posts/|permalink/|story_fbid=|multi_permalinks=|__cft__\[\d+\]=)([\w.%&=-]+)")
# Messenger chat-dock messages can't reach EXTRACT_JS (it only scans the
# group feed container), but keep a cheap guard for DOM variants that do
# leak them through.
_CHAT_NOISE = re.compile(r"thanks for reaching out|i'?m the \S+ bot\b|typically replies", re.I)

# FB renders post age as relative text ("2h", "3d", "just now",
# "yesterday", "about an hour", "5 min"). Parse it honestly — an
# unparseable/missing stamp falls back to "definitely not fresh" so the
# scorer never grants the <90min freshness bonus on a guess.
_FB_TS_REL = re.compile(r"(\d+)\s*([smhdwy])\b", re.I)
_FB_TS_MIN = re.compile(r"(\d+)\s*min", re.I)


def _fb_posted_at(ts_text: str | None, now: dt.datetime | None = None) -> dt.datetime | None:
    """Parse FB's relative timestamp into an absolute datetime, or None."""
    t = (ts_text or "").strip().lower()
    if not t:
        return None
    now = now or dt.datetime.now(dt.UTC)
    if "just now" in t or t.startswith("a few seconds"):
        return now
    if t.startswith("a few minutes"):
        return now - dt.timedelta(minutes=3)
    if "yesterday" in t:
        return now - dt.timedelta(days=1)
    if "about an hour" in t or "about a hour" in t:
        return now - dt.timedelta(hours=1)
    if "about a day" in t:
        return now - dt.timedelta(days=1)
    m = _FB_TS_MIN.search(t)
    if m:
        return now - dt.timedelta(minutes=int(m.group(1)))
    m = _FB_TS_REL.search(t)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = {
            "s": dt.timedelta(seconds=n),
            "m": dt.timedelta(minutes=n),
            "h": dt.timedelta(hours=n),
            "d": dt.timedelta(days=n),
            "w": dt.timedelta(weeks=n),
            "y": dt.timedelta(days=365 * n),
        }[unit]
        return now - delta
    return None


def canonical_permalink(href: str) -> str | None:
    """Return a stable, navigable permalink for a scraped post href.

    Group posts → ``/groups/<g>/posts/<id>/``; ``story_fbid`` links keep
    their owner id. Anything without a stable post id (profile links,
    ``__cft__``-only hrefs) returns None — those can't be commented on.
    """
    if not href:
        return None
    m = _GROUP_POST.search(href) or _GROUP_MULTI.search(href)
    if m:
        url = f"{FB_ORIGIN}/groups/{m.group(1)}/posts/{m.group(2)}/"
    elif (s := _STORY.search(href)) is not None:
        owner = _STORY_OWNER.search(href)
        url = f"{FB_ORIGIN}/permalink.php?story_fbid={s.group(1)}" + (f"&id={owner.group(1)}" if owner else "")
    elif (m := _PAGE_POST.search(urlsplit(href).path)) is not None:
        url = f"{FB_ORIGIN}/{m.group(1)}/posts/{m.group(2)}/"
    else:
        return None
    return url if len(url) <= MAX_POST_ID else None


def legacy_post_id(href: str) -> str:
    m = _LEGACY.search(href)
    return (m.group(1) if m else href[-60:])[:MAX_POST_ID]


@shared_task(name="app.worker.tasks.engagement_ingest_fb.ingest_fb_groups", bind=True, max_retries=0)
def ingest_fb_groups(self):
    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_run())
    run_async(record_ingest_artifact("ingest-fb-groups", result or {}))
    return result


async def _ev(c, expr):
    r = await c.post("/session/evaluate", json={"expression": expr}, headers=HEADERS)
    return r.json().get("result")


async def _restore_fb_session(c, url: str) -> bool:
    """One-shot session transplant into THIS bridge.

    Injects the stored facebook ``browser_storage_state`` cookies via
    ``/session/cookies``, re-navigates and re-checks the logged-out
    marker. Cookie values are never logged.
    """
    from app.services.session_healer import (
        _bridge_inject_cookies,
        _load_storage_state,
    )

    try:
        state = await _load_storage_state("facebook")
    except Exception:
        logger.warning("[fb-ingest] storage_state load failed", exc_info=True)
        return False
    cookies = (state or {}).get("cookies") or []
    if not cookies:
        return False
    if not await _bridge_inject_cookies("facebook", cookies, base_url=BRIDGE):
        return False
    if await navigate(c, url) >= 400:
        return False
    await asyncio.sleep(5)
    return (await _ev(c, LOGGED_OUT_JS)) is not True


async def _resolve_permalink(c, group_url: str, sig: str) -> str | None:
    """Recover a post's canonical permalink via a trusted timestamp click.

    Logged-in SPA anchors keep ``?__cft__``-only hrefs; a real mouse click
    on the timestamp anchor routes to ``/groups/<g>/posts/<id>/``. The
    group feed is re-navigated afterwards so later resolves see a fresh,
    deterministic feed state. Returns None when the post can't be
    relocated, the click is refused, or the landing URL isn't canonical.
    """
    rect = await _ev(c, f"{RESOLVE_RECT_JS}({js.dumps(sig)})")
    if not isinstance(rect, dict):
        return None
    click = await c.post("/session/mouse-click", json={"x": rect["x"], "y": rect["y"]}, headers=HEADERS)
    if click.status_code >= 400:
        return None
    await asyncio.sleep(5)
    pid = canonical_permalink(await _ev(c, "location.href") or "")
    await navigate(c, group_url)
    return pid


async def _run():
    import datetime as dt

    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate
    from app.worker._async import task_session

    groups = [g.strip() for g in os.environ.get("FACEBOOK_GROUP_URLS", "").split(",") if g.strip()]
    if not groups:
        return {"skipped": "no FACEBOOK_GROUP_URLS configured"}

    new = 0
    unusable = 0
    unavailable: list[str] = []
    heal_attempted = False
    async with httpx.AsyncClient(base_url=BRIDGE, timeout=90) as c:
        try:
            started = await c.post("/session/start", json={"platform": "facebook"}, headers=HEADERS)
        except Exception:
            return {"skipped": "browser busy"}
        if started.status_code >= 400:
            # 409 = the bridge is held by another platform. Previously the
            # status was ignored and the sweep scraped nothing, silently.
            logger.warning("[fb-ingest] bridge refused session start: HTTP %s", started.status_code)
            return {"skipped": f"browser busy: HTTP {started.status_code}"}
        async with task_session() as db:
            for gurl in groups[:3]:  # cap: 3 groups per sweep
                nav_url = gurl + ("&" if "?" in gurl else "?") + "sorting_setting=CHRONOLOGICAL"
                nav_status = await navigate(c, nav_url)
                if nav_status >= 400:
                    logger.warning("[fb-ingest] navigate refused: HTTP %s", nav_status)
                    return {"skipped": f"browser busy: HTTP {nav_status}", "new_candidates": new}
                await asyncio.sleep(8)
                if (await _ev(c, LOGGED_OUT_JS)) is True:
                    if heal_attempted:
                        logger.warning("[fb-ingest] Facebook session still logged out — re-login needed")
                        return {"skipped": "facebook session logged out", "new_candidates": new}
                    heal_attempted = True
                    logger.warning("[fb-ingest] Facebook session logged out — attempting stored-cookie restore")
                    if not await _restore_fb_session(c, nav_url):
                        logger.warning("[fb-ingest] Facebook session restore failed — re-login needed")
                        return {"skipped": "facebook session logged out", "new_candidates": new}
                gate = await _ev(c, GROUP_GATE_JS)
                if gate:
                    unavailable.append(gurl)
                    logger.warning("[fb-ingest] group %s unavailable (%s) — skipping", gurl, gate)
                    continue
                raw = await _ev(c, EXTRACT_JS)
                posts = js.loads(raw or "[]")
                now = dt.datetime.now(dt.UTC)
                # Unknown age → assume stale (>24h): freshness scoring
                # must reflect the real post age, not ingest time.
                unknown_age = now - dt.timedelta(hours=25)
                resolved = 0
                for p in posts:
                    if _CHAT_NOISE.search(p.get("txt") or ""):
                        continue
                    href = p.get("href", "")
                    pid = canonical_permalink(href)
                    if not pid:
                        sig = (p.get("txt") or "")[:80]
                        if sig and resolved < _RESOLVE_MAX:
                            resolved += 1
                            pid = await _resolve_permalink(c, nav_url, sig)
                            await asyncio.sleep(4)
                        if not pid:
                            if href:
                                unusable += 1
                            continue
                    keys = [pid, legacy_post_id(href)]
                    if (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id.in_(keys)))).scalars().first():
                        continue
                    db.add(
                        EngagementCandidate(
                            platform="facebook",
                            author_handle=p.get("author", "")[:120],
                            author_name=p.get("author", "")[:120],
                            post_id=pid,
                            post_text=p.get("txt", "")[:1500],
                            posted_at=_fb_posted_at(p.get("ts"), now) or unknown_age,
                            is_connection=False,
                            is_followed=False,
                        )
                    )
                    new += 1
            await db.commit()
    logger.info(
        "[fb-ingest] %d new candidates from %d groups (%d posts without a stable permalink skipped, %d groups unavailable)",
        new,
        len(groups),
        unusable,
        len(unavailable),
    )
    return {"new_candidates": new, "groups": len(groups), "no_permalink": unusable, "groups_unavailable": unavailable}
