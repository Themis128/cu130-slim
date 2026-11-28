"""Facebook group-feed ingestion via browser bridge.

Scrapes whitelisted group feeds for new discussion posts. Groups come
from FACEBOOK_GROUP_URLS (comma-separated full URLs); empty = skip.
Hourly :00/:30 sweep. Meta caps: max 5 comments/hour enforced at queue.

Candidates are stored with the post's canonical permalink URL as
``post_id`` — the actor navigates straight to it. (It used to store a
regex fragment of the href, e.g. an ``__cft__`` tracking token, which
the actor then tried to "navigate" to, so every comment failed.)
"""

import asyncio
import json as js
import logging
import os
import re
from urllib.parse import urlsplit

import httpx
from celery import shared_task

logger = logging.getLogger(__name__)
# Dedicated ingestion browser by default (same sidecar the IG ingest uses) —
# the shared browser-novnc bridge is routinely busy-held by other platforms.
BRIDGE = os.environ.get("FB_BROWSER_URL") or os.environ.get("ENGAGEMENT_BROWSER_URL", "http://engagement-browser:9223")
HEADERS = {"X-Platform": "facebook"}
FB_ORIGIN = "https://www.facebook.com"
MAX_POST_ID = 120  # engagement_candidates.post_id is String(120)

# True only on the logged-out / account-chooser pages.
LOGGED_OUT_JS = (
    "(() => !!document.querySelector('input[name=email]')"
    " || /Continue as|Use another profile|Log in to Facebook/i.test((document.body && document.body.innerText) || ''))()"
)

EXTRACT_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  // wait for real hydrated articles (FB lazy-loads; skeleton divs have no text)
  const realArts = () => [...document.querySelectorAll('div[role=article]')]
    .filter(el => (el.innerText || '').trim().length > 40);
  for (let w = 0; w < 15 && realArts().length === 0; w++) {
    window.scrollBy(0, 900);
    await sleep(2000);
  }
  const out = [];
  for (let s = 0; s < 5; s++) {
    realArts().forEach(el => {
      const link = el.querySelector('a[href*="/posts/"], a[href*="permalink"], a[href*="story_fbid"], a[href*="multi_permalinks"], a[href*="__cft__"]');
      const href = link ? link.getAttribute('href') : '';
      const author = el.querySelector('h3 a, strong a, a[role=link]')?.innerText?.trim() || '';
      const txt = (el.innerText || '').trim().slice(0, 1200);
      if (href && !out.some(o => o.href === href))
        out.push({href: href.slice(0, 300), author, txt});
    });
    window.scrollBy(0, 1500);
    await sleep(2200);
  }
  return JSON.stringify(out.slice(0, 10));
})()"""

_GROUP_POST = re.compile(r"/groups/([\w.-]+)/(?:posts|permalink)/(\d+)")
_GROUP_MULTI = re.compile(r"/groups/([\w.-]+)/?\?[^#]*?multi_permalinks=(\d+)")
_PAGE_POST = re.compile(r"/([\w.-]+)/posts/([\w.-]+)")
_STORY = re.compile(r"[?&]story_fbid=(\d+)")
_STORY_OWNER = re.compile(r"[?&]id=(\d+)")
# Legacy fragment extraction — only used to avoid re-ingesting rows that
# were stored before permalinks were canonicalised.
_LEGACY = re.compile(r"(?:posts/|permalink/|story_fbid=|multi_permalinks=|__cft__\[\d+\]=)([\w.%&=-]+)")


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

    return run_async(_run())


async def _ev(c, expr):
    r = await c.post("/session/evaluate", json={"expression": expr}, headers=HEADERS)
    return r.json().get("result")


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
                nav = await c.post(
                    "/session/navigate",
                    json={"url": gurl + ("&" if "?" in gurl else "?") + "sorting_setting=CHRONOLOGICAL"},
                    headers=HEADERS,
                )
                if nav.status_code >= 400:
                    logger.warning("[fb-ingest] navigate refused: HTTP %s", nav.status_code)
                    return {"skipped": f"browser busy: HTTP {nav.status_code}", "new_candidates": new}
                await asyncio.sleep(8)
                if (await _ev(c, LOGGED_OUT_JS)) is True:
                    logger.warning("[fb-ingest] Facebook browser session is logged out — re-login needed")
                    return {"skipped": "facebook session logged out", "new_candidates": new}
                raw = await _ev(c, EXTRACT_JS)
                posts = js.loads(raw or "[]")
                for p in posts:
                    href = p.get("href", "")
                    pid = canonical_permalink(href)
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
                            posted_at=dt.datetime.now(dt.UTC),
                            is_connection=True,
                            is_followed=True,
                        )
                    )
                    new += 1
            await db.commit()
    logger.info("[fb-ingest] %d new candidates from %d groups (%d posts without a stable permalink skipped)", new, len(groups), unusable)
    return {"new_candidates": new, "groups": len(groups), "no_permalink": unusable}
