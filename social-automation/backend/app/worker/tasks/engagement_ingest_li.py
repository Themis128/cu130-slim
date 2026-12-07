"""LinkedIn feed ingestion via browser sidecar → engagement_candidates.

The LinkedIn API cannot read personal feeds — the linkedin-browser-sidecar
(logged-in session) calls the in-session Voyager feed API
(`/voyager/api/feed/updatesV2`) which returns structured JSON: post URN,
actor name, author line ("Name • 2nd" vs "N followers"), age label, and
commentary text. This replaced the old DOM scrape (2026-11-23): Linked's
new feed markup is obfuscated (cfsk* classes, no data-urn), so the scrape
silently produced zero candidates.

Respects the sidecar's own rate-limit cooldown (checks /health first).
"""

import asyncio
import logging
import os
import random
import re

import httpx
from celery import shared_task

logger = logging.getLogger(__name__)

SIDECAR = "http://linkedin-browser-sidecar:9225"

# Runs inside the logged-in linkedin.com page — voyager needs the session
# cookies + JSESSIONID csrf-token header.
FETCH_JS = """(async()=>{
  const csrf=(document.cookie.match(/JSESSIONID="?([^";]+)/)||[])[1]||"";
  const r=await fetch("/voyager/api/feed/updatesV2?count=25&q=chronFeed&start=0",
    {headers:{"csrf-token":csrf}});
  const d=await r.json();
  return JSON.stringify((d.elements||[]).map(el=>({
    urn: el.entityUrn||"",
    share: (el.updateMetadata&&el.updateMetadata.shareUrn)||"",
    actor: (el.actor&&el.actor.name&&el.actor.name.text)||"",
    who: (el.actor&&el.actor.description&&el.actor.description.text)||"",
    nav: (el.actor&&el.actor.navigationContext&&el.actor.navigationContext.accessibilityText)||"",
    // The author's vanity slug rides inside miniProfile attrs on the actor's
    // name/image — NOT navigationContext (which links the group/company
    // container for group posts). header/resharedUpdate hold OTHER people,
    // so they must stay out of this scan.
    slug: (((((el.actor&&el.actor.name&&el.actor.name.attributes)||[])
      .concat(((el.actor&&el.actor.image&&el.actor.image.attributes)||[]))
      .map(a=>a.miniProfile&&a.miniProfile.publicIdentifier).filter(Boolean))[0])||""),
    age: (el.actor&&el.actor.subDescription&&el.actor.subDescription.text)||"",
    // Array.from slices by code point — a raw .slice() can split a UTF-16
    // surrogate pair and Postgres rejects the lone surrogate on insert.
    text: Array.from(((el.commentary&&el.commentary.text&&el.commentary.text.text)||"")).slice(0,1500).join("")
  })));
})()"""

_POST_URN_RE = re.compile(r"urn:li:(?:share|ugcPost|activity):\d+")
_DEGREE_RE = re.compile(r"•\s*(\d(?:st|nd|rd|th)|out)\b")
_AGE_RE = re.compile(r"(\d+)\s*([mhdw])")
_AGE_UNIT = {"m": 60, "h": 3600, "d": 86400, "w": 604800}

# Posts authored by us must never become engagement candidates.
_OWN_NAMES = ("themistoklis", "baltzakis", "cloudless")
_PROFILE_NAV_RE = re.compile(r"View (.+?)'s profile")


def _author(p: dict) -> str | None:
    """Display name of a *person* author, else None (company/group/sponsored).

    Voyager gives two author signals: `who` is the headline/description
    ("Harry Ratcliffe • 2nd" for connections, a job title otherwise) and `nav`
    is the navigation label ("View X's profile" for profile posts, "View
    company:/View group:" for org/group containers). Person-authored posts
    always resolve through one of those two; anything else is skipped.
    """
    nav = p.get("nav") or ""
    who = p.get("who") or ""
    m = _PROFILE_NAV_RE.search(nav)
    if m:
        return m.group(1).strip()
    if "•" in who or re.search(r"\b\d+(st|nd|rd|th)\b", who):
        return who.split("•")[0].strip()
    return None


