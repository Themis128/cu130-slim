"""X (Twitter) engagement actor — like / retweet / reply via REST v2."""

import logging

import httpx
from sqlalchemy import select

from app.services.twitter_api import _validate_user_id

logger = logging.getLogger(__name__)

API = "https://api.twitter.com/2"


async def resolve_user_id(acct, token: str | None = None) -> str | None:
    """Resolve the numeric X user id API calls need, caching the result.

    Order: ``meta_data.user_id`` → ``SocialAccount.account_id`` (the
    platform's own user id captured at connect time — digits-only per
    ``twitter_api._validate_user_id``) → ``GET /2/users/me`` with the
    account token. Ids resolved past the first source are persisted into
    ``meta_data`` (a fresh dict assignment — JSONB only tracks replaces,
    not in-place edits) so the lookup happens once. Returns ``None``
    when no source yields a valid id; callers must not build
    ``/users/<id>/`` URLs from it.
    """
    meta = dict(acct.meta_data or {})
    for candidate in (meta.get("user_id"), getattr(acct, "account_id", None)):
        if not candidate:
            continue
        try:
            uid = _validate_user_id(str(candidate))
        except ValueError:
            logger.warning("[x-actor] ignoring malformed stored user_id %r", str(candidate)[:80])
            continue
        if meta.get("user_id") != uid:
            acct.meta_data = {**meta, "user_id": uid}
        return uid
    if not token:
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(f"{API}/users/me", headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            logger.warning("[x-actor] users/me refused: HTTP %s", r.status_code)
            return None
        uid = _validate_user_id(str((r.json().get("data") or {}).get("id", "")))
    except Exception as e:
        logger.warning("[x-actor] users/me failed: %s", type(e).__name__)
        return None
    acct.meta_data = {**meta, "user_id": uid}
    return uid


async def _token(db):
    from app.models.social_account import SocialAccount

    acct = (await db.execute(select(SocialAccount).where(SocialAccount.platform == "twitter", SocialAccount.status == "active"))).scalars().first()
    if not acct:
        return None, None
    from app.core.security import decrypt_token

    token = decrypt_token(acct.access_token_enc)
    if not token:
        return None, None
    return token, await resolve_user_id(acct, token)


async def act(action, db) -> dict:
    """Execute one EngagementAction on X. action.action: like|repost|comment."""
    token, uid = await _token(db)
    if not token:
        return {"error": "no active twitter account"}
    if not uid:
        # /users/None/* used to go out and 404 — fail the row clearly instead.
        return {"error": "no x user id — set meta_data.user_id or a numeric account_id"}
    h = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=20) as c:
        if action.action == "like":
            r = await c.post(f"{API}/users/{uid}/likes", headers=h, json={"tweet_id": action.target_post_id})
        elif action.action == "repost":
            r = await c.post(f"{API}/users/{uid}/retweets", headers=h, json={"tweet_id": action.target_post_id})
        elif action.action == "comment":
            from app.services.engagement_grounding import normalize_llm_comment

            raw = action.comment_draft or ""
            text = normalize_llm_comment(raw) or ""
            if not text:
                return {"error": "empty comment draft" if not raw else "malformed comment draft"}
            r = await c.post(f"{API}/tweets", headers=h, json={"text": text, "reply": {"in_reply_to_tweet_id": action.target_post_id}})
        else:
            return {"error": f"unknown action {action.action}"}
    if r.status_code in (200, 201):
        return {"ok": True, "resp": r.json().get("data")}
    if r.status_code == 402:
        # free-tier credits exhausted — retry next cycle, don't fail the row
        return {"error": "x credits depleted", "skip": True}
    logger.warning("[x-actor] %s failed %s: %s", action.action, r.status_code, r.text[:200])
    return {"error": f"{r.status_code}: {r.text[:150]}"}
