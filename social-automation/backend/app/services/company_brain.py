"""Company brain — persistent operational memory for the agent stack.

Adopted from the company-agents pattern (agent-swarm "persistent brain",
cyber-ai-team "business memory"): agents that write today's real outcomes
to a searchable store and read them back before recommending tomorrow's
actions. Built entirely on infrastructure we already run:

* **Write** — a daily Celery task summarizes the day's real Postgres
  signals (publish outcomes per platform, failure reasons, follower
  deltas) into two surfaces:
    - Chroma ``team_<id>_brain`` collection — semantic recall for agents.
    - Nextcloud Notes ``Company Brain — YYYY-MM-DD`` — owner-visible
      governance journal (readable, editable, durable).
* **Read** — ``recall()`` returns the most relevant past learnings for a
  query; ``strategy_report._llm_actions`` injects them into the strategist
  prompt so tomorrow's actions account for what actually happened.

Every path is fail-silent: the brain is advisory memory, never on the
publish path. No external service beyond Chroma + Nextcloud is required —
embeddings go through the existing DMR → Cloudflare BGE-M3 chain.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.models.analytics import FollowerSnapshot
from app.models.content import Post, PostStatus, PostTarget
from app.models.social_account import SocialAccount
from app.services.chroma_client import (
    _CHROMA_TIMEOUT,
    _collection_base_url,
    _get_collection_id,
    _get_embedding,
)

logger = logging.getLogger(__name__)

settings = get_settings()

BRAIN_COLLECTION_SUFFIX = "brain"
NOTE_CATEGORY = "Company Brain"
_NOTE_TITLE_PREFIX = "Company Brain — "
# The journal beat fires at 23:45 Europe/Athens — day boundaries must be
# Athens-local, not UTC, or the evening's activity lands on the wrong day.
ATHENS = ZoneInfo("Europe/Athens")


def company_brain_enabled() -> bool:
    return bool(settings.COMPANY_BRAIN_ENABLED and (settings.CHROMA_URL or "").strip())


def _brain_collection(team_id) -> str:
    return f"team_{str(team_id).replace('-', '_')}_{BRAIN_COLLECTION_SUFFIX}"


# ── Memory write/read (Chroma) ────────────────────────────────────────


async def remember(team_id, doc_id: str, text: str, metadata: dict | None = None) -> bool:
    """Embed + upsert one memory document into the team's brain collection."""
    if not company_brain_enabled() or not text.strip():
        return False
    embedding = await _get_embedding(text[:6000])
    if not embedding:
        return False
    col = _brain_collection(team_id)
    async with httpx.AsyncClient(timeout=_CHROMA_TIMEOUT) as client:
        try:
            col_id = await _get_collection_id(client, col)
            if not col_id:
                return False
            base = _collection_base_url()
            # delete+add keeps the upsert idempotent across Chroma versions.
            await client.post(f"{base}/{col_id}/delete", json={"ids": [doc_id]})
            r = await client.post(
                f"{base}/{col_id}/add",
                json={
                    "ids": [doc_id],
                    "embeddings": [embedding],
                    "documents": [text],
                    "metadatas": [metadata or {}],
                },
            )
            return r.status_code in (200, 201)
        except Exception as exc:  # noqa: BLE001 — brain must never break callers
            logger.warning("company_brain remember failed: %s", exc)
            return False


