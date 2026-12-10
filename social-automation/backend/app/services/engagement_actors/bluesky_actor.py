"""Bluesky engagement actor — like / repost / reply via AT Protocol XRPC.

Acts execute EngagementAction rows produced by the standard pipeline
(ingest → score → gate → dispatch), so comments carry the same
quality/grounding/serena/human-gate treatment as every other platform.
The script-era direct-act path (backend/scripts/bluesky_engage.py) was
retired for exactly that reason — no ungated replies leave this lane.

``target_post_id`` holds the record at-uri (``at://did/.../app.bsky.feed.post/<rkey>``).
The cid is resolved fresh per act via ``app.bsky.feed.getPosts`` — cids are
immutable per record, and resolving at act time keeps the actor stateless.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import select

logger = logging.getLogger(__name__)

_COLLECTIONS = {
    "like": "app.bsky.feed.like",
    "repost": "app.bsky.feed.repost",
}


def _client(account):
    from app.core.security import decrypt_token
    from app.services.bluesky_api import BSKY_PDS_DEFAULT, BlueskyClient

    enc = account.access_token_enc
    app_password = decrypt_token(enc if isinstance(enc, bytes) else enc.encode())
    pds = (account.meta_data or {}).get("pds_url") or BSKY_PDS_DEFAULT
    return BlueskyClient(account.username or "", app_password, pds_url=pds)


async def _account_client(db):
    """Active bluesky account → ``(account, client, session_error)``.

    Session setup must never raise into the engagement dispatch loop: a
    revoked credential or a createSession 429 is a per-platform skip, not a
    sweep-fatal exception. The createSession backoff window is honored here
    so hourly ingestion and 10-minute dispatch cannot keep extending the
    PDS penalty box.
    """
    from app.models.social_account import SocialAccount
    from app.services.bluesky_api import (
        BlueskyAPIError,
        apply_429_backoff,
        backoff_active,
        ensure_session,
        persist_session,
    )

    acct = (
        await db.execute(
            select(SocialAccount).where(
                SocialAccount.platform == "bluesky", SocialAccount.status == "active"
            )
        )
    ).scalars().first()
    if not acct:
        return None, None, "no active bluesky account"
    if backoff_active(acct.meta_data):
        return acct, None, "bluesky 429 backoff active"
    try:
        client = _client(acct)
        await ensure_session(client, (acct.meta_data or {}).get("bsky_session"))
    except BlueskyAPIError as exc:
        if exc.status_code == 429:
            apply_429_backoff(acct)
            await db.commit()
        return acct, None, f"bluesky session HTTP {exc.status_code}"
    except Exception as exc:  # noqa: BLE001 — row-level skip, never sweep-fatal
        return acct, None, f"bluesky session init: {type(exc).__name__}"
    persist_session(acct, client)
    await db.commit()
    return acct, client, None


async def _subject(client, uri: str) -> tuple[dict, dict] | None:
    """Resolve ``(subject, thread_root)`` strong refs for a record at-uri."""
    data = await client.xrpc("app.bsky.feed.getPosts", params={"uris": [uri]})
    posts = data.get("posts") or []
    if not posts:
        return None
    post = posts[0]
    cid = post.get("cid")
    if not cid:
        return None
    subject = {"uri": post.get("uri") or uri, "cid": cid}
    record = post.get("record") or {}
    root = ((record.get("reply") or {}).get("root") or {})
    if root.get("uri") and root.get("cid"):
        return subject, {"uri": root["uri"], "cid": root["cid"]}
    return subject, subject


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def act(action, db) -> dict:
    """Execute one EngagementAction on Bluesky. action.action: like|repost|comment."""
    from app.services.bluesky_api import BlueskyAPIError
    from app.services.engagement_grounding import normalize_llm_comment

    acct, client, session_error = await _account_client(db)
    if not client:
        out = {"error": session_error or "no active bluesky account"}
        if acct is not None:
            out["skip"] = True
        return out

    uri = action.target_post_id or ""
    if not uri.startswith("at://"):
        return {"error": f"bad target_post_id {uri[:60]!r} — expected at-uri"}

    try:
        resolved = await _subject(client, uri)
        if resolved is None:
            return {"error": "target post not found (deleted or wrong uri)"}
        subject, thread_root = resolved

        if action.action in _COLLECTIONS:
            collection = _COLLECTIONS[action.action]
            record = {"subject": subject, "createdAt": _now()}
        elif action.action == "comment":
            text = normalize_llm_comment(action.comment_draft or "") or ""
            if not text:
                raw = action.comment_draft or ""
                return {"error": "empty comment draft" if not raw else "malformed comment draft"}
            collection = "app.bsky.feed.post"
            record = {
                "text": text,
                "reply": {"root": thread_root, "parent": subject},
                "createdAt": _now(),
            }
        else:
            return {"error": f"unknown action {action.action}"}

        await client.xrpc(
            "com.atproto.repo.createRecord",
            json_body={"repo": client.did, "collection": collection, "record": record},
        )
        return {"ok": True}
    except BlueskyAPIError as exc:
        if exc.status_code == 429:
            from app.services.bluesky_api import apply_429_backoff

            if acct is not None:
                apply_429_backoff(acct)
                await db.commit()
            return {"error": "bluesky 429 rate-limited", "skip": True}
        logger.warning("[bsky-actor] %s failed %s: %s", action.action, exc.status_code, exc.response_text[:200])
        return {"error": f"{exc.status_code}: {exc.response_text[:150]}"}