def _post_id(p: dict) -> str | None:
    """Canonical post URN for dedup + engagement actions."""
    share = p.get("share") or ""
    if share.startswith("urn:li:share:") or share.startswith("urn:li:ugcPost:"):
        return share
    m = _POST_URN_RE.search(p.get("urn") or "")
    return m.group(0) if m else None


def _age_seconds(label: str) -> float:
    m = _AGE_RE.search(label or "")
    return int(m.group(1)) * _AGE_UNIT[m.group(2)] if m else 0.0


@shared_task(name="app.worker.tasks.engagement_ingest_li.ingest_linkedin_feed", bind=True, max_retries=0)
def ingest_linkedin_feed(self):
    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_run())
    run_async(record_ingest_artifact("ingest-li-feed", result or {}))
    return result


async def _run():
    import json as js
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate
    from app.worker._async import task_session

    try:
        async with _LISurface() as s:
            raw = await s.eval_expr(FETCH_JS)
        posts = js.loads(raw) if isinstance(raw, str) else (raw or [])
    except RuntimeError as e:
        return {"skipped": str(e)}

    new = 0
    seen_types = {"person": 0, "skipped": 0}
    async with task_session() as db:
        for p in posts:
            pid = _post_id(p)
            # Sponsored/promoted posts are ads — never engage them.
            if "sponsoredContentV2" in (p.get("urn") or "") or (p.get("age") or "").startswith("Promoted"):
                seen_types["skipped"] += 1
                continue
            author = _author(p)
            # Drop lone UTF-16 surrogates — asyncpg/Postgres rejects them.
            text = (p.get("text") or "").strip().encode("utf-8", "ignore").decode("utf-8")
            if author:
                author = author.encode("utf-8", "ignore").decode("utf-8")
            if not pid or len(text) < 30 or not author:
                seen_types["skipped"] += 1
                continue
            if any(n in author.lower() for n in _OWN_NAMES):
                seen_types["skipped"] += 1
                continue
            if (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == pid))).scalars().first():
                continue
            age = _age_seconds(p.get("age", ""))
            # ICP registry — the "who can buy" layer. Voyager's `who`
            # (actor.description) is "Name • 2nd" for connections, a bare
            # job title otherwise; `actor` (actor.name) is the display name.
            who = p.get("who") or ""
            dm = _DEGREE_RE.search(who)
            degree = dm.group(1) if dm else ""
            headline = _DEGREE_RE.sub("", who).strip().rstrip("• ").strip()
            if headline.lower() == author.lower():
                headline = ""
            raw_actor = (p.get("actor") or "").strip()
            if not headline and raw_actor and raw_actor.lower() != author.lower():
                headline = raw_actor
            slug = (p.get("slug") or "").strip()[:160]
            from app.services.engagement import upsert_linkedin_prospect

            try:
                prospect = await upsert_linkedin_prospect(author, headline, degree, db, profile_slug=slug)
            except Exception:
                prospect = None  # registry bookkeeping never blocks ingest
            is_conn = degree == "1st"
            db.add(
                EngagementCandidate(
                    platform="linkedin",
                    author_handle=author[:120],
                    author_name=author[:120],
                    post_id=pid[:120],
                    post_text=text[:1500],
                    posted_at=datetime.now(UTC) - timedelta(seconds=age),
                    is_connection=is_conn,
                    is_followed=True,
                    meta_data={
                        "source": "voyager-feed",
                        "actor": raw_actor[:120],
                        "degree": degree,
                        "headline": headline[:300],
                        "prospect_handle": (prospect or {}).get("handle", ""),
                        "profile_slug": slug,
                        "icp_score": (prospect or {}).get("icp_score", 0.0),
                    },
                )
            )
            new += 1
            seen_types["person"] += 1
        await db.commit()
    logger.info("[li-ingest] %d new candidates (%s)", new, seen_types)
    return {"new_candidates": new, **seen_types}


