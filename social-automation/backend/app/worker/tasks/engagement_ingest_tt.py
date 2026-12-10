"""TikTok hashtag ingestion via the dedicated browser sidecar.

Scrapes hashtag feeds (#serverless etc.) for videos; viral-breakout
candidates (>5k views) get flagged for the human gate as duet/stitch
suggestions. Tags from TIKTOK_TARGET_TAGS; hourly :15/:45 sweep.

Uses tiktok-browser-sidecar:9224 (has_session) — the shared engagement
bridge's TikTok session is logged out and returns the login wall.
post_id stores the canonical ``https://www.tiktok.com/@user/video/<id>``
permalink: bare ``/video/<id>`` URLs 404 and handles are required, so
hrefs whose @handle or numeric video id can't be determined (tag links,
ads, tracking junk) are skipped rather than stored. Older rows stored
``/@user/video/<id>`` — both forms are checked to avoid re-ingesting.

Extraction is two-lane: the DOM card pass (EXTRACT_JS) plus the
SIGI_STATE / __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON blob (STATE_JS) as
fallback — TikTok regularly reshuffles its DOM classes. A login wall,
captcha or empty page produces an explicit skip instead of silent zero
rows.
"""

import asyncio
import json as js
import logging
import os
import re

import httpx
from celery import shared_task

logger = logging.getLogger(__name__)
SIDECAR = os.environ.get("TIKTOK_SIDECAR_URL", "http://tiktok-browser-sidecar:9224")
DEFAULT_TAGS = "serverless,solofounder,ai,smallbusiness,webdev"
TT_ORIGIN = "https://www.tiktok.com"
MAX_POST_ID = 120  # engagement_candidates.post_id is String(120)

_VIDEO = re.compile(r"/@([\w.-]+)/video/(\d+)")
_NOTIFICATION_TEXT = re.compile(
    r"\b(?:liked|commented on|replied to|mentioned|shared)\s+your\s+(?:video|comment|photo|post)\b"
    r"|\bstarted following you\b",
    re.IGNORECASE,
)


def _looks_like_notification(post: dict) -> bool:
    """True for notification-card text leaking into a hashtag scrape.

    TikTok notification cards also link to real videos. When a failed tag
    navigation leaves the browser on the notifications surface, those cards
    look like valid video rows; their text is activity feedback, not post
    copy, and must never become engagement candidates.
    """
    return bool(_NOTIFICATION_TEXT.search((post.get("txt") or "")[:1000]))


# DOM card pass — tolerant to absolute vs relative hrefs, query strings
# and container-class reshuffles; always yields the /@h/video/<id> parts.
EXTRACT_JS = """(() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('a[href*="/video/"]').forEach(a => {
    const href = a.getAttribute('href') || '';
    const m = href.match(/@([^/?\\s]+)\\/video\\/(\\d+)/);
    if (!m || seen.has(m[2])) return;
    seen.add(m[2]);
    const card = a.closest('[data-e2e*=video-item], div[class*=DivItemContainer], div[class*=DivWrapper], li')
      || a.parentElement;
    const txt = ((card && card.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 800);
    const viewsEl = card && card.querySelector(
      '[data-e2e=video-views], [data-e2e*=views], [class*=PlayCount], [class*=play-count], [class*=Count], strong');
    const views = ((viewsEl && viewsEl.innerText) || '').trim();
    out.push({href: '/@' + m[1] + '/video/' + m[2], author: m[1], pid: m[2], txt, views});
  });
  return JSON.stringify(out.slice(0, 15));
})()"""

# JSON-blob fallback — tag-page items live in SIGI_STATE.ItemModule or in
# __UNIVERSAL_DATA_FOR_REHYDRATION__; returns the raw blobs for the
# Python-side parser so DOM-JSON shape drift is handled in one place.
STATE_JS = """(() => {
  const out = [];
  const u = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
  if (u && u.textContent) out.push(u.textContent);
  if (window.SIGI_STATE) { try { out.push(JSON.stringify(window.SIGI_STATE)); } catch (e) {} }
  const s = document.getElementById('SIGI_STATE');
  if (s && s.textContent) out.push(s.textContent);
  return JSON.stringify(out);
})()"""

