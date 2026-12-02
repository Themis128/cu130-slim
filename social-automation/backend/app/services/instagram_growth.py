"""Instagram business-growth candidate orchestration.

The service layer is deliberately thin: it uses only official IG Graph
read surfaces (business_discovery + hashtag media) and inserts candidates
into the existing engagement pipeline. Scoring, caps, comment drafting,
human approval, actor dispatch, and audit rows stay in
``app.services.engagement`` / ``app.worker.tasks.engagement``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.models.engagement import EngagementCandidate

ENGAGEMENT_SCOPE = "instagram_manage_engagement"
DEFAULT_HASHTAGS = ("selfhosted", "homelab", "smallbusiness")
DEFAULT_ADJACENT_ACCOUNTS = ("sofiakakkavacoach",)


@dataclass(slots=True)
class GrowthCandidate:
    platform: str
    author_handle: str
    author_name: str
    post_id: str
    post_text: str
    posted_at: datetime
    connection_tier: str
    is_followed: bool
    is_connection: bool
    in_crm: bool
    meta_data: dict[str, Any]


def account_is_fb_engagement_lane(account: Any) -> bool:
    """True for a graph.facebook.com IG lane carrying the like scope.

    Both legacy Facebook-login rows and Unified Login system-user rows use
    graph.facebook.com. Instagram Business Login rows use graph.instagram.com
    and cannot call the official likes endpoint.
    """
    meta = getattr(account, "meta_data", None) or {}
    if meta.get("login_type") == "business_login":
        return False
    scopes = getattr(account, "scopes", None) or meta.get("scopes") or []
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.replace(",", " ").split()]
    return ENGAGEMENT_SCOPE in scopes


def choose_growth_account(accounts: list[Any], username: str | None = None) -> Any | None:
    """Pick the canonical Instagram growth account.

    Prefer active Facebook-login/Unified Login rows with instagram_manage_engagement.
    When ``username`` is supplied, non-matching rows are ignored. The old
    business_login row remains usable for publishing but cannot perform
    official likes, so it is never selected for this lane.
    """
    rows = list(accounts)
    if username:
        want = username.lstrip("@").lower()
        rows = [a for a in rows if (getattr(a, "username", "") or "").lower() == want]
    active = [a for a in rows if getattr(a, "status", "") == "active"]
    for row in active:
        if account_is_fb_engagement_lane(row):
            return row
    return None


def parse_graph_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_media_candidate(
    media: dict[str, Any],
    *,
    source: str,
    author_handle: str,
    author_name: str = "",
    extra_meta: dict[str, Any] | None = None,
) -> GrowthCandidate | None:
    """Normalize an IG media object into an engagement candidate."""
    post_id = str(media.get("id") or "").strip()
    if not post_id:
        return None
    caption = (media.get("caption") or "").strip()
    meta = {
        "source": "ig-business-growth",
        "discovery_source": source,
        "permalink": media.get("permalink") or "",
        "media_type": media.get("media_type") or "",
        "like_count": media.get("like_count"),
        "comments_count": media.get("comments_count"),
        "lane": "official-api-read;official-api-like;phone-only-follow-comment",
    }
    meta.update(extra_meta or {})
    return GrowthCandidate(
        platform="instagram",
        author_handle=(author_handle or "unknown")[:120],
        author_name=(author_name or author_handle or "unknown")[:120],
        post_id=post_id,
        post_text=caption,
        posted_at=parse_graph_timestamp(media.get("timestamp")),
        connection_tier="low",
        is_followed=False,
        is_connection=False,
        in_crm=False,
        meta_data=meta,
    )


async def collect_hashtag_candidates(
    client: Any,
    hashtags: list[str],
    *,
    per_hashtag: int = 5,
) -> tuple[list[GrowthCandidate], dict[str, str]]:
    """Collect recent public hashtag media through the official API.

    Meta does not return the media owner's username on hashtag media; those
    rows use ``hashtag:<tag>`` as the audit author placeholder. The media id
    is enough for the official like endpoint, and the permalink is retained
    for human/phone review.
    """
    out: list[GrowthCandidate] = []
    errors: dict[str, str] = {}
    seen: set[str] = set()
    for raw_tag in hashtags:
        tag = raw_tag.strip().lstrip("#")
        if not tag:
            continue
        try:
            found = await client.search_hashtag(tag)
            data = found.get("data") or []
            if not data:
                errors[tag] = "hashtag not found"
                continue
            media_rows = await client.get_hashtag_recent_media(str(data[0]["id"]), limit=per_hashtag)
        except Exception as exc:  # per-tag isolation — one bad tag must not kill the sweep
            errors[tag] = str(exc)[:240]
            continue
        for media in media_rows:
            cand = normalize_media_candidate(
                media,
                source="hashtag",
                author_handle=f"hashtag:{tag}",
                extra_meta={"hashtag": tag, "author_unknown": True},
            )
            if cand and cand.post_id not in seen:
                seen.add(cand.post_id)
                out.append(cand)
    return out, errors


async def collect_business_candidates(
    client: Any,
    usernames: list[str],
    *,
    per_account: int = 3,
) -> tuple[list[GrowthCandidate], dict[str, str]]:
    """Collect recent media from named adjacent Business/Creator accounts."""
    out: list[GrowthCandidate] = []
    errors: dict[str, str] = {}
    seen: set[str] = set()
    for raw in usernames:
        username = raw.strip().lstrip("@")
        if not username:
            continue
        try:
            payload = await client.business_discovery(username)
            discovered = payload.get("business_discovery") or payload
            media = (discovered.get("media") or {}).get("data") or []
        except Exception as exc:
            errors[username] = str(exc)[:240]
            continue
        for item in media[:per_account]:
            cand = normalize_media_candidate(
                item,
                source="business_discovery",
                author_handle=discovered.get("username") or username,
                author_name=discovered.get("name") or username,
                extra_meta={"adjacent_account": username},
            )
            if cand and cand.post_id not in seen:
                seen.add(cand.post_id)
                out.append(cand)
    return out, errors


async def seed_candidates(db: Any, candidates: list[GrowthCandidate]) -> dict[str, Any]:
    """Insert new candidates, deduping by the model's unique post_id."""
    ids = [c.post_id for c in candidates]
    if not ids:
        return {"inserted": 0, "duplicates": 0, "total": 0}
    existing = set(
        (
            await db.execute(select(EngagementCandidate.post_id).where(EngagementCandidate.post_id.in_(ids)))
        ).scalars().all()
    )
    inserted = 0
    for cand in candidates:
        if cand.post_id in existing:
            continue
        db.add(
            EngagementCandidate(
                platform=cand.platform,
                author_handle=cand.author_handle,
                author_name=cand.author_name,
                post_id=cand.post_id,
                post_text=cand.post_text,
                posted_at=cand.posted_at,
                connection_tier=cand.connection_tier,
                is_followed=cand.is_followed,
                is_connection=cand.is_connection,
                in_crm=cand.in_crm,
                scored=False,
                meta_data=cand.meta_data,
            )
        )
        inserted += 1
    await db.commit()
    return {"inserted": inserted, "duplicates": len(ids) - inserted, "total": len(ids)}