# ---------------------------------------------------------------------------
# ICP prospect scout + warm-up lane
#
# The feed only surfaces who the algorithm chooses — mostly educators and
# influencers, ~0 buyer titles. The scout seeds the registry from LinkedIn
# people-search (structured voyager JSON, not DOM), then the warm-up task
# visits top prospects' activity pages and seeds like-candidates so
# signals.engaged accrues toward the warm-invite threshold.
# ---------------------------------------------------------------------------

_SCOUT_CURSOR_KEY = "li_outreach:scout_cursor"

# voyager people-search — returns elements[].items[].itemUnion.entityResult
# with title (name), primarySubtitle (headline), secondarySubtitle (place),
# badgeText ("• 2nd") and navigationUrl (/in/<slug>). Verified live.
_SEARCH_URL = (
    "/voyager/api/search/dash/clusters?count=10&decorationId="
    "com.linkedin.voyager.dash.deco.search.SearchClusterCollection-175"
    "&origin=SWITCH_SEARCH_VERTICAL&q=all&query="
    "(flagshipSearchIntent:SEARCH_SRP,keywords:{kw},"
    "queryParameters:(resultType:List(PEOPLE)))"
)

# /debug/eval wraps expr as an async function body — statements + return.
_SEARCH_JS = """
const csrf=(document.cookie.match(/JSESSIONID="?([^";]+)/)||[])[1]||"";
const r=await fetch(SEARCH_URL_PLACEHOLDER,{headers:{"csrf-token":csrf}});
if (r.status!==200) return JSON.stringify({error:"search_"+r.status});
const d=await r.json();
const out=[];
for (const el of (d.elements||[])) {
  for (const it of (el.items||[])) {
    const e=(it.itemUnion||{}).entityResult;
    if (!e) continue;
    const m=(e.navigationUrl||"").match(/\\/in\\/([^\\/?#]+)/);
    if (!m) continue;
    out.push({
      slug:m[1],
      name:(e.title&&e.title.text)||"",
      headline:(e.primarySubtitle&&e.primarySubtitle.text)||"",
      location:(e.secondarySubtitle&&e.secondarySubtitle.text)||"",
      badge:(e.badgeText&&e.badgeText.text)||""
    });
  }
}
return JSON.stringify(out.slice(0,25));
"""

# Post URNs + text off a profile's /recent-activity/all/ page. The page is
# chronological, so returned order is freshest-first. Text lets warm-up
# candidates ground real comment drafts (empty text caps the plan at like).
_ACTIVITY_JS = """
const seen = new Map();
document.querySelectorAll("[data-urn]").forEach(el => {
  const u = el.getAttribute("data-urn");
  if (!u || !u.match(/^urn:li:(activity|share|ugcPost):\\d+$/)) return;
  if (seen.has(u)) return;
  const t = el.querySelector(".update-components-text, .feed-shared-update-v2__description, .break-words") || el;
  seen.set(u, Array.from((t.innerText||"").trim()).slice(0,600).join(""));
});
document.querySelectorAll("a[href]").forEach(a => {
  const m = a.href.match(/urn:li:(activity|share|ugcPost):\\d+/);
  if (m && !seen.has(m[0])) seen.set(m[0], "");
});
return JSON.stringify([...seen.entries()].map(([urn,text]) => ({urn,text})).slice(0,6));
"""

_BADGE_DEGREE_RE = re.compile(r"(1st|2nd|3rd)")


