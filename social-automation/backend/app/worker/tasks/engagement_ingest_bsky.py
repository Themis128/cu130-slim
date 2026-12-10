"""Bluesky feed ingestion via AT Protocol → engagement_candidates.

Pulls the home timeline plus one niche search per run, upserts candidates
for the standard pipeline (score → gate → dispatch → bluesky_actor).
Replaces the retired direct-act script — nothing here performs an act.
"""

import datetime as dt
import logging

from celery import shared_task

logger = logging.getLogger(__name__)

# Niche queries rotated deterministically by day — same-day runs share a
# query so a daily audit can reproduce exactly what was searched.
QUERIES = (
    "cloud computing",
    "greek startups",
    "homelab",
    "micro business greece",
    "digital marketing",
    "web3 greece",
    "smarthomes",
    "cloud costs",
)


@shared_task(name="app.worker.tasks.engagement_ingest_bsky.ingest_bluesky_feed", bind=True, max_retries=0)
def ingest_bluesky_feed(self):
    from app.worker._async import run_async
    from app.worker.tasks._ingest_artifact import record_ingest_artifact

    result = run_async(_run())
    run_async(record_ingest_artifact("ingest-bsky-feed", result or {}))
    return result


def _day_query() -> str:
    import hashlib

    day = dt.datetime.now(dt.UTC).date().isoformat()
    return QUERIES[int(hashlib.md5(f"bsky-ingest:{day}".encode()).hexdigest(), 16) % len(QUERIES)]


async def _collect(client, query: str) -> list[dict]:
    """Timeline + one search → normalized post dicts (deduped by uri)."""
    posts: list[dict] = []
    seen: set[str] = set()

    async def _add(raw_posts):
        for p in raw_posts:
            uri = p.get("uri")
            if not uri or uri in seen:
                continue
            author = p.get("author") or {}
            record = p.get("record") or {}
            seen.add(uri)
            posts.append(
                {
                    "uri": uri,
                    "cid": p.get("cid"),
                    "author_did": author.get("did"),
                    "author_handle": author.get("handle") or author.get("did") or "",
                    "author_name": author.get("displayName") or author.get("handle") or "",
                    "text": (record.get("text") or "")[:1500],
                    "created": record.get("createdAt") or "",
                }
            )

    timeline = await client.xrpc("app.bsky.feed.getTimeline", params={"limit": 30})
    await _add([item.get("post") for item in timeline.get("feed", []) if item.get("post")])
    if query:
        search = await client.xrpc(
            "app.bsky.feed.searchPosts",
            params={"q": query, "limit": 30, "sort": "latest"},
        )
        await _add(search.get("posts", []))
    return posts


async def _followed_set(client, dids: list[str]) -> set[str]:
    """Which author DIDs we already follow — one batched getProfiles call."""
    followed: set[str] = set()
    unique = [d for d in dict.fromkeys(dids) if d]
    for i in range(0, len(unique), 25):
        data = await client.xrpc(
            "app.bsky.actor.getProfiles", params={"actors": unique[i : i + 25]}
        )
        for prof in data.get("profiles", []):
            viewer = prof.get("viewer") or {}
            if viewer.get("following"):
                followed.add(prof.get("did"))
    return followed


def _posted_at(created: str) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return dt.datetime.now(dt.UTC)


async def _run() -> dict:
    from app.worker._async import task_session

    async with task_session() as db:
        return await _ingest(db)


async def _ingest(db) -> dict:
    from sqlalchemy import select

    from app.models.engagement import EngagementCandidate
    from app.services.bluesky_api import BlueskyAPIError, apply_429_backoff
    from app.services.engagement_actors.bluesky_actor import _account_client

    acct, client, session_error = await _account_client(db)
    if client is None:
        if acct is not None:
            return {"skipped": session_error or "bluesky session unavailable"}
        return {"error": session_error or "no active bluesky account"}
    try:
        query = _day_query()
        posts = await _collect(client, query)
        followed = await _followed_set(client, [p["author_did"] for p in posts])
    except BlueskyAPIError as exc:
        if exc.status_code == 429:
            apply_429_backoff(acct)
            await db.commit()
        logger.warning("[bsky-ingest] collect failed %s: %s", exc.status_code, exc.response_text[:160])
        return {"error": f"{exc.status_code}: {exc.response_text[:150]}"}
    except Exception as exc:  # noqa: BLE001 — surface, don't crash beat
        logger.warning("[bsky-ingest] collect failed: %s", exc)
        return {"error": str(exc)[:200]}

    new = 0
    for p in posts:
        exists = (
            await db.execute(
                select(EngagementCandidate).where(EngagementCandidate.post_id == p["uri"])
            )
        ).scalars().first()
        if exists:
            continue
        db.add(
            EngagementCandidate(
                platform="bluesky",
                author_handle=str(p["author_handle"])[:120],
                author_name=str(p["author_name"])[:120],
                post_id=p["uri"][:120],
                post_text=p["text"],
                posted_at=_posted_at(p["created"]),
                is_followed=p["author_did"] in followed,
                is_connection=False,
                meta_data={
                    "cid": p["cid"],
                    "author_did": p["author_did"],
                    "query": query,
                    "source": "bsky-feed",
                },
            )
        )
        new += 1
    await db.commit()
    logger.info("[bsky-ingest] query=%r candidates=%d new=%d", query, len(posts), new)
    return {"query": query, "candidates": len(posts), "new_candidates": new}
