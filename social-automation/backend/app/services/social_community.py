"""Community management for Meta platforms — comment ingest on our own posts.

Mirrors ``linkedin_community``: scans recent published media on each active
Instagram business account and the cloudless.gr Facebook Page, normalises
comments into ``{post_id, comment_id, actor, text, created}`` rows, and
leaves reply/hide mechanics to the caller:

- ``ig_post_comments`` / ``fb_post_comments`` — read-only scans. Each
  account's own comments are excluded (they are not moderation targets).
- ``classify_comment`` is reused from ``linkedin_community`` — the
  spam/lead/question/praise heuristics are platform-agnostic.

Reply posting goes through the engagement-action queue: the caller seeds a
``pending_human_gate`` comment action with ``meta_data.reply_to_comment``;
``ig_actor`` / ``fb_actor`` post the reply through the Graph API once the
draft passes the serena review + preflight gates.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.services.linkedin_community import classify_comment  # noqa: F401 — re-exported for callers

logger = logging.getLogger(__name__)

_IG_SCOPE_FB = "instagram_manage_comments"
_IG_SCOPE_BIZ = "instagram_business_manage_comments"
_FB_SCOPES = {"pages_read_engagement", "pages_manage_engagement"}


def _age_h(created_iso: str | None) -> float | None:
    if not created_iso:
        return None
    try:
        ts = datetime.fromisoformat(created_iso.replace("Z", "+00:00"))
        return (datetime.now(UTC) - ts).total_seconds() / 3600
    except (TypeError, ValueError):
        return None


def _ig_client(account):
    from app.core.security import decrypt_token
    from app.services.instagram_api import InstagramAPIClient

    biz = (account.meta_data or {}).get("login_type") == "business_login"
    return InstagramAPIClient(
        access_token=decrypt_token(account.access_token_enc),
        ig_user_id=account.account_id,
        use_business_login_api=biz,
    )


async def _ig_comment_accounts(db) -> list:
    """One API-viable account per IG username, best credential lane first.

    Both token shapes can list/reply to comments on the account's own media:
    FB-login business rows carry ``instagram_manage_comments`` (preferred —
    graph.facebook.com is the battle-tested lane), business_login rows carry
    ``instagram_business_manage_comments`` (graph.instagram.com).
    """
    from app.models.social_account import SocialAccount

    rows = (
        (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.platform == "instagram",
                    SocialAccount.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    from app.services.comment_autoreply import ig_account_allowed

    viable = [
        r
        for r in rows
        if r.access_token_enc
        and ig_account_allowed(r.username)
        and (_IG_SCOPE_FB in (r.scopes or []) or _IG_SCOPE_BIZ in (r.scopes or []))
    ]
    by_user: dict[str, Any] = {}
    for r in viable:
        key = (r.username or str(r.id)).lower()
        prev = by_user.get(key)
        if prev is None or (_IG_SCOPE_FB in (r.scopes or []) and _IG_SCOPE_FB not in (prev.scopes or [])):
            by_user[key] = r
    return list(by_user.values())


async def ig_post_comments(db, max_media: int = 10, max_age_h: float = 168.0) -> dict[str, Any]:
    """Comments across each IG account's recent media.

    Returns ``{"comments": [{post_id, comment_id, actor, text, created,
    social_account_id, account_user}]}``. Read-only.
    """
    out: list[dict[str, Any]] = []
    scanned = 0
    errors: list[str] = []
    for acct in await _ig_comment_accounts(db):
        try:
            client = _ig_client(acct)
            media = await client.list_recent_media(limit=max_media)
        except Exception as exc:  # noqa: BLE001 — per-account failure is non-fatal
            errors.append(f"ig:{acct.username}: media list {type(exc).__name__}")
            continue
        own = (acct.username or "").lstrip("@").lower()
        scanned += len(media)
        for m in media:
            age = _age_h(m.get("timestamp"))
            if age is not None and age > max_age_h:
                continue
            mid = str(m.get("id") or "")
            if not mid:
                continue
            try:
                cres = await client.list_comments(mid, limit=50)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"ig:{acct.username}: comments {mid} {type(exc).__name__}")
                continue
            for c in cres.get("data") or []:
                uname = (c.get("username") or "").lower()
                if uname and uname == own:
                    continue  # our own comments/replies aren't targets
                out.append(
                    {
                        "post_id": mid,
                        "post_permalink": m.get("permalink"),
                        "comment_id": str(c.get("id") or ""),
                        "actor": c.get("username") or "commenter",
                        "text": c.get("text") or "",
                        "created": c.get("timestamp"),
                        "social_account_id": str(acct.id),
                        "account_user": own,
                    }
                )
    return {"comments": out, "media_scanned": scanned, "errors": errors}


async def _fb_page_accounts(db) -> list:
    from app.models.social_account import SocialAccount

    rows = (
        (
            await db.execute(
                select(SocialAccount).where(
                    SocialAccount.platform == "facebook",
                    SocialAccount.account_type == "page",
                    SocialAccount.status == "active",
                )
            )
        )
        .scalars()
        .all()
    )
    return [r for r in rows if r.access_token_enc and _FB_SCOPES.issubset(set(r.scopes or []))]


async def fb_post_comments(db, max_posts: int = 10, max_age_h: float = 168.0) -> dict[str, Any]:
    """Top-level comments across the page's recent posts.

    Returns the same shape as ``ig_post_comments``. ``filter=toplevel`` on
    the Graph call already excludes the page's own nested replies; a
    ``from.id == page_id`` check drops page-authored top-level comments.
    """
    from app.core.security import decrypt_token
    from app.services.facebook_api import FacebookAPIClient

    out: list[dict[str, Any]] = []
    scanned = 0
    errors: list[str] = []
    for acct in await _fb_page_accounts(db):
        client = FacebookAPIClient(access_token=decrypt_token(acct.access_token_enc), page_id=acct.account_id)
        try:
            posts = await client.list_published_posts(limit=max_posts)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"fb:{acct.username}: posts list {type(exc).__name__}")
            continue
        scanned += len(posts)
        for p in posts:
            age = _age_h(p.get("created_time"))
            if age is not None and age > max_age_h:
                continue
            pid = str(p.get("id") or "")
            if not pid:
                continue
            try:
                comments = await client.list_comments(pid, limit=50)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"fb:{acct.username}: comments {pid} {type(exc).__name__}")
                continue
            for c in comments:
                author = c.get("from") or {}
                if str(author.get("id") or "") == acct.account_id:
                    continue
                out.append(
                    {
                        "post_id": pid,
                        "comment_id": str(c.get("id") or ""),
                        "actor": author.get("name") or "commenter",
                        "text": c.get("message") or "",
                        "created": c.get("created_time"),
                        "social_account_id": str(acct.id),
                        "account_user": acct.username or "",
                    }
                )
    return {"comments": out, "posts_scanned": scanned, "errors": errors}