async def recall_cited(team_id, query: str, n_results: int = 4) -> dict:
    """Citation-aware recall — every memory returns with its provenance.

    An answer that can't say where it came from is indistinguishable from a
    guess: each hit carries the journal metadata written by ``remember()``
    (``kind``, ``day``) plus the vector distance, and a ``gap`` field names
    *why* evidence is missing instead of silently returning nothing —
    callers can distinguish "no memory yet" from "recall broke".
    """
    if not company_brain_enabled() or not query.strip():
        return {"hits": [], "gap": "company brain disabled or empty query"}
    embedding = await _get_embedding(query[:2000])
    if not embedding:
        return {"hits": [], "gap": "embedding unavailable"}
    col = _brain_collection(team_id)
    async with httpx.AsyncClient(timeout=_CHROMA_TIMEOUT) as client:
        try:
            col_id = await _get_collection_id(client, col)
            if not col_id:
                return {"hits": [], "gap": "no brain collection — journal has never run"}
            r = await client.post(
                f"{_collection_base_url()}/{col_id}/query",
                json={
                    "query_embeddings": [embedding],
                    "n_results": n_results,
                    "include": ["documents", "metadatas", "distances"],
                },
            )
            if r.status_code != 200:
                return {"hits": [], "gap": f"chroma query HTTP {r.status_code}"}
            body = r.json()
            docs = body.get("documents", [[]])[0]
            metas = body.get("metadatas", [[]])[0]
            dists = body.get("distances", [[]])[0]
            hits = [
                {
                    "text": doc,
                    "kind": (metas[i] or {}).get("kind") if i < len(metas) else None,
                    "day": (metas[i] or {}).get("day") if i < len(metas) else None,
                    "distance": dists[i] if i < len(dists) else None,
                }
                for i, doc in enumerate(docs)
            ]
            return {"hits": hits, "gap": None if hits else "no memories match — coverage gap"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("company_brain recall failed: %s", exc)
            return {"hits": [], "gap": f"recall error: {exc}"}


async def recall(team_id, query: str, n_results: int = 4) -> list[str]:
    """Return the n most semantically relevant memories for a query."""
    return [h["text"] for h in (await recall_cited(team_id, query, n_results))["hits"]]


# ── Daily journal (write path) ────────────────────────────────────────


def _day_window(day: date) -> tuple[datetime, datetime]:
    """Europe/Athens calendar-day bounds as concrete tz-aware instants."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=ATHENS)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=ATHENS)
    return start, end


async def _day_signals(db: AsyncSession, team_id, day: date) -> dict:
    """Collect the day's real outcomes from Postgres (Athens calendar day)."""
    start, end = _day_window(day)

    posts_q = await db.execute(
        select(Post)
        .where(
            Post.team_id == team_id,
            func.coalesce(Post.published_at, Post.failed_at).is_not(None),
            func.coalesce(Post.published_at, Post.failed_at) >= start,
            func.coalesce(Post.published_at, Post.failed_at) < end,
        )
        .options(selectinload(Post.targets).selectinload(PostTarget.social_account))
    )
    posts = list(posts_q.scalars().unique().all())

    published: dict[str, int] = {}
    failed: dict[str, list[str]] = {}
    for post in posts:
        failure_counted = False
        for target in post.targets:
            platform = target.social_account.platform if target.social_account else "unknown"
            if target.status == "published":
                # Count the publish on the day the target actually went
                # out — an older success on a post that re-resolved today
                # must not inflate today's numbers.
                if target.published_at is None or start <= target.published_at < end:
                    published[platform] = published.get(platform, 0) + 1
            elif target.status == "failed":
                # Never fall back to post.failure_reason here — it is rolled
                # up from the FIRST failed target's message, i.e. always some
                # other platform's error. Attributing it to this platform is
                # how one X rejection lands on every channel in the journal.
                reason = (target.error_message or "unknown").splitlines()[0][:120]
                failed.setdefault(platform, []).append(reason)
                failure_counted = True
        if post.status == PostStatus.FAILED and not failure_counted:
            # Pre-dispatch failure — no target ever reached a platform, so
            # keep the post-level reason visible instead of losing it.
            reason = (post.failure_reason or "unknown").splitlines()[0][:120]
            failed.setdefault("unknown", []).append(reason)

    # Follower delta vs the day before — latest snapshot on/before `end`
    # minus latest on/before `start`, per platform.
    followers: dict[str, tuple[int | None, int | None]] = {}
    for boundary, which in ((end, "now"), (start, "then")):
        # Business accounts are canonical per platform — when both a personal
        # and a business account write snapshots (e.g. FB profile + Page), the
        # business row's latest count wins the platform line.
        sq = (
            select(
                FollowerSnapshot.platform,
                FollowerSnapshot.followers,
            )
            .join(SocialAccount, SocialAccount.id == FollowerSnapshot.social_account_id)
            .where(
                FollowerSnapshot.team_id == team_id,
                FollowerSnapshot.captured_at < boundary,
            )
            .distinct(FollowerSnapshot.platform)
            .order_by(
                FollowerSnapshot.platform,
                SocialAccount.is_business.desc(),
                FollowerSnapshot.captured_at.desc(),
            )
        )
        for platform, count in (await db.execute(sq)).all():
            cur = followers.setdefault(platform, (None, None))
            followers[platform] = (count, cur[1]) if which == "now" else (cur[0], count)

    return {
        "published": published,
        "failed": failed,
        "followers": followers,
        "post_count": len(posts),
    }


def _team_lines(team_name: str, signals: dict) -> list[str]:
    """One team's journal section — Team header + Published/Failures/Followers."""
    lines = [f"Team: {team_name}", ""]

    pub = signals["published"]
    if pub:
        lines.append("## Published")
        lines.extend(f"- {plat}: {n} post(s)" for plat, n in sorted(pub.items()))
    else:
        lines.append("## Published\n- none")

    failed = signals["failed"]
    lines.append("\n## Failures")
    if failed:
        for plat, reasons in sorted(failed.items()):
            top = "; ".join(list(dict.fromkeys(reasons))[:3])
            lines.append(f"- {plat}: {len(reasons)} failed — {top}")
    else:
        lines.append("- none")

    lines.append("\n## Followers")
    any_delta = False
    for plat, (now, then) in sorted(signals["followers"].items()):
        if now is None:
            continue
        delta = (now - then) if then is not None else None
        delta_s = f"{delta:+d}" if delta is not None else "n/a"
        lines.append(f"- {plat}: {now} ({delta_s} vs prior day)")
        any_delta = True
    if not any_delta:
        lines.append("- no snapshot data")

    return lines


def _journal_text(team_name: str, day: date, signals: dict) -> str:
    """Single-team journal body — used for the team's Chroma memory doc."""
    lines = [f"# Company Brain — {day.isoformat()}", ""]
    lines.extend(_team_lines(team_name, signals))
    return "\n".join(lines)


def _combined_journal_text(day: date, sections: list[tuple[str, dict]]) -> str:
    """One note body holding every team's section — no team overwrites another."""
    lines = [f"# Company Brain — {day.isoformat()}", ""]
    for i, (team_name, signals) in enumerate(sections):
        if i:
            lines.append("")
        lines.extend(_team_lines(team_name, signals))
    return "\n".join(lines)


async def _write_nextcloud_note(title: str, content: str) -> bool:
    """Create-or-update the journal note via the Nextcloud Notes API."""
    base = (settings.NEXTCLOUD_BASE_URL or "").strip().rstrip("/")
    if not base and "/remote.php" in (settings.NEXTCLOUD_DAV_URL or ""):
        base = settings.NEXTCLOUD_DAV_URL.split("/remote.php")[0].rstrip("/")
    if not base or not settings.NEXTCLOUD_USERNAME.strip():
        return False
    auth = (settings.NEXTCLOUD_USERNAME, settings.NEXTCLOUD_APP_PASSWORD)
    api = f"{base}/index.php/apps/notes/api/v1/notes"
    async with httpx.AsyncClient(auth=auth, timeout=20.0) as client:
        try:
            note_id = None
            r = await client.get(api)
            if r.status_code == 200:
                for note in r.json():
                    if note.get("title") == title:
                        note_id = note["id"]
                        break
            if note_id is not None:
                r = await client.put(
                    f"{api}/{note_id}",
                    json={"content": content, "category": NOTE_CATEGORY},
                )
            else:
                r = await client.post(api, json={"title": title, "content": content, "category": NOTE_CATEGORY})
            r.raise_for_status()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("company_brain note write failed: %s", exc)
            return False


async def write_daily_journal(db: AsyncSession, teams: Iterable, day: date | None = None) -> dict:
    """Summarize `day` (default: today in Europe/Athens) for every team.

    Each team keeps its own Chroma memory doc (``journal-<day>``) for
    semantic recall. ONE Nextcloud note — ``Company Brain — <day>`` —
    carries a section per team, so no team's journal overwrites another's
    (previously every team upserted the same title and the unordered
    last writer won, usually an empty E2E/CI throwaway team).
    """
    day = day or datetime.now(ATHENS).date()
    sections: list[tuple[str, dict]] = []
    journals: list[dict] = []
    for team in teams:
        signals = await _day_signals(db, team.id, day)
        team_name = team.name or str(team.id)
        sections.append((team_name, signals))
        memory_ok = await remember(
            team.id,
            f"journal-{day.isoformat()}",
            _journal_text(team_name, day, signals),
            metadata={"kind": "daily-journal", "day": day.isoformat()},
        )
        journals.append({"team": str(team.id), "posts": signals["post_count"], "memory": memory_ok})

    note_ok = await _write_nextcloud_note(
        f"{_NOTE_TITLE_PREFIX}{day.isoformat()}",
        _combined_journal_text(day, sections),
    )
    if not note_ok:
        logger.warning("company brain journal: Nextcloud note write failed for %s", day.isoformat())
    logger.info("company brain journal %s: %d team(s), note=%s", day.isoformat(), len(journals), note_ok)
    return {"day": day.isoformat(), "teams": journals, "note": note_ok}