class _LISurface:
    """Pick the healthiest LinkedIn JS-eval surface for read-only fetches.

    Bridge first — browser-novnc mints its own session, so in-page voyager
    calls run under the same fingerprint/UA that holds ``li_at``. A
    session transplanted into the sidecar gets revoked server-side when
    exercised under the sidecar's mismatched fingerprint (LinkedIn reads
    one ``li_at`` under two browser identities as session hijacking — the
    2026-12-07 purge storm, ~40min token TTL). The sidecar stays as
    fallback for when the bridge is dead or busy on another platform.

    ``LI_SCOUT_SURFACE`` — ``sidecar-first`` flips the order (rollback
    valve); ``sidecar``/``bridge`` isolate one surface (kill switches).
    """

    def __init__(self) -> None:
        self.surface = ""
        self._c: httpx.AsyncClient | None = None
        self._bs = None
        self._bridge = None

    async def __aenter__(self):
        order = {
            "sidecar": ["sidecar"],
            "bridge": ["bridge"],
            "sidecar-first": ["sidecar", "bridge"],
        }.get(os.getenv("LI_SCOUT_SURFACE", ""), ["bridge", "sidecar"])
        reasons = []
        for surface in order:
            ok = await (self._try_bridge() if surface == "bridge" else self._try_sidecar())
            if not ok:
                self.surface = surface
                return self
            reasons.append(f"{surface}:{ok}")
        raise RuntimeError("+".join(reasons) or "no_linkedin_surface")

    async def _try_bridge(self) -> str:
        bs = None
        try:
            from app.core.config import get_settings
            from app.services.browser_bridge import BrowserBridgeClient
            from app.services.browser_orchestrator import BrowserSession

            bridge = BrowserBridgeClient(get_settings().BROWSER_BRIDGE_URL, platform="linkedin")
            bs = BrowserSession("linkedin", bridge, max_wait=20)
            b = await bs.__aenter__()
            url = await self._bridge_url(b)
            if "linkedin.com" not in url:
                await b.navigate("https://www.linkedin.com/feed/")
                await asyncio.sleep(6)
                url = await self._bridge_url(b)
            if any(w in url for w in ("/login", "checkpoint", "authwall")):
                await bs.__aexit__(None, None, None)
                return "login_wall"
            self._bs, self._bridge = bs, b
            return ""
        except Exception as e:
            if bs:
                await bs.__aexit__(None, None, None)
            return type(e).__name__

    @staticmethod
    async def _bridge_url(b) -> str:
        probe = await b.evaluate("location.href")
        return str((probe.get("result") if isinstance(probe, dict) else probe) or "")

    async def _try_sidecar(self) -> str:
        c = httpx.AsyncClient(base_url=SIDECAR, timeout=90)
        try:
            h = (await c.get("/health")).json()
        except Exception:
            from app.services import stack_ops

            if not await stack_ops.wake("linkedin-browser-sidecar"):
                await c.aclose()
                return "unreachable"
            try:
                h = (await c.get("/health")).json()
            except Exception as e:
                await c.aclose()
                return f"unreachable:{type(e).__name__}"
        if h.get("rate_limited"):
            await c.aclose()
            return "rate_limited"
        if not h.get("has_session"):
            await c.aclose()
            return "no_session"
        self._c = c
        return ""

    async def eval_body(self, body: str, timeout: float = 60):
        """Run a JS function body (statements + return) in the live page."""
        if self.surface == "bridge":
            r = await self._bridge.evaluate(f"(async()=>{{{body}}})()")
            return r.get("result", r)
        assert self._c is not None
        r = await self._c.post("/debug/eval", json={"expr": body}, timeout=timeout)
        p = r.json()
        return p.get("value") or p.get("result")

    async def eval_expr(self, expr: str, timeout: float = 90):
        """Run a complete JS expression (IIFE) in the live page."""
        if self.surface == "bridge":
            r = await self._bridge.evaluate(expr)
            return r.get("result", r)
        assert self._c is not None
        r = await self._c.post("/debug/eval", json={"script": expr}, timeout=timeout)
        p = r.json()
        return p.get("value") or p.get("result")

    async def __aexit__(self, *exc):
        if self._c:
            await self._c.aclose()
        if self._bs:
            await self._bs.__aexit__(None, None, None)