# Login wall, captcha or verify interstitial — with a dead session every
# sweep used to extract zero rows and look like a quiet tag page.
BLOCKED_JS = """(() => {
  const t = ((document.body && document.body.innerText) || '').slice(0, 5000);
  return location.pathname.startsWith('/login')
    || !!document.querySelector('[class*=captcha], iframe[src*=captcha], #loginContainer, [class*=LoginContainer]')
    || /verify to continue|slide to verify|log in to TikTok|please log in/i.test(t);
})()"""

# A `captcha-verify-container` TUXModal can overlay a fully-loaded,
# logged-in tag page without blocking the DOM (verified 2026-12-06:
# modal up, video links present underneath). Its Close button removes
# it — try that before trusting BLOCKED_JS's wall verdict.
DISMISS_WALL_JS = """(() => {
  const m = document.querySelector('.captcha-verify-container');
  if (!m) return 'none';
  const b = m.querySelector('[aria-label*="lose" i], button[class*="lose" i]')
    || m.querySelector('button');
  if (b) { b.click(); return 'clicked'; }
  m.remove();
  return 'removed';
})()"""

# Ground truth: real video links in the DOM mean the tag page rendered —
# a lingering modal verdict is a false wall, not a dead session.
TAG_VIDEOS_JS = "document.querySelectorAll('a[href*=\"/video/\"]').length"


@shared_task(name="app.worker.tasks.engagement_ingest_tt.ingest_tiktok_tags", bind=True, max_retries=0)
def ingest_tiktok_tags(self):
    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_run())
    run_async(record_ingest_artifact("ingest-tt-tags", result or {}))
    return result


def _views(v: str) -> int:
    m = re.match(r"([\d.]+)\s*([KMB]?)", v or "")
    if not m:
        return 0
    n = float(m.group(1))
    return int(n * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)])


def canonical_video_url(href: str) -> str | None:
    """Canonical ``https://www.tiktok.com/@user/video/<id>`` permalink.

    Works on relative paths, absolute URLs and hrefs carrying tracking
    query params. Returns None when the @handle or the numeric video id
    cannot be determined — tag links, ads and comment anchors are not
    videos and must not become candidates.
    """
    if not href:
        return None
    m = _VIDEO.search(href)
    if not m:
        return None
    url = f"{TT_ORIGIN}/@{m.group(1)}/video/{m.group(2)}"
    return url if len(url) <= MAX_POST_ID else None


def legacy_post_id(href: str) -> str:
    """``/@user/video/<id>`` — the pre-permalink storage form, kept so
    rows ingested before canonicalisation are not re-added."""
    m = _VIDEO.search(href or "")
    return f"/@{m.group(1)}/video/{m.group(2)}" if m else ""


def _state_item(v) -> dict | None:
    """Normalise one video item out of a SIGI/UNIVERSAL JSON node."""
    if not isinstance(v, dict):
        return None
    pid = str(v.get("id") or "")
    if not pid.isdigit():
        return None
    author = v.get("author")
    if isinstance(author, dict):
        author = author.get("uniqueId") or author.get("id")
    if not author:
        author = v.get("authorName") or v.get("uniqueId")
    if not isinstance(author, str) or not author:
        return None
    stats = v.get("stats") or v.get("statsV2") or {}
    views = stats.get("playCount", v.get("playCount", 0)) if isinstance(stats, dict) else 0
    return {
        "href": f"/@{author}/video/{pid}",
        "author": author,
        "pid": pid,
        "txt": str(v.get("desc") or "")[:800],
        "views": str(views or 0),
    }


def _walk_state(node, depth: int = 0):
    """Yield video-item dicts nested anywhere in the rehydration JSON —
    ItemModule maps under SIGI_STATE, itemList/detail objects under
    __UNIVERSAL_DATA_FOR_REHYDRATION__."""
    if depth > 12:
        return
    if isinstance(node, dict):
        item = _state_item(node)
        if item:
            yield item
        for v in node.values():
            yield from _walk_state(v, depth + 1)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_state(v, depth + 1)


def _posts_from_state(raw: str) -> list[dict]:
    """Parse the STATE_JS payload (list of JSON blob strings) into
    extractor-shaped post dicts; unparseable blobs are ignored."""
    try:
        blobs = js.loads(raw or "[]")
    except Exception:
        return []
    posts = []
    for blob in blobs if isinstance(blobs, list) else []:
        try:
            data = js.loads(blob)
        except Exception:
            continue
        posts.extend(_walk_state(data))
    return posts


