"""Comment auto-reply for Meta surfaces (Facebook Page feed + Instagram).

Webhook comments arrive under ``entry[].changes[]`` (not ``messaging[]``):

- ``object == "page"``: ``changes[].field == "feed"``,
  ``value.item == "comment"``, ``verb == "add"``. Replies to other comments
  carry ``parent_id`` and are skipped to avoid reply loops.
- ``object == "instagram"``: ``changes[].field == "comments"`` with
  ``value.id`` / ``media_id`` / ``text`` / ``username``.

Replies are posted back through the Graph API:
- Page comment: ``POST /{comment-id}/comments`` (Page access token).
- IG comment: ``POST /{ig-comment-id}/replies`` via InstagramAPIClient.

Config lives in ``social_accounts.meta_data["comment_auto_reply"]``:
``enabled``, ``system_prompt``, ``model``, ``max_tokens``, ``fallback_text``.
Dedup uses Redis ``SET NX EX`` so Meta webhook retries can't double-post.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import decrypt_token
from app.models.social_account import SocialAccount
from app.services.meta_graph import FACEBOOK_GRAPH_BASE, FACEBOOK_GRAPH_VERSION

logger = logging.getLogger(__name__)

_DEDUP_TTL_SECONDS = 7 * 24 * 3600
_DEDUP_PREFIX = "comment_reply:seen:"
_SKIP_TOKEN = "SKIP"

DEFAULT_SYSTEM_PROMPT = (
    "You write public replies to comments on Cloudless (cloudless.gr) posts.\n"
    "Cloudless builds cloud, AI, and custom software for startups. "
    "Tagline: Clear skies. Zero friction. Free 30-min audit at cloudless.gr.\n\n"
    "RULES:\n"
    "1. If the comment is a genuine question about our services, pricing, or tech, "
    "answer it in 1-2 short sentences and point to cloudless.gr when relevant.\n"
    "2. If it is praise or thanks, reply with a brief warm thank-you.\n"
    "3. If it is spam, abuse, self-promotion, a link drop, or off-topic, reply with "
    "exactly: SKIP\n"
    "4. Never invent prices, dates, or metrics. Prices only in euros.\n"
    "5. Never claim to be human or deny being automated if asked directly; "
    "otherwise do not mention AI or bots.\n"
    "6. Match the commenter's language exactly (Greek or English). "
    "Do not mix languages.\n"
    "7. Output ONLY the reply text, or SKIP. No quotes, no explanation."
)


def parse_comment_events(body: dict) -> list[dict[str, Any]]:
    """Extract comment events from a Meta webhook payload.

    Returns normalized dicts with ``object_type`` ("page"/"instagram"),
    ``account_key`` (entry.id), ``comment_id``, ``message``, ``author``.
    """
    events: list[dict[str, Any]] = []
    object_type = body.get("object")
    if object_type not in ("page", "instagram"):
        return events

    for entry in body.get("entry", []):
        account_key = entry.get("id", "")
        for change in entry.get("changes", []):
            field = change.get("field")
            value = change.get("value") or {}

            if object_type == "page" and field == "feed":
                if value.get("item") != "comment" or value.get("verb") != "add":
                    continue
                # parent_id => reply to another comment; skip to avoid loops
                if value.get("parent_id"):
                    continue
                comment_id = str(value.get("comment_id") or "")
                message = (value.get("message") or "").strip()
                if not comment_id or not message:
                    continue
                author = value.get("from") or {}
                events.append(
                    {
                        "object_type": "page",
                        "account_key": account_key,
                        "comment_id": comment_id,
                        "post_id": str(value.get("post_id") or ""),
                        "message": message,
                        "author": author.get("name") or "",
                        "author_id": str(author.get("id") or ""),
                    }
                )

            elif object_type == "instagram" and field == "comments":
                comment_id = str(value.get("id") or "")
                message = (value.get("text") or "").strip()
                if not comment_id or not message:
                    continue
                events.append(
                    {
                        "object_type": "instagram",
                        "account_key": account_key,
                        "comment_id": comment_id,
                        "media_id": str(value.get("media_id") or ""),
                        "message": message,
                        "author": value.get("username") or "",
                        "author_id": "",
                    }
                )

    return events


async def _claim_comment(comment_id: str) -> bool:
    """Atomically claim a comment for reply. False = already processed."""
    import redis.asyncio as aioredis

    r = aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)
    try:
        claimed = await r.set(f"{_DEDUP_PREFIX}{comment_id}", "1", nx=True, ex=_DEDUP_TTL_SECONDS)
        return bool(claimed)
    finally:
        await r.aclose()


async def _release_comment(comment_id: str) -> None:
    import redis.asyncio as aioredis

    r = aioredis.from_url(get_settings().REDIS_URL, decode_responses=True)
    try:
        await r.delete(f"{_DEDUP_PREFIX}{comment_id}")
    finally:
        await r.aclose()


async def _resolve_page_account(db: AsyncSession, page_id: str) -> SocialAccount | None:
    result = await db.execute(
        select(SocialAccount).where(
            SocialAccount.platform == "facebook",
            SocialAccount.account_id == page_id,
            SocialAccount.account_type == "page",
            SocialAccount.status == "active",
        )
    )
    return result.scalar_one_or_none()


async def _resolve_ig_account(db: AsyncSession, ig_id: str) -> SocialAccount | None:
    from app.api.messenger_api import _find_instagram_account

    return await _find_instagram_account(db, ig_id)


async def _reply_page_comment(account: SocialAccount, comment_id: str, text: str) -> bool:
    page_token = (account.meta_data or {}).get("page_token", "")
    if not page_token:
        return False
    url = f"{FACEBOOK_GRAPH_BASE}/{FACEBOOK_GRAPH_VERSION}/{comment_id}/comments"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, data={"message": text[:1000], "access_token": page_token})
    if resp.status_code != 200:
        logger.warning("Page comment reply failed %s: %s", comment_id, resp.text[:300])
        return False
    return True


async def _reply_ig_comment(account: SocialAccount, comment_id: str, text: str) -> bool:
    from app.services.instagram_api import InstagramAPIClient

    meta = account.meta_data or {}
    if not account.access_token_enc:
        return False
    token = decrypt_token(account.access_token_enc)
    client = InstagramAPIClient(
        access_token=token,
        ig_user_id=str(account.account_id),
        use_business_login_api=meta.get("login_type") == "business_login",
    )
    try:
        await client.reply_to_comment(comment_id, text[:1000])
        return True
    except Exception as exc:
        logger.warning("IG comment reply failed %s: %s", comment_id, exc)
        return False


async def _generate_reply_text(
    config: dict,
    comment: str,
    author: str,
    platform: str,
) -> str | None:
    """Generate the public reply; returns None when the model says SKIP."""
    from app.api.messenger_api import _generate_ai_response

    system_prompt = config.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
    user_msg = (
        f"Platform: {platform}\nComment by {author or 'someone'}: {comment}\n\n"
        "Write the public reply (or SKIP)."
    )
    text = await _generate_ai_response(
        system_prompt,
        user_msg,
        config.get("model", "@cf/meta/llama-4-scout-17b-16e-instruct"),
        int(config.get("max_tokens", 200)),
        "",
    )
    text = (text or "").strip().strip('"')
    if not text or text.upper().startswith(_SKIP_TOKEN):
        return None
    return text[:1000]


async def handle_comment_event(db: AsyncSession, event: dict[str, Any]) -> str:
    """Process one normalized comment event. Returns an outcome tag."""
    comment_id = event["comment_id"]

    try:
        claimed = await _claim_comment(comment_id)
    except Exception as exc:
        logger.warning("comment dedup claim failed for %s: %s", comment_id, exc)
        return "dedup_error"
    if not claimed:
        return "duplicate"

    try:
        if event["object_type"] == "page":
            account = await _resolve_page_account(db, event["account_key"])
        else:
            account = await _resolve_ig_account(db, event["account_key"])
        if account is None:
            return "no_account"

        config = (account.meta_data or {}).get("comment_auto_reply") or {}
        if not config.get("enabled"):
            return "disabled"

        text = await _generate_reply_text(
            config, event["message"], event.get("author", ""), event["object_type"]
        )
        if text is None:
            return "skipped_by_model"

        if event["object_type"] == "page":
            ok = await _reply_page_comment(account, comment_id, text)
        else:
            ok = await _reply_ig_comment(account, comment_id, text)
        if not ok:
            await _release_comment(comment_id)
            return "send_failed"
        return "replied"
    except Exception as exc:
        logger.error("comment auto-reply failed for %s: %s", comment_id, exc, exc_info=True)
        try:
            await _release_comment(comment_id)
        except Exception:
            pass
        return "error"


async def process_comment_events(db: AsyncSession, body: dict) -> dict:
    """Handle every comment event in a webhook payload."""
    stats = {"events": 0, "replied": 0, "skipped": 0, "errors": 0}
    for event in parse_comment_events(body):
        stats["events"] += 1
        outcome = await handle_comment_event(db, event)
        if outcome == "replied":
            stats["replied"] += 1
        elif outcome in ("error", "dedup_error", "send_failed"):
            stats["errors"] += 1
        else:
            stats["skipped"] += 1
    return stats