async def _sidecar_client():
    """Health gate shared by scout/warmup — returns (client, skip_reason)."""
    c = httpx.AsyncClient(base_url=SIDECAR, timeout=90)
    try:
        h = (await c.get("/health")).json()
    except Exception:
        from app.services import stack_ops

        if not await stack_ops.wake("linkedin-browser-sidecar"):
            await c.aclose()
            return None, "sidecar unreachable"
        try:
            h = (await c.get("/health")).json()
        except Exception as e:
            await c.aclose()
            return None, f"sidecar unreachable: {type(e).__name__}"
    if h.get("rate_limited"):
        await c.aclose()
        return None, "rate_limited"
    if not h.get("has_session"):
        await c.aclose()
        return None, "no_session"
    return c, ""


@shared_task(name="app.worker.tasks.engagement_ingest_li.scout_linkedin_prospects", bind=True, max_retries=0)
def scout_linkedin_prospects(self):
    from app.worker._async import run_async

    return run_async(_scout())


async def _scout(count: int = 3) -> dict:
    """People-search voyager API → seed ICP prospects into the registry."""
    import json as js
    from urllib.parse import quote, unquote

    from sqlalchemy import select  # noqa: F401 — keeps parity with _run imports

    from app.services.engagement import upsert_linkedin_prospect
    from app.services.linkedin_invite_outreach import SEARCH_KEYWORDS, _redis
    from app.worker._async import task_session

    try:
        async with _LISurface() as s:
            r = await _redis()
            try:
                cursor = int(await r.get(_SCOUT_CURSOR_KEY) or 0)
            finally:
                await r.aclose()
            new = refreshed = 0
            async with task_session() as db:
                for i in range(count):
                    kw = SEARCH_KEYWORDS[(cursor + i) % len(SEARCH_KEYWORDS)]
                    expr = _SEARCH_JS.replace("SEARCH_URL_PLACEHOLDER", js.dumps(_SEARCH_URL.format(kw=quote(kw))))
                    try:
                        raw = await s.eval_body(expr)
                    except Exception as exc:
                        logger.info("[li-scout] eval transport error: %s", str(exc)[:120])
                        continue
                    rows = js.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(rows, dict):
                        logger.info("[li-scout] search returned %s", str(rows)[:120])
                        continue
                    for row in rows or []:
                        dm = _BADGE_DEGREE_RE.search(row.get("badge") or "")
                        degree = dm.group(1) if dm else ""
                        # non-ASCII names arrive percent-encoded in navigationUrl
                        slug = unquote((row.get("slug") or "")[:160])
                        try:
                            p = await upsert_linkedin_prospect(
                                (row.get("name") or "")[:160],
                                (row.get("headline") or "")[:400],
                                degree,
                                db,
                                profile_slug=slug,
                                geo=(row.get("location") or "")[:80],
                                extra_signals={"source": "search", "kw": kw[:60], "geo": (row.get("location") or "")[:80]},
                            )
                        except Exception:
                            continue
                        if p:
                            new += int(p["is_new"])
                            refreshed += int(not p["is_new"])
                    await asyncio.sleep(random.uniform(2.0, 4.0))
                await db.commit()
            r = await _redis()
            try:
                await r.set(_SCOUT_CURSOR_KEY, cursor + count)
            finally:
                await r.aclose()
            logger.info("[li-scout] %d new + %d refreshed prospects (%s)", new, refreshed, s.surface)
            return {"new": new, "refreshed": refreshed, "surface": s.surface}
    except RuntimeError as e:
        return {"skipped": str(e)}


@shared_task(name="app.worker.tasks.engagement_ingest_li.warm_linkedin_prospects", bind=True, max_retries=0)
def warm_linkedin_prospects(self):
    from app.worker._async import run_async

    return run_async(_warmup())


