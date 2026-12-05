"""Instagram feed ingestion via shared browser bridge → candidates.

Uses browser-novnc :9223 (/session/*). Skips cleanly when the browser
is busy with platform sweeps or the session isn't logged in.
"""

import asyncio
import json as js
import logging
import os

import httpx
from celery import shared_task

logger = logging.getLogger(__name__)

BRIDGE = os.environ.get("ENGAGEMENT_BROWSER_URL", "http://engagement-browser:9223")

# True only on the logged-out / login-wall pages: the /accounts/login
# redirect, a real login form, or the "Log in" interstitial. A logged-out
# session used to extract zero rows and look identical to a quiet feed.
LOGGED_OUT_JS = (
    "(() => location.pathname.startsWith('/accounts/login')"
    " || !!document.querySelector('form input[name=username], form input[name=password]')"
    " || /Log in to Instagram|Log into Instagram|Log in to see photos/i.test((document.body && document.body.innerText) || ''))()"
)

# single atomic call — scrolls inside the page then extracts (minimizes
# the window where a platform sweep can steal the browser mid-run)
EXTRACT_JS = """(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const out = [];
  for (let s = 0; s < 3; s++) {
    document.querySelectorAll('article').forEach((el, i) => {
      const link = el.querySelector('a[href*="/p/"], a[href*="/reel/"]');
      const href = link ? link.getAttribute('href') : '';
      const author = el.querySelector('a[role=link] span, header a')?.innerText?.trim() || '';
      const txt = (el.querySelector('h1, div._a9zr, span')?.innerText || '').trim().slice(0,1200);
      const time = el.querySelector('time')?.getAttribute('datetime') || '';
      if (href && author && !out.some(o => o.href === href))
        out.push({href, author, txt, time});
    });
    window.scrollBy(0, 1400);
    await sleep(1500);
  }
  return JSON.stringify(out.slice(0, 15));
})()"""


@shared_task(name="app.worker.tasks.engagement_ingest_ig.ingest_ig_feed", bind=True, max_retries=0)
def ingest_ig_feed(self):
    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_run())
    run_async(record_ingest_artifact("ingest-ig-feed", result or {}))
    return result


async def _ev(c, expr):
    r = await c.post("/session/evaluate", json={"expression": expr})
    return r.json().get("result")


async def _run():
    import datetime as dt

    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate
    from app.worker._async import task_session

    async with httpx.AsyncClient(base_url=BRIDGE, timeout=60) as c:
        try:
            # Non-forcing start: the shared engagement-browser may be held
            # by another platform — a 409 is "retry later", not a teardown.
            started = await c.post("/session/start", json={"platform": "instagram"})
        except Exception as e:
            return {"skipped": f"browser busy: {type(e).__name__}"}
        if started.status_code >= 400:
            logger.warning("[ig-ingest] bridge refused session start: HTTP %s", started.status_code)
            return {"skipped": f"browser busy: HTTP {started.status_code}"}
        await c.post("/session/navigate", json={"url": "https://www.instagram.com/"})
        await asyncio.sleep(7)
        if (await _ev(c, LOGGED_OUT_JS)) is True:
            # Explicit failure, not "no posts": the shared session is
            # logged out and needs a manual re-login — do NOT loop or
            # restart the browser here.
            logger.warning("[ig-ingest] Instagram browser session is logged out — re-login needed")
            return {"skipped": "instagram session logged out", "new_candidates": 0}
        raw = await _ev(c, EXTRACT_JS)
        posts = js.loads(raw or "[]")

    new = 0
    async with task_session() as db:
        for p in posts:
            href = p.get("href", "")
            sc = href.strip("/").split("/")[-1]
            if not sc or len(sc) < 5:
                continue
            if (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == sc))).scalars().first():
                continue
            try:
                ts = dt.datetime.fromisoformat((p.get("time") or "").replace("Z", "+00:00"))
            except Exception:
                ts = dt.datetime.now(dt.UTC)
            db.add(
                EngagementCandidate(
                    platform="instagram",
                    author_handle=p.get("author", "")[:120],
                    author_name=p.get("author", "")[:120],
                    post_id=sc,
                    post_text=p.get("txt", "")[:1500],
                    posted_at=ts,
                    is_followed=True,
                    is_connection=True,
                )
            )
            new += 1
        await db.commit()
    logger.info("[ig-ingest] %d new candidates", new)
    return {"new_candidates": new}