async def _run():
    import datetime as dt

    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate
    from app.worker._async import task_session

    tags = [t.strip().lstrip("#") for t in os.environ.get("TIKTOK_TARGET_TAGS", DEFAULT_TAGS).split(",") if t.strip()]

    new = 0
    async with httpx.AsyncClient(base_url=SIDECAR, timeout=90) as c:
        try:
            health = (await c.get("/health")).json()
            if not health.get("has_session"):
                return {"skipped": "no-session"}
        except Exception:
            return {"skipped": "sidecar unreachable"}
        async with task_session() as db:
            for tag in tags[:3]:
                tag_url = f"https://www.tiktok.com/tag/{tag}"
                try:
                    browse = await c.post("/browse", json={"url": tag_url})
                except Exception:
                    continue
                if browse.status_code >= 400:
                    logger.warning("[tt-ingest] tag %s navigation refused: HTTP %s", tag, browse.status_code)
                    continue
                final_url = (browse.json() or {}).get("url") or ""
                if f"/tag/{tag}" not in final_url:
                    # Never scrape whatever page the browser happened to be
                    # on before a failed navigation. Notification/profile
                    # surfaces contain video links too, and treating them as
                    # tag results produces noisy candidates and wrong acts.
                    logger.warning("[tt-ingest] tag %s navigation landed on %s — skipping extraction", tag, final_url[:120])
                    continue
                await asyncio.sleep(6)
                r = await c.post("/evaluate", json={"expression": BLOCKED_JS})
                if r.json().get("result") is True:
                    # The captcha modal is often cosmetic on an already
                    # logged-in page — dismiss + re-verify; and if tag
                    # content loaded anyway the wall verdict is false.
                    await c.post("/evaluate", json={"expression": DISMISS_WALL_JS})
                    await asyncio.sleep(3)
                    r = await c.post("/evaluate", json={"expression": BLOCKED_JS})
                    v = await c.post("/evaluate", json={"expression": TAG_VIDEOS_JS})
                    if r.json().get("result") is True and not (v.json().get("result") or 0):
                        # Login wall / captcha — explicit failure, not "no
                        # posts". No point probing the remaining tags.
                        logger.warning("[tt-ingest] tag %s: TikTok session is at a login/captcha wall — re-login needed", tag)
                        return {"skipped": "tiktok session blocked: login-or-captcha wall", "new_candidates": new}
                r = await c.post("/evaluate", json={"expression": EXTRACT_JS})
                try:
                    posts = js.loads(r.json().get("result") or "[]")
                except Exception:
                    posts = []
                if not posts:
                    # DOM pass empty — the JSON state blobs usually still
                    # carry the tag items.
                    r = await c.post("/evaluate", json={"expression": STATE_JS})
                    posts = _posts_from_state(r.json().get("result"))
                if not posts:
                    logger.warning("[tt-ingest] tag %s: 0 posts extracted (possible DOM change or empty tag page)", tag)
                seen_pids = set()
                for p in posts:
                    if _looks_like_notification(p):
                        logger.info("[tt-ingest] tag %s: dropped notification-card noise", tag)
                        continue
                    pid = canonical_video_url(p.get("href", "") or f"/@{p.get('author') or ''}/video/{p.get('pid') or ''}")
                    if not pid or pid in seen_pids:
                        continue
                    seen_pids.add(pid)
                    keys = [pid]
                    if legacy := legacy_post_id(p.get("href", "")):
                        keys.append(legacy)
                    if (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id.in_(keys)))).scalars().first():
                        continue
                    views = _views(p.get("views", ""))
                    cand = EngagementCandidate(
                        platform="tiktok",
                        author_handle=(p.get("author") or "")[:120],
                        author_name=(p.get("author") or "")[:120],
                        post_id=pid,
                        post_text=p.get("txt", "")[:1200],
                        posted_at=dt.datetime.now(dt.UTC),
                        is_followed=False,
                        is_connection=False,
                        meta_data={"views": views, "viral": views >= 5000, "source_tag": tag},
                    )
                    db.add(cand)
                    new += 1
            await db.commit()
    logger.info("[tt-ingest] %d new candidates", new)
    return {"new_candidates": new}