async def _warmup(count: int = 0, posts_per: int = 0) -> dict:
    """Seed candidates from top ICP prospects' recent posts.

    Each prospect's /recent-activity/all/ page yields real post URNs plus
    their text — inserted as candidates, they flow through score→queue→
    dispatch. The freshest post keeps a mild freshness score (and icp>=4
    prospects earn a comment via ENGAGE_ICP_COMMENT_FLOOR); older posts
    stay in like range. Every act bumps signals.engaged toward the
    warm-invite threshold. Sizing via ENGAGE_WARMUP_PROSPECTS /
    ENGAGE_WARMUP_POSTS (defaults 8 / 3).
    """
    import os

    count = count or int(os.environ.get("ENGAGE_WARMUP_PROSPECTS", "8"))
    posts_per = posts_per or int(os.environ.get("ENGAGE_WARMUP_POSTS", "3"))
    import json as js
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate, LinkedinProspect
    from app.services.linkedin_invite_outreach import _WARM_ENGAGE_THRESHOLD
    from app.worker._async import task_session

    c, why = await _sidecar_client()
    if c is None:
        return {"skipped": why}
    try:
        seeded = 0
        targets = []
        async with task_session() as db:
            rows = (
                (
                    await db.execute(
                        select(LinkedinProspect).where(
                            LinkedinProspect.degree.in_(["2nd", "3rd"]),
                            LinkedinProspect.profile_slug != "",
                            LinkedinProspect.icp_score >= 3.0,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for p in sorted(rows, key=lambda x: x.icp_score, reverse=True):
                sig = p.signals or {}
                if int(sig.get("engaged", 0)) < _WARM_ENGAGE_THRESHOLD and not sig.get("invited_at"):
                    targets.append(p)
                if len(targets) >= count:
                    break
            for p in targets:
                try:
                    await c.post(
                        "/debug/navigate",
                        json={"url": f"https://www.linkedin.com/in/{p.profile_slug}/recent-activity/all/"},
                        timeout=75,
                    )
                    await asyncio.sleep(random.uniform(3.0, 5.0))
                    res = await c.post("/debug/eval", json={"expr": _ACTIVITY_JS}, timeout=45)
                except Exception as exc:
                    logger.info("[li-warm] %s scrape error: %s", p.profile_slug, str(exc)[:120])
                    continue
                raw = res.json().get("value") or res.json().get("result") or "[]"
                urns = js.loads(raw) if isinstance(raw, str) else raw
                for i, item in enumerate((urns or [])[:posts_per]):
                    urn = (item.get("urn") or "") if isinstance(item, dict) else str(item or "")
                    text = (item.get("text") or "") if isinstance(item, dict) else ""
                    # Drop lone UTF-16 surrogates — asyncpg rejects them.
                    text = text.strip().encode("utf-8", "ignore").decode("utf-8")[:1500]
                    if not urn:
                        continue
                    exists = (await db.execute(select(EngagementCandidate).where(EngagementCandidate.post_id == urn[:120]))).scalars().first()
                    if exists:
                        continue
                    db.add(
                        EngagementCandidate(
                            platform="linkedin",
                            author_handle=(p.name or p.handle)[:120],
                            author_name=(p.name or p.handle)[:120],
                            post_id=urn[:120],
                            post_text=text,
                            # First (freshest) post keeps a mild freshness
                            # bonus; the rest are backdated into like range.
                            posted_at=datetime.now(UTC) - timedelta(hours=5 if i == 0 else 26),
                            is_connection=False,
                            is_followed=False,
                            meta_data={
                                "source": "prospect-warmup",
                                "prospect_handle": p.handle,
                                "profile_slug": p.profile_slug,
                                "degree": p.degree,
                                "headline": (p.headline or "")[:300],
                                "icp_score": p.icp_score,
                            },
                        )
                    )
                    seeded += 1
                await asyncio.sleep(random.uniform(2.0, 4.0))
            await db.commit()
        logger.info("[li-warm] seeded %d like candidates across %d prospects", seeded, len(targets))
        return {"seeded": seeded, "prospects": len(targets)}
    finally:
        await c.aclose()
