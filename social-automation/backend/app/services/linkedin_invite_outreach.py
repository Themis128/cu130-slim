"""LinkedIn personal-profile invite outreach — daily small-batch sender.

Drives the linkedin-browser-sidecar (:9225) people-search + /connect
voyager endpoint to send a handful of connection invites per day to
profiles matching SocialAuto-relevant keywords (SMB owners, social
media marketers — the audience for the platform-guides content).

Safety contract (linkedin-session-discipline rule):
- Sidecar session only — never triggers a fresh credential login.
- Tiny daily volume (default 5) with randomized 30-90s pacing.
- Dedupe via Redis set so a profile is never re-invited by us.
- Every send goes through /connect which itself reports
  already_connected / PENDING / RATE_LIMITED — those are honored,
  never retried aggressively.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import types
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# ICP = Greek SMB owners/GMs — buyers of the Cloudless "Full Digital
# Department" audit (LINKEDIN_STRATEGY.md). People-search has no geo
# param on this lane, so geography is carried in the keywords.
SEARCH_KEYWORDS = [
    "small business owner Greece",
    "company founder Athens Greece",
    "managing director Greece SME",
    "hotelier owner Greece",
    "ecommerce owner Greece",
    "ιδιοκτήτης επιχείρησης",
    "γενικός διευθυντής εταιρεία",
]

_INVITE_NOTE = "Hi — I help Greek SMBs run their whole digital presence without hiring an IT department. Happy to connect and compare notes."
# Warm invites land on people whose posts we already engaged — the ask is
# recognition, not cold outreach (engage-then-connect rule).
_WARM_INVITE_NOTE = (
    "Hi — I've been enjoying your posts. I help Greek SMBs run their whole digital presence without hiring an IT department — would love to connect."
)
# One-line thank-you sent when a warm invite is accepted (degree flips to
# 1st at the next ingest/scout refresh). /messages/profile/send only
# reaches 1st-degree contacts — the degree check above guarantees that.
_THANK_YOU_DM = (
    "Thanks for connecting! If keeping your digital presence running ever "
    "feels heavier than it should — that's exactly what I help Greek SMBs "
    "with at cloudless.gr. Always happy to swap notes."
)
# LinkedIn invite notes cap at 200 chars on free accounts.
_NOTE_MAX = 200
# Member acts required before a non-connection prospect earns an invite.
_WARM_ENGAGE_THRESHOLD = 2

_SENT_KEY = "li_outreach:sent"
_SENT_TTL = 60 * 60 * 24 * 180  # 180 days

# slug -> {name, degree} captured by _scrape_slugs — lets cold invites
# register real-name prospect rows that join later feed ingest.
_SLUG_META: dict[str, dict] = {}
# Cap on per-run dry_run degree probes for invited-not-accepted rows.
_ACCEPT_PROBE_MAX = 5

# Cold-lane ICP gate: candidates whose captured headline scores below this
# on the Greek-SMB buyer classifier are skipped before /connect. Meta-less
# candidates pass — the search keyword already pre-filtered them; the gate
# only rejects what it can actually measure.
_COLD_MIN_ICP = float(os.environ.get("LINKEDIN_INVITE_COLD_MIN_ICP", "1.0"))


def _cold_fit(slug: str) -> bool:
    """ICP gate for cold invites — judge only on measured headline data."""
    from app.services.engagement import icp_score

    meta = _SLUG_META.get(slug) or {}
    if not meta.get("headline"):
        return True
    return icp_score(meta["headline"], meta.get("name") or "") >= _COLD_MIN_ICP


async def _keyword_order() -> list[str]:
    """Rank SEARCH_KEYWORDS by live invite→acceptance conversion.

    Exploit: keywords whose invitees accepted most rank first. Explore:
    untested keywords get a neutral 0.5 prior so they outrank proven-zero
    keywords; among ties the least-invited keyword leads. Falls back to the
    static list when the registry can't be read.
    """
    try:
        from sqlalchemy import select

        from app.db.session import async_session_maker
        from app.models.engagement import LinkedinProspect

        async with async_session_maker() as db:
            rows = (await db.execute(select(LinkedinProspect.signals))).scalars().all()
        per_kw: dict[str, dict] = {}
        for sig in rows:
            sig = sig or {}
            kw = sig.get("invite_keyword")
            if not kw:
                continue
            s = per_kw.setdefault(kw, {"invited": 0, "accepted": 0})
            s["invited"] += 1
            if sig.get("accepted_at"):
                s["accepted"] += 1
    except Exception as exc:
        logger.info("[li-invite] keyword stats unreadable, static order: %s", str(exc)[:120])
        return list(SEARCH_KEYWORDS)

    def rank(kw: str):
        s = per_kw.get(kw) or {"invited": 0, "accepted": 0}
        rate = s["accepted"] / s["invited"] if s["invited"] else 0.5
        return (rate, -s["invited"])

    return sorted(SEARCH_KEYWORDS, key=rank, reverse=True)


def _base_url() -> str:
    return get_settings().LINKEDIN_BROWSER_SIDECAR_URL


async def _post(
    path: str,
    payload: dict[str, Any],
    timeout: float = 90.0,
    allow_error: bool = False,
) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=_base_url(), timeout=timeout) as c:
        r = await c.post(path, json=payload)
        try:
            body = r.json()
        except Exception:
            body = {"raw": r.text[:300]}
        if r.status_code >= 400 and not allow_error:
            raise RuntimeError(f"sidecar {path} -> {r.status_code}: {str(body)[:300]}")
        return body


async def _get(path: str, timeout: float = 30.0) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=_base_url(), timeout=timeout) as c:
        r = await c.get(path)
        r.raise_for_status()
        return r.json()


async def _send_invite(vanity: str, note: str | None) -> dict[str, Any]:
    """POST /connect, falling back to a plain invite when LinkedIn's
    custom-message quota is exhausted (CUSTOM_INVITE_LIMIT_REACHED) —
    the connection itself outranks the note. Marks note_dropped so the
    caller can record which form actually went out."""
    res = await _post(
        "/connect",
        {"vanity": vanity, "note": note or "", "visit": False},
        timeout=120.0,
        allow_error=True,
    )
    if note and "CUSTOM_INVITE_LIMIT" in str(res.get("error", "")):
        res = await _post(
            "/connect",
            {"vanity": vanity, "visit": False},
            timeout=120.0,
            allow_error=True,
        )
        res.setdefault("note_dropped", True)
    return res


async def _redis():
    import redis.asyncio as aioredis

    return aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)


async def _session_ok() -> bool:
    try:
        # /session runs a live feed nav + DOM check — 40-60s on a warming
        # browser; the 30s default silently skipped invite runs.
        s = await _get("/session", timeout=90.0)
        return bool(s.get("has_session") or s.get("logged_in"))
    except Exception:
        return False


async def _scrape_slugs(keyword: str, limit: int = 25) -> list[str]:
    """People-search scrape: navigate + extract /in/<slug>/ profile links."""
    url = f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(keyword)}&origin=SWITCH_SEARCH_VERTICAL"
    await _post("/debug/navigate", {"url": url}, timeout=75.0)
    await asyncio.sleep(random.uniform(2.0, 4.0))
    # /debug/eval wraps expr as `(async () => { <expr> })()` — it must be a
    # function body ending in `return`, not a self-invoking expression.
    expr = r"""
    const seen = new Map();
    document.querySelectorAll('a[href*="/in/"]').forEach(a => {
      const m = a.href.match(/\/in\/([^\/?#]+)/);
      if (!m) return;
      const name = (a.innerText || a.getAttribute('aria-label') || '')
        .split('\n').map(s => s.trim()).filter(Boolean)[0] || '';
      const card = a.closest('li, .entity-result, .reusable-search__result-container, div[data-chameleon-result-urn]') || a.parentElement;
      const cardText = card ? (card.innerText || '') : '';
      const dm = cardText.match(/\b(1st|2nd|3rd)\b/);
      // Headline rides the card's primary-subtitle line ("Owner at X",
      // "Managing Director | Y") — the input to the cold-lane ICP gate.
      const subSel = '.entity-result__primary-subtitle, .reusable-search__subtitle, [class*="primary-subtitle"]';
      const subEl = card && card.querySelector ? card.querySelector(subSel) : null;
      const head = subEl ? (subEl.innerText || '').trim() : '';
      const prev = seen.get(m[1]);
      // Prefer the anchor carrying the person's name over the bare photo
      // link — first-seen wins unless it has no name and this one does.
      if (!prev || (!prev.n && name)) {
        const keep = prev || {};
        seen.set(m[1], { s: m[1], n: name || keep.n || '', d: dm ? dm[1] : keep.d || '', h: head || keep.h || '' });
      }
    });
    return [...seen.values()].slice(0, LIMIT_PLACEHOLDER);
    """.replace("LIMIT_PLACEHOLDER", str(limit))
    res = await _post("/debug/eval", {"expr": expr}, timeout=45.0)
    val = res.get("value") or res.get("result") or []
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            val = []
    slugs: list[str] = []
    for item in val:
        if isinstance(item, str):
            if item:
                slugs.append(item)
        elif isinstance(item, dict) and item.get("s"):
            slugs.append(item["s"])
            _SLUG_META[item["s"]] = {
                "name": item.get("n") or "",
                "degree": item.get("d") or "",
                "headline": item.get("h") or "",
                "kw": keyword,
            }
    return slugs[:limit]


async def _warm_targets(sent_set: set, limit: int) -> list:
    """Registry prospects who earned a warm invite (engage-then-connect).

    Criteria: not connected (2nd/3rd/out), profile slug captured at ingest,
    signals.engaged >= threshold, icp_score >= 3 (buyer-tier title), and
    never invited before.
    """
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.engagement import LinkedinProspect

    try:
        async with async_session_maker() as db:
            rows = (
                (
                    await db.execute(
                        select(LinkedinProspect).where(
                            LinkedinProspect.degree.in_(["2nd", "3rd", "out"]),
                            LinkedinProspect.profile_slug != "",
                            LinkedinProspect.icp_score >= 3.0,
                        )
                    )
                )
                .scalars()
                .all()
            )
            out = []
            for p in rows:
                sig = p.signals or {}
                if int(sig.get("engaged", 0)) >= _WARM_ENGAGE_THRESHOLD and not sig.get("invited_at") and p.profile_slug not in sent_set:
                    out.append(p)
            # highest-ICP first
            out.sort(key=lambda p: p.icp_score, reverse=True)
            return out[:limit]
    except Exception as exc:
        logger.warning("warm invite target query failed: %s", exc)
        return []


async def _warm_note(p) -> str:
    """Personalised warm-invite note (<=_NOTE_MAX chars) grounded in the
    most recent prospect post we actually acted on — recognition of real
    engagement, not a generic pitch. Falls back to _WARM_INVITE_NOTE."""
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.engagement import EngagementAction, EngagementCandidate

    post_text = ""
    try:
        async with async_session_maker() as db:
            post_text = (
                await db.execute(
                    select(EngagementCandidate.post_text)
                    .join(EngagementAction, EngagementAction.target_post_id == EngagementCandidate.post_id)
                    .where(
                        EngagementAction.status == "acted",
                        EngagementCandidate.meta_data["prospect_handle"].astext == p.handle,
                        EngagementCandidate.post_text != "",
                    )
                    .order_by(EngagementAction.acted_at.desc())
                    .limit(1)
                )
            ).scalar() or ""
    except Exception as exc:
        logger.info("warm note lookup failed for %s: %s", p.handle, exc)

    first = (p.name or "").split()[0].strip(",") if p.name else ""
    greet = f"Hi {first}" if first else "Hi"
    if post_text:
        snip = re.sub(r"(#\S+|https?://\S+)", "", post_text)
        snip = re.sub(r"\s+", " ", snip).strip()[:48].rsplit(" ", 1)[0].strip(' .,!?"“”')
        if len(snip.split()) >= 3:
            note = (
                f'{greet} — enjoyed your post about "{snip}…". '
                "I help Greek SMBs run their whole digital presence — happy to connect."
            )
            if len(note) <= _NOTE_MAX:
                return note
    # Personalised greeting alone beats the anonymous default.
    if first:
        named = _WARM_INVITE_NOTE.replace("Hi —", f"{greet} —", 1)
        return named[:_NOTE_MAX]
    return _WARM_INVITE_NOTE


async def _check_accepted() -> list:
    """Stamp accepted_at on invited prospects whose degree flipped to 1st
    (seen via feed ingest or scout refresh) and send the thank-you DM —
    /messages/profile/send only works for 1st-degree, so the flip is both
    the signal and the permission.
    """
    from datetime import UTC, datetime

    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.engagement import LinkedinProspect

    accepted = []
    probes: list = []
    try:
        async with async_session_maker() as db:
            rows = (await db.execute(select(LinkedinProspect).where(LinkedinProspect.degree == "1st"))).scalars().all()
            for p in rows:
                sig = dict(p.signals or {})
                if sig.get("invited_at") and not sig.get("accepted_at"):
                    sig["accepted_at"] = datetime.now(UTC).isoformat()
                    p.signals = sig
                    accepted.append(p)
            if accepted:
                await db.commit()
            # Cold-lane acceptances: invited prospects whose row never gets
            # a degree flip because feed ingest may not resurface them.
            # /connect dry_run+visit:false resolves the member via the
            # identity API (no profile nav) and reports already_connected.
            pending = (
                (
                    await db.execute(
                        select(LinkedinProspect).where(
                            LinkedinProspect.degree != "1st",
                            LinkedinProspect.profile_slug != "",
                        )
                    )
                )
                .scalars()
                .all()
            )
            probes = [
                (p.id, p.profile_slug)
                for p in pending
                if (p.signals or {}).get("invited_at") and not (p.signals or {}).get("accepted_at")
            ][: _ACCEPT_PROBE_MAX]
    except Exception as exc:
        logger.warning("acceptance check failed: %s", exc)
        return []

    for pid, pslug in probes:
        try:
            res = await _post(
                "/connect",
                {"vanity": pslug, "dry_run": True, "visit": False},
                timeout=60.0,
                allow_error=True,
            )
            if not (res.get("already_connected") or res.get("distance") == "DISTANCE_1"):
                continue
            async with async_session_maker() as db:
                row = await db.get(LinkedinProspect, pid)
                if row:
                    sig = dict(row.signals or {})
                    sig["accepted_at"] = datetime.now(UTC).isoformat()
                    row.signals = sig
                    row.degree = "1st"
                    await db.commit()
                    accepted.append(types.SimpleNamespace(id=pid, profile_slug=pslug))
        except Exception as exc:
            logger.info("[li-invite] acceptance probe failed for %s: %s", pslug, str(exc)[:120])

    for p in accepted:
        if not p.profile_slug:
            continue
        try:
            res = await _post(
                "/messages/profile/send",
                {"vanity": p.profile_slug, "text": _THANK_YOU_DM},
                timeout=120.0,
                allow_error=True,
            )
            logger.info("[li-invite] thank-you DM to %s: %s", p.profile_slug, str(res)[:120])
        except Exception as exc:
            logger.info("[li-invite] thank-you DM failed for %s: %s", p.profile_slug, str(exc)[:120])
    return accepted


async def funnel_stats() -> dict:
    """Snapshot of the engage-then-connect funnel — seeded prospects, acts,
    invite-readiness, invites, acceptances, and the failure reasons that
    leak at each stage. Logged and returned by send_profile_invites."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, select

    from app.db.session import async_session_maker
    from app.models.engagement import EngagementAction, EngagementCandidate, LinkedinProspect

    stats: dict = {}
    try:
        async with async_session_maker() as db:
            prospects = (await db.execute(select(LinkedinProspect))).scalars().all()
            stats["prospects_total"] = len(prospects)
            stats["prospects_icp3plus"] = sum(1 for p in prospects if (p.icp_score or 0) >= 3.0)
            stats["prospects_from_search"] = sum(1 for p in prospects if (p.signals or {}).get("source") == "search")
            stats["engaged_ready"] = sum(1 for p in prospects if int((p.signals or {}).get("engaged", 0)) >= _WARM_ENGAGE_THRESHOLD)
            stats["invited"] = sum(1 for p in prospects if (p.signals or {}).get("invited_at"))
            stats["accepted"] = sum(1 for p in prospects if (p.signals or {}).get("accepted_at"))
            by_kw: dict[str, dict] = {}
            for p in prospects:
                sig = p.signals or {}
                kw = sig.get("invite_keyword")
                if not kw or not sig.get("invited_at"):
                    continue
                b = by_kw.setdefault(kw, {"invited": 0, "accepted": 0})
                b["invited"] += 1
                b["accepted"] += 1 if sig.get("accepted_at") else 0
            stats["by_keyword"] = by_kw
            stats["warmup_candidates"] = (
                await db.execute(
                    select(func.count()).select_from(EngagementCandidate).where(EngagementCandidate.meta_data["source"].astext == "prospect-warmup")
                )
            ).scalar() or 0
            day_ago = datetime.now(UTC) - timedelta(hours=24)
            for row in (
                await db.execute(
                    select(EngagementAction.action, EngagementAction.status, func.count()).group_by(
                        EngagementAction.action, EngagementAction.status
                    )
                )
            ).all():
                stats[f"actions.{row[0]}.{row[1]}"] = row[2]
            stats["acted_24h"] = (
                await db.execute(
                    select(func.count()).select_from(EngagementAction).where(
                        EngagementAction.status == "acted", EngagementAction.acted_at > day_ago
                    )
                )
            ).scalar() or 0
            # top failure reasons — the funnel's leaks, named
            err_col = func.coalesce(EngagementAction.meta_data["last_error"].astext, "?")
            fails = (
                await db.execute(
                    select(err_col, func.count())
                    .where(EngagementAction.status == "failed", EngagementAction.created_at > day_ago)
                    .group_by(err_col)
                    .order_by(func.count().desc())
                    .limit(5)
                )
            ).all()
            stats["top_failures_24h"] = {r[0][:80]: r[1] for r in fails}
    except Exception as exc:
        logger.warning("funnel stats failed: %s", exc)
        return {"error": str(exc)[:120]}
    logger.info("[li-funnel] %s", stats)
    return stats


async def _mark_invited(handle: str, plain: bool = False) -> None:
    from sqlalchemy import select

    from app.db.session import async_session_maker
    from app.models.engagement import LinkedinProspect

    try:
        async with async_session_maker() as db:
            row = (await db.execute(select(LinkedinProspect).where(LinkedinProspect.handle == handle))).scalars().first()
            if row:
                from datetime import UTC, datetime

                sig = dict(row.signals or {})
                sig["invited_at"] = datetime.now(UTC).isoformat()
                if plain:
                    sig["invite_note"] = "dropped_quota"
                row.signals = sig
                await db.commit()
    except Exception as exc:
        logger.warning("invited_at mark failed for %s: %s", handle, exc)


async def _mark_invited_slug(slug: str, plain: bool = False, degree: str = "") -> None:
    """Register a cold-lane invitee as a real prospect row and stamp
    invited_at — without this, cold invites only live in the Redis
    sent-set: funnel_stats undercounts and _check_accepted can never
    detect their acceptance. The scrape's captured name makes the row
    join future feed ingest (name-keyed) so a degree flip lands here.
    """
    meta = _SLUG_META.get(slug) or {}
    name = meta.get("name") or slug.replace("-", " ")
    deg = degree or meta.get("degree") or ""
    try:
        from app.db.session import async_session_maker
        from app.services.engagement import upsert_linkedin_prospect

        async with async_session_maker() as db:
            res = await upsert_linkedin_prospect(
                name,
                meta.get("headline") or "",
                deg,
                db,
                profile_slug=slug,
                extra_signals={
                    "source": "search",
                    "invite_keyword": meta.get("kw") or "",
                },
            )
            await db.commit()
        if res and res.get("handle"):
            await _mark_invited(res["handle"], plain=plain)
    except Exception as exc:
        logger.warning("cold invite registration failed for %s: %s", slug, exc)


async def send_profile_invites(count: int = 5) -> dict[str, Any]:
    """Send up to `count` connection invites to scraped relevant profiles."""
    if not await _session_ok():
        return {"status": "skipped", "reason": "sidecar session not active"}

    r = await _redis()
    try:
        sent_set = await r.smembers(_SENT_KEY)
    finally:
        await r.aclose()

    # Acceptance loop — prospects whose earlier invite flipped to 1st-degree
    # get accepted_at + a thank-you DM before we spend today's invites.
    accepted = await _check_accepted()

    funnel = await funnel_stats()

    sent: list[str] = []
    attempted = 0

    # Warm path first — engage-then-connect: registry prospects who earned
    # an invite through prior member acts outrank cold keyword matches.
    warm = await _warm_targets(sent_set, count)
    for p in warm:
        if len(sent) >= count:
            break
        attempted += 1
        note = await _warm_note(p)
        try:
            res = await _send_invite(p.profile_slug, note)
        except Exception as exc:
            logger.info("warm invite %s transport error: %s", p.profile_slug, str(exc)[:160])
            continue
        code = res.get("code") or ""
        if res.get("invited"):
            sent.append(p.profile_slug)
            sent_set.add(p.profile_slug)
            await _mark_invited(p.handle, plain=bool(res.get("note_dropped")))
            await asyncio.sleep(random.uniform(30, 90))
        elif code == "RATE_LIMITED":
            return {"status": "rate_limited", "sent": sent, "attempted": attempted}
        elif res.get("already_connected") or code in ("PENDING", "NO_RECIPIENT"):
            sent_set.add(p.profile_slug)
            await _mark_invited(p.handle)  # terminal — don't retry
        else:
            logger.info("warm invite %s not sent: %s", p.profile_slug, str(res)[:160])

    tried: set[str] = set()
    kw_order = await _keyword_order()
    # Hard iteration cap — scrape failures don't increment `attempted`, so
    # without this a dead sidecar would loop forever.
    for i in range(count * 8):
        if len(sent) >= count:
            break
        keyword = kw_order[i % len(kw_order)]
        try:
            slugs = await _scrape_slugs(keyword)
        except Exception as exc:
            logger.warning("invite scrape failed for %r: %s", keyword, exc)
            continue
        candidates = [
            s
            for s in slugs
            if s not in sent_set and s not in sent and s not in tried and _cold_fit(s)
        ]
        if not candidates:
            continue
        slug = candidates[0]
        tried.add(slug)
        attempted += 1
        # /connect reports domain failures as HTTP error statuses with a
        # `code` field (PENDING / NO_RECIPIENT / RATE_LIMITED / NO_CSRF) —
        # allow_error keeps the body so we can honor each code.
        try:
            res = await _send_invite(slug, _INVITE_NOTE)
        except Exception as exc:
            logger.info("invite %s transport error: %s", slug, str(exc)[:160])
            continue
        code = res.get("code") or ""
        if res.get("invited"):
            sent.append(slug)
            sent_set.add(slug)
            await _mark_invited_slug(slug, plain=bool(res.get("note_dropped")))
            await asyncio.sleep(random.uniform(30, 90))
        elif code == "RATE_LIMITED":
            return {
                "status": "rate_limited",
                "sent": sent,
                "attempted": attempted,
            }
        elif res.get("already_connected") or code in ("PENDING", "NO_RECIPIENT"):
            sent_set.add(slug)  # don't retry dead ends
            if res.get("already_connected") or code == "PENDING":
                await _mark_invited_slug(slug, degree="1st" if res.get("already_connected") else "")
        else:
            logger.info("invite %s not sent: %s", slug, str(res)[:160])

    r = await _redis()
    try:
        if sent:
            await r.sadd(_SENT_KEY, *sent)
            await r.expire(_SENT_KEY, _SENT_TTL)
    finally:
        await r.aclose()

    return {
        "status": "sent" if sent else "none",
        "sent": sent,
        "attempted": attempted,
        "keywords_used": len({(_SLUG_META.get(s) or {}).get("kw") for s in sent} - {None}),
        "accepted": len(accepted),
        "funnel": funnel,
    }
