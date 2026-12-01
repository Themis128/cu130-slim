"""Telegram Bot API router — credentials, webhook, send, auto-reply, bot.

Official docs: https://core.telegram.org/bots/api

Accounts use ``platform="telegram"`` with bot token stored encrypted.
Inbound updates arrive via ``POST /telegram/webhook/{account_id}`` with
optional ``X-Telegram-Bot-Api-Secret-Token`` verification.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.auth import get_current_user
from app.api.deps import TeamId, check_quota
from app.core.config import settings
from app.core.security import decrypt_token, encrypt_token
from app.db.session import get_db
from app.models.analytics import AnalyticsEvent
from app.models.social_account import SocialAccount
from app.models.telegram_message import TelegramChannelMessage
from app.models.user import User
from app.services.telegram_agent import _agent_cfg, agent_enabled, maybe_welcome_member
from app.services.telegram_api import (
    TELEGRAM_ALLOWED_UPDATES,
    TelegramAPIClient,
    TelegramAPIError,
    extract_callback_query,
    extract_channel_post_update,
    extract_chat_join_request,
    extract_chat_member_update,
    extract_inbound_text_update,
    extract_my_chat_member_update,
    inline_keyboard,
)
from app.services.telegram_group_watch import META_KEY as GROUP_WATCH_META_KEY
from app.services.telegram_group_watch import (
    default_group_watch_config,
    get_group_watch_from_meta,
    handle_bot_membership_change,
    handle_mistaken_botfather_command,
    handle_owner_link_command,
    list_buffered_messages,
    normalize_group_watch_config,
    process_group_message_watch,
    send_digest_for_account,
    should_auto_reply_in_group,
    upsert_watched_chat,
)
from app.services.telegram_notify import notify_channel_event

logger = logging.getLogger(__name__)
router = APIRouter()

TELEGRAM_CHANNELS_META_KEY = "telegram_channels"
_ADMIN_CHAT_TYPES = {"channel", "supergroup", "group"}


def _record_chat_membership(meta: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Upsert a ``my_chat_member`` event into ``meta[TELEGRAM_CHANNELS_META_KEY]``.

    The Bot API has no "list chats the bot belongs to" call — the only way to
    learn about channels/groups is from webhook updates, so every membership
    event is persisted here for later discovery.
    """
    chat_type = event.get("chat_type")
    if chat_type not in _ADMIN_CHAT_TYPES:
        return meta
    channels = dict(meta.get(TELEGRAM_CHANNELS_META_KEY) or {})
    chat_id = str(event["chat_id"])
    entry = dict(channels.get(chat_id) or {})
    entry.update(
        {
            "chat_id": chat_id,
            "title": event.get("chat_title") or entry.get("title") or "",
            "type": chat_type,
            "status": event.get("new_status") or "",
            "updated_at": datetime.now(UTC).isoformat(),
        }
    )
    entry.setdefault("added_at", entry["updated_at"])
    channels[chat_id] = entry
    meta = dict(meta)
    meta[TELEGRAM_CHANNELS_META_KEY] = channels
    return meta


def _record_channel_event(
    db: AsyncSession,
    account: SocialAccount,
    event_type: str,
    meta_data: dict[str, Any],
) -> None:
    """Persist a channel event for the datalake funnel pipeline.

    Rows land in ``analytics_events`` (``post_id IS NULL``) and are exported
    to ``lake/socialauto-account-events/events.json`` by ``datalake_export`` —
    member_joined/member_left/join_request carry ``invite_link_name`` for
    join-source attribution; ``channel_post`` events correlate published
    posts to join spikes.
    """
    db.add(
        AnalyticsEvent(
            team_id=account.team_id,
            social_account_id=account.id,
            event_type=event_type,
            platform="telegram",
            occurred_at=datetime.now(UTC),
            meta_data=meta_data,
        )
    )


async def _run_lead_capture(
    db: AsyncSession,
    account: SocialAccount,
    inbound: dict[str, Any],
    *,
    payload: str,
) -> Any:
    """Invoke the shared lead-capture FSM for a Telegram DM thread.

    Returns ``LeadCaptureReply`` when the flow handled the message, ``None``
    when the caller should continue the normal chatbot path.
    """
    from app.models.lead import LeadSource
    from app.services.lead_capture import handle_lead_capture_message

    return await handle_lead_capture_message(
        db,
        team_id=account.team_id,
        source=LeadSource.telegram_dm,
        social_account_id=account.id,
        thread_id=str(inbound["chat_id"]),
        inbound_text=str(inbound.get("text") or ""),
        postback_payload=payload,
        meta_data={
            "chat_type": inbound.get("chat_type") or "private",
            "chat_title": inbound.get("chat_title") or "",
        },
    )


async def _lead_enabled_and_active(account: SocialAccount, chat_id: Any, meta: dict[str, Any]) -> bool:
    """Lead prompts are bot automation: they honor the same master switch
    (``telegram_auto_reply.enabled`` — set by deactivate_bot) and the
    operator's human-handoff pause, exactly like the chatbot does."""
    auto_reply = meta.get("telegram_auto_reply", {})
    if not auto_reply.get("enabled", False):
        return False
    try:
        from app.services.telegram_chatbot import is_thread_paused

        return not await is_thread_paused(str(account.id), str(chat_id))
    except Exception:  # noqa: BLE001 — pause check fails open like is_thread_paused
        return True


async def _deliver_lead_reply(
    client: Any,
    account: SocialAccount,
    chat_id: Any,
    lead_reply: Any,
    snapshot: str | None,
) -> bool:
    """Send the FSM's reply; on Telegram failure restore the pre-handle
    session so the user is re-asked the question they never saw."""
    from app.models.lead import LeadSource
    from app.services.lead_capture import restore_lead_session

    markup = _lead_markup(lead_reply)
    try:
        if markup:
            await client.send_message_with_markup(chat_id, lead_reply.text, markup)
        else:
            await client.send_message(chat_id, lead_reply.text)
        return True
    except TelegramAPIError:
        await restore_lead_session(LeadSource.telegram_dm, account.team_id, str(chat_id), snapshot)
        raise


def _lead_markup(reply: Any) -> dict[str, Any] | None:
    """Map Messenger-style quick_replies to a Telegram inline keyboard."""
    qrs = getattr(reply, "quick_replies", None) or []
    if not qrs:
        return None
    rows = [
        [{"text": str(qr.get("title") or "")[:40], "callback_data": str(qr.get("payload") or "")[:64]}]
        for qr in qrs[:8]
        if qr.get("title") and qr.get("payload")
    ]
    return inline_keyboard(rows) if rows else None


async def _handle_funnel_decision_callback(
    db: AsyncSession,
    account: SocialAccount,
    client: TelegramAPIClient,
    callback: dict[str, Any],
    data: str,
    response: dict[str, Any],
) -> None:
    """Owner-only approve/reject for funnel_brain proposals (``fd:<id>:<a|r>``)."""
    from app.services.funnel_brain import decision_payload, resolve_decision

    callback_id = str(callback.get("callback_id") or "")
    parts = data.split(":")
    action = {"a": "approve", "r": "reject"}.get(parts[2]) if len(parts) == 3 else None
    try:
        decision_id = uuid.UUID(parts[1]) if len(parts) == 3 else None
    except (TypeError, ValueError):
        decision_id = None
    if not decision_id or not action:
        await client.answer_callback_query(callback_id, text="bad funnel action", show_alert=True)
        response["callback_answered"] = True
        response["funnel_decision"] = "invalid"
        return

    from_user = str(callback.get("from_user_id") or "")
    if from_user != _owner_chat_id():
        await client.answer_callback_query(callback_id, text="owner only", show_alert=True)
        response["callback_answered"] = True
        response["funnel_decision"] = "forbidden"
        return

    try:
        row = await resolve_decision(db, decision_id, action, actor=f"telegram:{from_user}")
        await db.commit()
    except Exception as exc:  # noqa: BLE001 — report on the button, don't 500 the webhook
        await db.rollback()
        logger.warning("funnel decision callback failed: %s", _sanitize(str(exc)))
        await client.answer_callback_query(callback_id, text=f"failed: {str(exc)[:120]}", show_alert=True)
        response["callback_answered"] = True
        response["funnel_decision"] = "error"
        return

    payload = decision_payload(row)
    label = payload.get("target_ref") or payload.get("kind") or "decision"
    text = f"Funnel decision {payload['status']}: {payload['kind']} — {label}"
    try:
        chat_id = callback.get("chat_id")
        if chat_id:
            await client.send_message(chat_id, text, reply_to_message_id=callback.get("message_id"))
    except Exception as exc:  # noqa: BLE001 — the toast still confirms the tap
        logger.warning("funnel decision confirm send failed: %s", _sanitize(str(exc)))
    await client.answer_callback_query(callback_id, text=payload["status"])
    response["callback_answered"] = True
    response["funnel_decision"] = payload["status"]


def _log_channel_post(
    db: AsyncSession,
    account: SocialAccount,
    chat_id: Any,
    result: Any,
    kind: str,
    has_media: bool,
) -> None:
    """Queue a ``channel_post`` event when the send targets a known channel.

    Only chats the webhook discovered (or the managed channel) are logged —
    DM sends never leave a data trail.
    """
    meta = account.meta_data or {}
    channels = meta.get(TELEGRAM_CHANNELS_META_KEY) or {}
    managed = meta.get("telegram_channel") or {}
    cid = str(chat_id)
    if cid not in channels and cid != str(managed.get("chat_id") or ""):
        return
    msgs = result if isinstance(result, list) else [result]
    _record_channel_event(
        db,
        account,
        "channel_post",
        {
            "chat_id": cid,
            "chat_title": (channels.get(cid) or {}).get("title") or managed.get("title"),
            "kind": kind,
            "has_media": has_media,
            "message_ids": [m.get("message_id") for m in msgs if isinstance(m, dict)],
        },
    )


async def _safe_log_channel_post(
    db: AsyncSession,
    account: SocialAccount,
    chat_id: Any,
    result: Any,
    kind: str,
    has_media: bool,
) -> None:
    """Best-effort channel-post logging — never fails the send response."""
    try:
        _log_channel_post(db, account, chat_id, result, kind, has_media)
        await db.commit()
    except Exception:  # noqa: BLE001 — logging failure must not fail a send
        logger.warning("channel_post event log failed", exc_info=True)
        await db.rollback()


def _sanitize(text: str, max_len: int = 400) -> str:
    return (text or "").replace("\n", "\\n").replace("\r", "\\r")[:max_len]


async def _get_telegram_account(
    db: AsyncSession,
    account_id: uuid.UUID,
    user: User,
) -> SocialAccount:
    result = await db.execute(select(SocialAccount).where(SocialAccount.id == account_id))
    account = result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    if account.platform != "telegram":
        raise HTTPException(status_code=400, detail="This endpoint requires a Telegram account")
    if user.email != settings.SOCIAL_ADMIN_EMAIL:
        from app.models.user import TeamMember

        mem = await db.execute(
            select(TeamMember).where(
                TeamMember.team_id == account.team_id,
                TeamMember.user_id == user.id,
            )
        )
        if mem.scalar_one_or_none() is None:
            raise HTTPException(status_code=403, detail="Not authorized to manage this account")
    return account


def _token_bytes(raw: str | bytes) -> bytes:
    if isinstance(raw, bytes):
        return raw
    return raw.encode()


def _decrypt_bot_token(account: SocialAccount) -> str:
    meta = account.meta_data or {}
    raw = meta.get("bot_token_enc") or ""
    if raw:
        try:
            return decrypt_token(_token_bytes(raw))
        except Exception:
            pass
    if account.access_token_enc:
        try:
            return decrypt_token(_token_bytes(account.access_token_enc))
        except Exception:
            pass
    raise HTTPException(
        status_code=400,
        detail="No Telegram bot token stored. Add credentials first.",
    )


def _client_for(account: SocialAccount) -> TelegramAPIClient:
    return TelegramAPIClient(_decrypt_bot_token(account))


def _owner_chat_id() -> str:
    return (getattr(settings, "TELEGRAM_OWNER_CHAT_ID", "") or "7017840434").strip()


async def _dm_owner(account: SocialAccount, text: str) -> None:
    """DM the owner via the same community bot — notify on every member event."""
    chat_id = _owner_chat_id()
    if not chat_id:
        return
    try:
        await _client_for(account).send_message(
            int(chat_id),
            text,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Telegram owner DM failed: %s", exc)


def _channel_name_for(chat_id: str, chat_title: str = "") -> str:
    """Map a channel chat_id to its logical name via the TG_CH_* env map
    (same map the Telethon archiver uses). Unmapped channels get a
    readable slug from the chat title so the archive stays queryable —
    the raw chat_id is the last-resort fallback."""
    for name in ("critical", "ops", "intel", "digest"):
        if os.environ.get(f"TG_CH_{name.upper()}") == chat_id:
            return name
    if chat_title:
        slug = re.sub(r"[^a-z0-9]+", "-", chat_title.lower()).strip("-")
        if slug:
            return slug[:40]
    return chat_id


def _webhook_base() -> str:
    base = (getattr(settings, "TELEGRAM_WEBHOOK_BASE", None) or "").rstrip("/")
    if base:
        return base
    # Prefer public tunnel / production API host when configured via media public URL
    media = (getattr(settings, "MEDIA_PUBLIC_BASE_URL", None) or "").rstrip("/")
    if media.startswith("https://"):
        # MEDIA_PUBLIC_BASE_URL is often https://social.cloudless.gr/media — strip path
        from urllib.parse import urlparse

        parsed = urlparse(media)
        return f"{parsed.scheme}://{parsed.netloc}/api/v1"
    return "https://social.cloudless.gr/api/v1"


def _webhook_url_for(account_id: uuid.UUID) -> str:
    return f"{_webhook_base()}/telegram/webhook/{account_id}"


def _new_webhook_secret() -> str:
    # Telegram allows A-Z a-z 0-9 _ -
    return secrets.token_urlsafe(32).replace("=", "").replace("/", "_").replace("+", "-")[:64]


# ── Schemas ──────────────────────────────────────────────────────────


class TelegramConnectRequest(BaseModel):
    bot_token: str = Field(..., description="BotFather authentication token")
    set_webhook: bool = Field(True, description="Register HTTPS webhook after connect")


class TelegramCredentialsUpdate(BaseModel):
    bot_token: str = Field(..., description="BotFather authentication token")
    set_webhook: bool = Field(False, description="Also register webhook after update")


class SendMessageRequest(BaseModel):
    chat_id: int | str = Field(..., description="Telegram chat id (user must message the bot first)")
    text: str = Field(..., min_length=1, max_length=4096)
    parse_mode: str | None = None
    disable_notification: bool = False
    buttons: list[list[dict[str, str]]] | None = Field(None, description="Inline keyboard rows: [{'text':..., 'url'|'callback_data':...}]")


class SendPhotoRequest(BaseModel):
    chat_id: int | str
    photo: str = Field(..., description="Public HTTPS URL or Telegram file_id")
    caption: str | None = Field(None, max_length=1024)
    parse_mode: str | None = None
    buttons: list[list[dict[str, str]]] | None = None


class SendMediaGroupRequest(BaseModel):
    chat_id: int | str
    media: list[dict[str, Any]] = Field(..., description="2-10 items: {'type':'photo'|'video','media':url|file_id,'caption'?}")


class SendPollRequest(BaseModel):
    chat_id: int | str
    question: str = Field(..., min_length=1, max_length=300)
    options: list[str] = Field(..., min_length=2, max_length=10)
    is_anonymous: bool = True
    allows_multiple_answers: bool = False


class PinMessageRequest(BaseModel):
    chat_id: int | str
    message_id: int


class ChatDescriptionRequest(BaseModel):
    chat_id: int | str
    description: str = Field(..., max_length=255)


class InviteLinkRequest(BaseModel):
    chat_id: int | str
    name: str | None = Field(None, max_length=64, description="Link label for source attribution (e.g. ig/threads)")
    expire_date: int | None = None
    member_limit: int | None = Field(None, ge=1, le=99999)
    creates_join_request: bool = False
    regenerate: bool = Field(
        False,
        description=(
            "When no options are provided, return the existing primary invite link via getChat "
            "instead of exporting (which revokes the old primary link). Set regenerate=true to "
            "force exportChatInviteLink."
        ),
    )


class ChannelConfigRequest(BaseModel):
    chat_id: int | str = Field(..., description="chat_id of the managed channel")


class DeleteMessageRequest(BaseModel):
    chat_id: int | str
    message_id: int


class AutoReplyConfig(BaseModel):
    enabled: bool = False
    system_prompt: str = "You are a helpful assistant for {business_name}. Reply concisely and professionally in the same language as the incoming message."
    model: str = "ai/qwen3:8b-q4_K_M"
    fallback_text: str = "Thanks for your message! I will get back to you soon."
    max_tokens: int = 300
    temperature: float = 0.7
    cooldown_seconds: int = 300
    reply_to_spam: bool = False
    reply_to_greetings: bool = True


class BotConfig(BaseModel):
    name: str = "Cloudless Assistant"
    enabled: bool = False
    system_prompt: str = "You are a helpful assistant for {business_name}. Reply concisely and professionally in the same language as the incoming message."
    model: str = "ai/qwen3:8b-q4_K_M"
    fallback_text: str = "Thanks for your message! I will get back to you soon."
    max_tokens: int = 300
    temperature: float = 0.7
    cooldown_seconds: int = 300
    reply_to_spam: bool = False
    reply_to_greetings: bool = True


class BotCreateRequest(BaseModel):
    name: str = "Cloudless Assistant"
    personality: str = "professional_friendly"
    language: str = "auto"
    custom_prompt: str | None = None


class WatchedChat(BaseModel):
    chat_id: str
    title: str = ""
    type: str = "supergroup"


class GroupWatchConfig(BaseModel):
    """Keep the owner updated from Telegram groups via Bot API webhooks."""

    enabled: bool = False
    owner_chat_id: str | None = None
    owner_username: str | None = None
    watched_chats: list[WatchedChat] = Field(default_factory=list)
    watch_all_groups: bool = True
    keywords: list[str] = Field(default_factory=lambda: list(default_group_watch_config()["keywords"]))
    alert_on_bot_mention: bool = True
    alert_on_keywords: bool = True
    forward_alert_messages: bool = False
    digest_enabled: bool = True
    digest_hour: int = Field(9, ge=0, le=23)
    digest_max_messages: int = Field(40, ge=5, le=100)
    auto_reply_groups_only_when_mentioned: bool = True


PERSONALITY_PRESETS = {
    "professional_friendly": (
        "You are {bot_name} for {business_name}. You are professional yet friendly. "
        "Reply in the same language as the incoming message (Greek or English). "
        "Be concise (2-3 sentences). Never make up facts or prices — if unsure, say you will follow up."
    ),
    "casual": ("You are {bot_name} for {business_name}. You are casual and approachable. Reply in the same language as the incoming message. Keep it short."),
    "formal": ("You are {bot_name} for {business_name}. You are formal and precise. Reply in the same language as the incoming message."),
    "support": ("You are {bot_name}, a customer support assistant for {business_name}. Be helpful and patient. Never invent information."),
    "sales": ("You are {bot_name}, a sales assistant for {business_name}. Be enthusiastic but not pushy. Never make up prices."),
}


# ── Connect / credentials ────────────────────────────────────────────


@router.post("/connect", response_model=dict)
async def connect_telegram_bot(
    body: TelegramConnectRequest,
    team_id: TeamId,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Create a Telegram bot account from a BotFather token."""
    await check_quota("social_accounts", team_id, db)
    try:
        client = TelegramAPIClient(body.bot_token)
        me = await client.get_me()
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid bot token: {exc}") from exc

    bot_id = str(me.get("id") or "")
    username = me.get("username") or ""
    display = me.get("first_name") or username or "Telegram Bot"
    if not bot_id:
        raise HTTPException(status_code=400, detail="getMe did not return a bot id")

    existing = await db.execute(
        select(SocialAccount).where(
            SocialAccount.team_id == team_id,
            SocialAccount.platform == "telegram",
            SocialAccount.account_id == bot_id,
        )
    )
    account = existing.scalar_one_or_none()
    enc = encrypt_token(body.bot_token)
    secret = _new_webhook_secret()
    meta: dict[str, Any] = {
        "bot_token_enc": enc.decode() if isinstance(enc, bytes) else enc,
        "bot_id": bot_id,
        "bot_username": username,
        "credentials_configured": True,
        "webhook_secret": secret,
        "can_join_groups": me.get("can_join_groups"),
        "can_read_all_group_messages": me.get("can_read_all_group_messages"),
        "supports_inline_queries": me.get("supports_inline_queries"),
    }

    if account:
        account.access_token_enc = enc if isinstance(enc, bytes) else enc.encode()
        account.username = username or account.username
        account.display_name = display
        account.status = "active"
        account.meta_data = {**(account.meta_data or {}), **meta}
        flag_modified(account, "meta_data")
    else:
        account = SocialAccount(
            team_id=team_id,
            platform="telegram",
            account_id=bot_id,
            username=username or None,
            display_name=display,
            account_type="bot",
            is_business=True,
            access_token_enc=enc if isinstance(enc, bytes) else enc.encode(),
            scopes=["bot"],
            status="active",
            meta_data=meta,
        )
        db.add(account)

    await db.flush()

    webhook_result = None
    if body.set_webhook:
        webhook_result = await _register_webhook(account, client)

    await db.commit()
    await db.refresh(account)

    return {
        "status": "ok",
        "account_id": str(account.id),
        "bot_id": bot_id,
        "bot_username": username,
        "display_name": display,
        "webhook": webhook_result,
    }


@router.put("/{account_id}/credentials", response_model=dict)
async def update_telegram_credentials(
    account_id: uuid.UUID,
    body: TelegramCredentialsUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    try:
        client = TelegramAPIClient(body.bot_token)
        me = await client.get_me()
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid bot token: {exc}") from exc

    bot_id = str(me.get("id") or "")
    username = me.get("username") or ""
    enc = encrypt_token(body.bot_token)
    meta = dict(account.meta_data or {})
    meta.update(
        {
            "bot_token_enc": enc.decode() if isinstance(enc, bytes) else enc,
            "bot_id": bot_id,
            "bot_username": username,
            "credentials_configured": True,
        }
    )
    if not meta.get("webhook_secret"):
        meta["webhook_secret"] = _new_webhook_secret()

    account.access_token_enc = enc if isinstance(enc, bytes) else enc.encode()
    account.account_id = bot_id or account.account_id
    account.username = username or account.username
    account.display_name = me.get("first_name") or username or account.display_name
    account.status = "active"
    account.meta_data = meta
    flag_modified(account, "meta_data")

    webhook_result = None
    if body.set_webhook:
        webhook_result = await _register_webhook(account, client)

    await db.commit()
    return {
        "status": "ok",
        "credentials_stored": True,
        "bot_id": bot_id,
        "bot_username": username,
        "webhook": webhook_result,
    }


async def _register_webhook(account: SocialAccount, client: TelegramAPIClient) -> dict[str, Any]:
    meta = dict(account.meta_data or {})
    secret = meta.get("webhook_secret") or _new_webhook_secret()
    meta["webhook_secret"] = secret
    url = _webhook_url_for(account.id)
    try:
        ok = await client.set_webhook(
            url,
            secret_token=secret,
            allowed_updates=list(TELEGRAM_ALLOWED_UPDATES),
            drop_pending_updates=False,
        )
        meta["webhook_url"] = url
        meta["webhook_set"] = bool(ok)
        account.meta_data = meta
        flag_modified(account, "meta_data")
        info = await client.get_webhook_info()
        return {"ok": bool(ok), "url": url, "info": info}
    except (TelegramAPIError, ValueError) as exc:
        meta["webhook_set"] = False
        meta["webhook_error"] = str(exc)
        account.meta_data = meta
        flag_modified(account, "meta_data")
        return {"ok": False, "url": url, "error": str(exc)}


@router.post("/{account_id}/setup-webhook", response_model=dict)
async def setup_telegram_webhook(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Call official setWebhook for this bot account."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    result = await _register_webhook(account, client)
    await db.commit()
    if not result.get("ok"):
        raise HTTPException(status_code=502, detail=result.get("error") or "setWebhook failed")
    return {"status": "ok", **result}


@router.post("/{account_id}/delete-webhook", response_model=dict)
async def delete_telegram_webhook(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        ok = await client.delete_webhook()
    except TelegramAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    meta = dict(account.meta_data or {})
    meta["webhook_set"] = False
    meta.pop("webhook_url", None)
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return {"status": "ok", "deleted": bool(ok)}


@router.get("/{account_id}/setup-status", response_model=dict)
async def get_setup_status(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    meta = account.meta_data or {}
    has_creds = bool(meta.get("credentials_configured") or meta.get("bot_token_enc"))
    webhook_url = meta.get("webhook_url") or _webhook_url_for(account.id)
    me = None
    webhook_info = None
    token_valid = False
    if has_creds:
        try:
            client = _client_for(account)
            me = await client.get_me()
            token_valid = True
            webhook_info = await client.get_webhook_info()
        except Exception as exc:
            logger.debug("Telegram setup-status live check failed: %s", _sanitize(str(exc)))

    live_url = (webhook_info or {}).get("url") or ""
    webhook_ok = bool(live_url) and live_url.startswith("https://")

    next_step = "setup_complete"
    if not has_creds:
        next_step = "Create a bot with @BotFather, then paste the token via Connect / credentials"
    elif not token_valid:
        next_step = "Bot token is invalid — update credentials"
    elif not webhook_ok:
        next_step = "Call Setup Webhook so Telegram can POST updates to SocialAuto (requires public HTTPS, e.g. social.cloudless.gr)"
    elif not (meta.get("telegram_auto_reply") or {}).get("enabled"):
        next_step = "Enable auto-reply or create a bot persona"

    return {
        "account_exists": True,
        "credentials_configured": has_creds,
        "token_valid": token_valid,
        "webhook_set": webhook_ok or bool(meta.get("webhook_set")),
        "webhook_url": live_url or webhook_url,
        "webhook_info": webhook_info,
        "bot": me,
        "bot_username": meta.get("bot_username") or account.username,
        "bot_id": meta.get("bot_id") or account.account_id,
        "can_send_messages": token_valid,
        "next_step": next_step,
        "note": ("Bots cannot start chats — the user must message the bot first (https://core.telegram.org/bots)."),
    }


# ── Send ─────────────────────────────────────────────────────────────


@router.post("/{account_id}/send", response_model=dict)
async def send_message(
    account_id: uuid.UUID,
    body: SendMessageRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        markup = inline_keyboard(body.buttons) if body.buttons else None
        if markup:
            result = await client.send_message_with_markup(
                body.chat_id,
                body.text,
                markup,
                parse_mode=body.parse_mode,
                disable_notification=body.disable_notification,
            )
        else:
            result = await client.send_message(
                body.chat_id,
                body.text,
                parse_mode=body.parse_mode,
                disable_notification=body.disable_notification,
            )
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await _safe_log_channel_post(db, account, body.chat_id, result, "message", has_media=False)
    return {"status": "ok", "message": result}


@router.post("/{account_id}/send-photo", response_model=dict)
async def send_photo(
    account_id: uuid.UUID,
    body: SendPhotoRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Send a photo by public URL or file_id, optional caption + buttons."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        result = await client.send_photo(
            body.chat_id,
            body.photo,
            caption=body.caption,
            parse_mode=body.parse_mode,
            reply_markup=inline_keyboard(body.buttons) if body.buttons else None,
        )
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await _safe_log_channel_post(db, account, body.chat_id, result, "photo", has_media=True)
    return {"status": "ok", "message": result}


@router.post("/{account_id}/send-media-group", response_model=dict)
async def send_media_group(
    account_id: uuid.UUID,
    body: SendMediaGroupRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Send a 2-10 item photo/video album (official sendMediaGroup)."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        result = await client.send_media_group(body.chat_id, body.media)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await _safe_log_channel_post(db, account, body.chat_id, result, "media_group", has_media=True)
    return {"status": "ok", "messages": result}


@router.post("/{account_id}/send-poll", response_model=dict)
async def send_poll(
    account_id: uuid.UUID,
    body: SendPollRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        result = await client.send_poll(
            body.chat_id,
            body.question,
            body.options,
            is_anonymous=body.is_anonymous,
            allows_multiple_answers=body.allows_multiple_answers,
        )
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await _safe_log_channel_post(db, account, body.chat_id, result, "poll", has_media=False)
    return {"status": "ok", "message": result}


@router.post("/{account_id}/pin", response_model=dict)
async def pin_message(
    account_id: uuid.UUID,
    body: PinMessageRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        ok = await client.pin_chat_message(body.chat_id, body.message_id)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "ok", "pinned": ok}


@router.post("/{account_id}/unpin", response_model=dict)
async def unpin_message(
    account_id: uuid.UUID,
    body: PinMessageRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        ok = await client.unpin_chat_message(body.chat_id, body.message_id)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "ok", "unpinned": ok}


@router.post("/{account_id}/delete-message", response_model=dict)
async def delete_message(
    account_id: uuid.UUID,
    body: DeleteMessageRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        ok = await client.delete_message(body.chat_id, body.message_id)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "ok", "deleted": ok}


@router.get("/{account_id}/chat-members", response_model=dict)
async def chat_members(
    account_id: uuid.UUID,
    chat_id: int | str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Member count for a chat/channel the bot can see."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        count = await client.get_chat_member_count(chat_id)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "ok", "chat_id": str(chat_id), "member_count": count}


# ── Channel administration ───────────────────────────────────────────
# Channels the bot administers are discovered from ``my_chat_member``
# webhook updates (Telegram has no "list my chats" call) and recorded in
# ``meta_data[TELEGRAM_CHANNELS_META_KEY]`` keyed by chat_id.


@router.get("/{account_id}/channels", response_model=dict)
async def list_channels(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Channels/groups the bot has been added to (from webhook events)."""
    account = await _get_telegram_account(db, account_id, user)
    channels = (account.meta_data or {}).get(TELEGRAM_CHANNELS_META_KEY) or {}
    return {
        "status": "ok",
        "channels": sorted(channels.values(), key=lambda c: c.get("updated_at") or "", reverse=True),
    }


@router.get("/{account_id}/chat-info", response_model=dict)
async def chat_info(
    account_id: uuid.UUID,
    chat_id: int | str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Chat details + member count + whether the bot is an administrator."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        chat = await client.get_chat(chat_id)
        count = await client.get_chat_member_count(chat_id)
        me = await client.get_me()
        member = await client.get_chat_member(chat_id, int(me.get("id") or 0))
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "status": "ok",
        "chat": chat,
        "member_count": count,
        "bot_member": member,
        "bot_is_admin": member.get("status") == "administrator",
    }


@router.get("/{account_id}/chat-admins", response_model=dict)
async def chat_admins(
    account_id: uuid.UUID,
    chat_id: int | str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Administrator list for a chat the bot can see."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        admins = await client.get_chat_administrators(chat_id)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "status": "ok",
        "chat_id": str(chat_id),
        "administrators": [
            {
                "status": a.get("status"),
                "user_id": (a.get("user") or {}).get("id"),
                "username": (a.get("user") or {}).get("username"),
                "is_bot": (a.get("user") or {}).get("is_bot"),
            }
            for a in admins
        ],
    }


@router.put("/{account_id}/chat-description", response_model=dict)
async def set_chat_description(
    account_id: uuid.UUID,
    body: ChatDescriptionRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Set a channel/group description (bot must be admin)."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        ok = await client.set_chat_description(body.chat_id, body.description)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "ok", "chat_id": str(body.chat_id), "updated": ok}


@router.post("/{account_id}/invite-link", response_model=dict)
async def create_invite_link(
    account_id: uuid.UUID,
    body: InviteLinkRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Create a named invite link (source attribution) or export the primary link."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        if body.name or body.expire_date or body.member_limit or body.creates_join_request:
            link = await client.create_chat_invite_link(
                body.chat_id,
                name=body.name,
                expire_date=body.expire_date,
                member_limit=body.member_limit,
                creates_join_request=body.creates_join_request,
            )
        else:
            if body.regenerate:
                link = {"invite_link": await client.export_chat_invite_link(body.chat_id)}
            else:
                chat = await client.get_chat(body.chat_id)
                primary = (chat or {}).get("invite_link") or ""
                if primary:
                    link = {"invite_link": primary}
                else:
                    link = {"invite_link": await client.export_chat_invite_link(body.chat_id)}
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if body.name:
        # Persist named links on the channel record — they are the funnel's
        # join-source attribution keys (ig / threads / website).
        meta = dict(account.meta_data or {})
        channels = dict(meta.get(TELEGRAM_CHANNELS_META_KEY) or {})
        entry = dict(channels.get(str(body.chat_id)) or {})
        entry.setdefault("chat_id", str(body.chat_id))
        entry.setdefault("type", "channel")
        links = list(entry.get("invite_links") or [])
        links.append(
            {
                "name": body.name,
                "invite_link": link.get("invite_link"),
                "creates_join_request": bool(link.get("creates_join_request")),
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        entry["invite_links"] = links
        channels[str(body.chat_id)] = entry
        meta[TELEGRAM_CHANNELS_META_KEY] = channels
        account.meta_data = meta
        flag_modified(account, "meta_data")
        await db.commit()
    return {"status": "ok", "chat_id": str(body.chat_id), "invite_link": link}


@router.get("/{account_id}/channel-config", response_model=dict)
async def get_channel_config(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The channel marked as managed by SocialAuto (set via PUT)."""
    account = await _get_telegram_account(db, account_id, user)
    return {
        "status": "ok",
        "channel": (account.meta_data or {}).get("telegram_channel") or None,
    }


@router.put("/{account_id}/channel-config", response_model=dict)
async def set_channel_config(
    account_id: uuid.UUID,
    body: ChannelConfigRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Mark a discovered chat as the managed channel (verifies bot access)."""
    account = await _get_telegram_account(db, account_id, user)
    client = _client_for(account)
    try:
        chat = await client.get_chat(body.chat_id)
    except (TelegramAPIError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    meta = dict(account.meta_data or {})
    meta["telegram_channel"] = {
        "chat_id": str(body.chat_id),
        "title": chat.get("title") or "",
        "type": chat.get("type") or "",
        "set_at": datetime.now(UTC).isoformat(),
    }
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return {"status": "ok", "channel": meta["telegram_channel"]}


@router.get("/{account_id}/notify-config", response_model=dict)
async def get_notify_config(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Notification routing status — no secrets, just booleans."""
    await _get_telegram_account(db, account_id, user)
    slack_webhook = bool((settings.SLACK_TELEGRAM_WEBHOOK_URL or "").strip() or (settings.SLACK_WEBHOOK_URL or "").strip())
    slack_token = bool((settings.SLACK_BOT_TOKEN or "").strip() or (settings.SLACK_ACCESS_TOKEN or "").strip())
    email_to = (settings.TELEGRAM_NOTIFY_EMAIL or "").strip() or (settings.DIGEST_EMAIL_TO or "").strip()
    return {
        "status": "ok",
        "slack": {
            "configured": slack_webhook or (slack_token and bool((settings.SLACK_TELEGRAM_CHANNEL_ID or settings.SLACK_CHANNEL_ID or "").strip())),
            "dedicated_channel": bool((settings.SLACK_TELEGRAM_CHANNEL_ID or "").strip()),
        },
        "email": {
            "configured": bool(email_to and settings.SMTP_HOST),
            "recipient": email_to,
        },
    }


# ── Auto-reply ───────────────────────────────────────────────────────


@router.get("/{account_id}/auto-reply", response_model=AutoReplyConfig)
async def get_auto_reply_config(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    config = (account.meta_data or {}).get("telegram_auto_reply", {})
    return AutoReplyConfig(**config)


@router.put("/{account_id}/auto-reply", response_model=AutoReplyConfig)
async def update_auto_reply_config(
    account_id: uuid.UUID,
    body: AutoReplyConfig,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    if body.enabled:
        from app.api.deps import check_plan_feature

        await check_plan_feature("dm_auto_reply", account.team_id, db)
    meta = dict(account.meta_data or {})
    meta["telegram_auto_reply"] = body.model_dump()
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return body


# ── Bot builder ──────────────────────────────────────────────────────


@router.post("/{account_id}/bot/create")
async def create_bot(
    account_id: uuid.UUID,
    req: BotCreateRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    business_name = account.display_name or account.username or "Cloudless"
    if req.custom_prompt:
        system_prompt = req.custom_prompt.replace("{business_name}", business_name)
    else:
        preset = PERSONALITY_PRESETS.get(req.personality, PERSONALITY_PRESETS["professional_friendly"])
        system_prompt = preset.replace("{bot_name}", req.name).replace("{business_name}", business_name)
    if req.language and req.language != "auto":
        lang_names = {"en": "English", "el": "Greek (Ελληνικά)"}
        system_prompt += f" Always reply in {lang_names.get(req.language, req.language)}."

    from app.api.deps import check_plan_feature

    await check_plan_feature("dm_auto_reply", account.team_id, db)
    bot_config = BotConfig(name=req.name, enabled=True, system_prompt=system_prompt)
    meta = dict(account.meta_data or {})
    meta["telegram_bot"] = bot_config.model_dump()
    meta["telegram_auto_reply"] = {
        "enabled": True,
        "system_prompt": system_prompt,
        "model": bot_config.model,
        "fallback_text": bot_config.fallback_text,
        "max_tokens": bot_config.max_tokens,
        "cooldown_seconds": bot_config.cooldown_seconds,
        "temperature": bot_config.temperature,
        "reply_to_spam": bot_config.reply_to_spam,
        "reply_to_greetings": bot_config.reply_to_greetings,
    }
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()

    brand_indexed = 0
    try:
        from app.models.brand import Brand
        from app.services.telegram_chatbot import index_brand_knowledge

        brand = (await db.execute(select(Brand).where(Brand.team_id == account.team_id))).scalars().first()
        if brand:
            brand_indexed = await index_brand_knowledge(
                str(account.team_id),
                {
                    "name": brand.name,
                    "tagline": getattr(brand, "tagline", None),
                    "positioning_statement": getattr(brand, "positioning_statement", None),
                    "mission": getattr(brand, "mission", None),
                    "industry": getattr(brand, "industry", None),
                    "values": getattr(brand, "values", []),
                    "target_audience": getattr(brand, "target_audience", {}),
                    "competitor_names": getattr(brand, "competitor_names", []),
                },
            )
    except Exception as exc:
        logger.warning("Telegram brand indexing failed: %s", _sanitize(str(exc)))

    return {"status": "ok", "bot": bot_config.model_dump(), "brand_indexed": brand_indexed}


@router.get("/{account_id}/bot")
async def get_bot(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    bot = (account.meta_data or {}).get("telegram_bot")
    if not bot:
        return {"exists": False, "bot": None}
    return {"exists": True, "bot": bot}


@router.put("/{account_id}/bot")
async def update_bot(
    account_id: uuid.UUID,
    config: BotConfig,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    meta = dict(account.meta_data or {})
    meta["telegram_bot"] = config.model_dump()
    meta["telegram_auto_reply"] = {
        "enabled": config.enabled,
        "system_prompt": config.system_prompt,
        "model": config.model,
        "fallback_text": config.fallback_text,
        "max_tokens": config.max_tokens,
        "cooldown_seconds": config.cooldown_seconds,
        "temperature": config.temperature,
        "reply_to_spam": config.reply_to_spam,
        "reply_to_greetings": config.reply_to_greetings,
    }
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return {"status": "ok", "bot": config.model_dump()}


@router.post("/{account_id}/bot/activate")
async def activate_bot(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    from app.api.deps import check_plan_feature

    await check_plan_feature("dm_auto_reply", account.team_id, db)
    meta = dict(account.meta_data or {})
    bot = meta.get("telegram_bot")
    if not bot:
        raise HTTPException(status_code=400, detail="No bot found — create one first")
    bot["enabled"] = True
    meta["telegram_bot"] = bot
    auto = meta.get("telegram_auto_reply", {})
    auto["enabled"] = True
    meta["telegram_auto_reply"] = auto
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return {"status": "ok", "enabled": True}


@router.post("/{account_id}/bot/deactivate")
async def deactivate_bot(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    meta = dict(account.meta_data or {})
    bot = meta.get("telegram_bot")
    if not bot:
        raise HTTPException(status_code=400, detail="No bot found")
    bot["enabled"] = False
    meta["telegram_bot"] = bot
    auto = meta.get("telegram_auto_reply", {})
    auto["enabled"] = False
    meta["telegram_auto_reply"] = auto
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return {"status": "ok", "enabled": False}


@router.get("/{account_id}/bot/personalities")
async def list_personalities(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_telegram_account(db, account_id, user)
    return {"personalities": list(PERSONALITY_PRESETS.keys())}


# ── Group watch (digests + keyword alerts) ───────────────────────────


@router.get("/{account_id}/group-watch", response_model=GroupWatchConfig)
async def get_group_watch(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    cfg = get_group_watch_from_meta(account.meta_data)
    return GroupWatchConfig(
        **{
            **cfg,
            "watched_chats": [WatchedChat(**c) if isinstance(c, dict) else WatchedChat(chat_id=str(c)) for c in (cfg.get("watched_chats") or [])],
        }
    )


@router.put("/{account_id}/group-watch", response_model=GroupWatchConfig)
async def update_group_watch(
    account_id: uuid.UUID,
    body: GroupWatchConfig,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    meta = dict(account.meta_data or {})
    normalized = normalize_group_watch_config(body.model_dump())
    meta[GROUP_WATCH_META_KEY] = normalized
    account.meta_data = meta
    flag_modified(account, "meta_data")
    # Refresh webhook so my_chat_member is subscribed
    try:
        client = _client_for(account)
        await _register_webhook(account, client)
    except Exception as exc:
        logger.warning("group-watch webhook refresh failed: %s", _sanitize(str(exc)))
    await db.commit()
    return GroupWatchConfig(
        **{
            **normalized,
            "watched_chats": [WatchedChat(**c) if isinstance(c, dict) else WatchedChat(chat_id=str(c)) for c in (normalized.get("watched_chats") or [])],
        }
    )


@router.post("/{account_id}/group-watch/add-chat")
async def add_watched_chat(
    account_id: uuid.UUID,
    body: WatchedChat,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    cfg = get_group_watch_from_meta(account.meta_data)
    title = body.title
    chat_type = body.type
    try:
        client = _client_for(account)
        info = await client.get_chat(body.chat_id)
        title = title or info.get("title") or info.get("username") or title
        chat_type = info.get("type") or chat_type
    except (TelegramAPIError, ValueError) as exc:
        logger.info("getChat optional failed for watch add: %s", _sanitize(str(exc)))
    cfg = upsert_watched_chat(cfg, chat_id=body.chat_id, title=title or "", chat_type=chat_type or "supergroup")
    cfg["enabled"] = True
    meta = dict(account.meta_data or {})
    meta[GROUP_WATCH_META_KEY] = cfg
    account.meta_data = meta
    flag_modified(account, "meta_data")
    await db.commit()
    return {"status": "ok", "config": cfg}


@router.post("/{account_id}/group-watch/digest-now")
async def trigger_group_digest_now(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    cfg = get_group_watch_from_meta(account.meta_data)
    client = _client_for(account)
    result = await send_digest_for_account(
        client=client,
        account_id=str(account.id),
        cfg=cfg,
        force=True,
    )
    return {"status": "ok", **result}


@router.get("/{account_id}/group-watch/activity")
async def get_group_watch_activity(
    account_id: uuid.UUID,
    chat_id: str | None = None,
    limit: int = 40,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    account = await _get_telegram_account(db, account_id, user)
    cfg = get_group_watch_from_meta(account.meta_data)
    chats = cfg.get("watched_chats") or []
    if chat_id:
        messages = await list_buffered_messages(str(account.id), chat_id, limit=limit)
        return {"chat_id": chat_id, "messages": messages}
    out = []
    for c in chats:
        cid = str(c.get("chat_id") if isinstance(c, dict) else c)
        msgs = await list_buffered_messages(str(account.id), cid, limit=min(limit, 20))
        out.append(
            {
                "chat_id": cid,
                "title": c.get("title") if isinstance(c, dict) else "",
                "buffered_count": len(msgs),
                "recent": msgs[:5],
            }
        )
    return {
        "owner_chat_id": cfg.get("owner_chat_id"),
        "enabled": cfg.get("enabled"),
        "chats": out,
        "link_hint": "Open a private chat with the bot and send /linkowner",
    }


@router.post("/{account_id}/group-watch/setup-links")
async def setup_group_watch_links(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Register bot commands and return official deep links for one-tap setup.

    Telegram does not allow bots to disable Group Privacy or join groups by
    themselves — those require the account owner. Deep links minimize clicks:
    - ``?start=linkowner`` opens a private chat and links the owner
    - ``?startgroup=watch`` opens the “add bot to group” picker
    Docs: https://core.telegram.org/bots/features#deep-linking
    """
    from app.services.telegram_group_watch import bot_deep_links, ensure_bot_commands

    account = await _get_telegram_account(db, account_id, user)
    meta = dict(account.meta_data or {})
    username = meta.get("bot_username") or account.username or ""
    client = _client_for(account)
    if not username:
        try:
            me = await client.get_me()
            username = me.get("username") or ""
            if username:
                meta["bot_username"] = username
                account.meta_data = meta
                flag_modified(account, "meta_data")
        except TelegramAPIError:
            pass
    commands_ok = await ensure_bot_commands(client)
    # Keep webhook subscribed to my_chat_member
    webhook = await _register_webhook(account, client)
    await db.commit()
    links = bot_deep_links(username)
    cfg = get_group_watch_from_meta(account.meta_data)
    return {
        "status": "ok",
        "bot_username": username,
        "commands_registered": commands_ok,
        "webhook": {"ok": webhook.get("ok"), "allowed_updates": (webhook.get("info") or {}).get("allowed_updates")},
        "links": links,
        "owner_linked": bool(cfg.get("owner_chat_id")),
        "owner_chat_id": cfg.get("owner_chat_id"),
        "checklist": [
            {
                "id": "link_owner",
                "done": bool(cfg.get("owner_chat_id")),
                "action": "Open link — taps Start in Telegram",
                "url": links.get("link_owner"),
            },
            {
                "id": "add_to_group",
                "done": bool(cfg.get("watched_chats")),
                "action": "Open link — pick Visibility Era 2.0",
                "url": links.get("add_to_group"),
            },
            {
                "id": "group_privacy",
                "done": False,
                "action": "BotFather → Bot Settings → Group Privacy → Turn off (API cannot do this)",
                "url": links.get("botfather_privacy"),
            },
        ],
    }


# ── Thread pause / resume ────────────────────────────────────────────


@router.post("/{account_id}/threads/pause")
async def pause_thread(
    account_id: uuid.UUID,
    body: dict,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_telegram_account(db, account_id, user)
    chat_id = str(body.get("chat_id") or "")
    if not chat_id:
        raise HTTPException(status_code=400, detail="chat_id is required")
    from app.services.telegram_chatbot import pause_thread as _pause

    await _pause(str(account_id), chat_id)
    return {"status": "ok", "paused": True}


@router.post("/{account_id}/threads/resume")
async def resume_thread(
    account_id: uuid.UUID,
    body: dict,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _get_telegram_account(db, account_id, user)
    chat_id = str(body.get("chat_id") or "")
    if not chat_id:
        raise HTTPException(status_code=400, detail="chat_id is required")
    from app.services.telegram_chatbot import resume_thread as _resume

    await _resume(str(account_id), chat_id)
    return {"status": "ok", "paused": False}


# ── Webhook ──────────────────────────────────────────────────────────

# Credential drops: "bsky <app-password>" | "viber <bot-token>" |
# "whatsapp|meta <system-user-token>". The webhook cannot run the host-side
# provision scripts, so drops are queued on the Redis list ``gate:drops``
# (secret Fernet-encrypted) for gate_capture.py's */15 consumer. Same
# convention as .devin/skills/human-gate-capture-ops/scripts/gate_capture.py.
_GATE_DROP_RE = re.compile(r"\b(bsky|viber|whatsapp|meta)[:\s]+([A-Za-z0-9_\-\.]{8,})", re.IGNORECASE)
GATE_DROPS_REDIS_KEY = "gate:drops"


async def _enqueue_gate_drop(account: SocialAccount, plat: str, secret: str, inbound: dict[str, Any]) -> None:
    import redis.asyncio as aioredis

    r = aioredis.from_url(settings.REDIS_URL)
    try:
        await r.lpush(
            GATE_DROPS_REDIS_KEY,
            json.dumps(
                {
                    "plat": plat,
                    "secret_enc": encrypt_token(secret).decode(),
                    "ts": time.time(),
                    "account_id": str(account.id),
                    "chat_id": str(inbound.get("chat_id") or ""),
                }
            ),
        )
        await r.expire(GATE_DROPS_REDIS_KEY, 7 * 24 * 3600)
    finally:
        await r.aclose()


@router.post("/webhook/{account_id}", response_model=dict)
async def receive_webhook(
    account_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    x_telegram_bot_api_secret_token: str | None = Header(None, alias="X-Telegram-Bot-Api-Secret-Token"),
):
    """Receive Telegram Update JSON (official setWebhook push)."""
    result = await db.execute(
        select(SocialAccount).where(
            SocialAccount.id == account_id,
            SocialAccount.platform == "telegram",
        )
    )
    account = result.scalar_one_or_none()
    if not account:
        raise HTTPException(status_code=404, detail="Unknown Telegram account")

    expected = (account.meta_data or {}).get("webhook_secret") or ""
    if expected:
        if not x_telegram_bot_api_secret_token or not secrets.compare_digest(expected, x_telegram_bot_api_secret_token):
            raise HTTPException(status_code=403, detail="Invalid webhook secret token")

    try:
        update = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc

    if not isinstance(update, dict):
        return {"status": "ok", "ignored": True}

    meta = dict(account.meta_data or {})
    watch_cfg = get_group_watch_from_meta(meta)
    bot_username = meta.get("bot_username") or account.username
    response: dict[str, Any] = {"status": "ok"}

    # ── my_chat_member: bot added/removed/promoted in a group ──
    membership = extract_my_chat_member_update(update)
    if membership:
        try:
            client = _client_for(account)
            watch_cfg, info = await handle_bot_membership_change(client=client, cfg=watch_cfg, event=membership)
            meta[GROUP_WATCH_META_KEY] = watch_cfg
            meta = _record_chat_membership(meta, membership)
            account.meta_data = meta
            flag_modified(account, "meta_data")
            new_status = membership.get("new_status") or ""
            event = "bot_admin" if new_status == "administrator" else "bot_member" if new_status == "member" else "bot_removed"
            _record_channel_event(
                db,
                account,
                event,
                {
                    "chat_id": str(membership["chat_id"]),
                    "chat_title": membership.get("chat_title") or "",
                    "chat_type": membership.get("chat_type"),
                    "old_status": membership.get("old_status"),
                    "new_status": new_status,
                },
            )
            await db.commit()
            response["membership"] = info
            await notify_channel_event(
                event=event,
                chat_title=membership.get("chat_title") or "",
                chat_id=membership["chat_id"],
                details=[f"status: {membership.get('old_status') or '?'} → {new_status or '?'}"],
            )
            try:
                blabel = {"bot_admin": "Bot promoted to admin", "bot_member": "Bot added", "bot_removed": "Bot removed"}.get(
                    event, event.replace("_", " ").title()
                )
                await _dm_owner(
                    account,
                    chr(10).join(
                        [
                            f"*{blabel}* — {membership.get('chat_title') or membership['chat_id']}",
                            f"status: {membership.get('old_status') or '?'} → {new_status or '?'}",
                            f"chat_id `{membership['chat_id']}`",
                        ]
                    ),
                )
            except Exception as _e:
                logger.warning("owner DM bot-event failed: %s", _e)
        except Exception as exc:
            logger.warning(
                "Telegram membership handler failed account=%s: %s",
                _sanitize(str(account_id)),
                _sanitize(str(exc)),
            )
            response["membership_error"] = True
        return response

    # ── chat_member: user join/leave in an administered chat ──
    member_event = extract_chat_member_update(update)
    if member_event:
        new_status = member_event.get("new_status") or ""
        joined = new_status in {"member", "administrator"}
        event = "member_joined" if joined else "member_left"
        if joined and member_event.get("via_join_request"):
            # Bot API: via_join_request indicates the admin already approved a pending join request.
            # Pending requests are a different update type (chat_join_request), not handled here yet.
            event = "join_request_approved"
        actor = member_event.get("username") or member_event.get("first_name") or str(member_event.get("user_id") or "")
        details: list[str] = [f"status: {member_event.get('old_status') or '?'} → {new_status or '?'}"]
        if joined and member_event.get("via_join_request"):
            details.append("via join request: approved")
        if member_event.get("invite_link_name"):
            details.append(f"via invite link: {member_event['invite_link_name']}")
        response["member_event"] = event
        try:
            _record_channel_event(
                db,
                account,
                event,
                {
                    "chat_id": str(member_event["chat_id"]),
                    "chat_title": member_event.get("chat_title") or "",
                    "actor": actor,
                    "old_status": member_event.get("old_status"),
                    "new_status": new_status,
                    "invite_link_name": member_event.get("invite_link_name"),
                    "via_join_request": bool(member_event.get("via_join_request")),
                },
            )
            await db.commit()
        except Exception:  # noqa: BLE001 — persist failure must not stop notify
            logger.warning(
                "Telegram member-event persist failed account=%s",
                _sanitize(str(account_id)),
                exc_info=True,
            )
            await db.rollback()
        try:
            response["notified"] = await notify_channel_event(
                event=event,
                chat_title=member_event.get("chat_title") or "",
                chat_id=member_event["chat_id"],
                actor=f"@{actor}" if member_event.get("username") else actor,
                details=details,
            )
            try:
                label = {
                    "member_joined": "Member joined",
                    "member_left": "Member left",
                    "bot_admin": "Bot promoted",
                    "bot_member": "Bot added",
                    "bot_removed": "Bot removed",
                }.get(event, event.replace("_", " ").title())
                actor_txt = ("@" + member_event["username"]) if member_event.get("username") else actor
                await _dm_owner(
                    account,
                    chr(10).join(
                        [f"*{label}* — {member_event.get('chat_title') or member_event['chat_id']}", f"by {actor_txt}", f"chat_id `{member_event['chat_id']}`"]
                    ),
                )
            except Exception as _e:
                logger.warning("owner DM member-event failed: %s", _e)
        except Exception as exc:
            logger.warning(
                "Telegram member-event notify failed account=%s: %s",
                _sanitize(str(account_id)),
                _sanitize(str(exc)),
            )
            response["notify_error"] = True
        # Channel agent: throttled welcome post for the new member (no-op
        # when the agent/welcomes are disabled).
        if joined:
            try:
                response["welcomed"] = await maybe_welcome_member(_client_for(account), account, member_event, db)
            except Exception:  # noqa: BLE001
                response["welcomed"] = False
        return response

    # ── chat_join_request: pending join via creates_join_request link ──
    join_req = extract_chat_join_request(update)
    if join_req:
        try:
            if agent_enabled(account) and _agent_cfg(account).get("auto_approve", True):
                client = _client_for(account)
                ok = await client.approve_chat_join_request(join_req["chat_id"], int(join_req["user_id"]))
                response["join_request"] = "approved" if ok else "approve_failed"
                _record_channel_event(
                    db,
                    account,
                    "join_request_approved" if ok else "join_request_auto_approve_failed",
                    {
                        "chat_id": str(join_req["chat_id"]),
                        "chat_title": join_req.get("chat_title") or "",
                        "actor": join_req.get("username") or join_req.get("first_name"),
                        "invite_link_name": join_req.get("invite_link_name"),
                    },
                )
                await db.commit()
                try:
                    who = join_req.get("username") or join_req.get("first_name") or join_req.get("user_id")
                    await _dm_owner(
                        account,
                        chr(10).join(
                            [
                                f"*Join request approved* — {join_req.get('chat_title') or join_req['chat_id']}",
                                f"user: {who}",
                                f"chat_id `{join_req['chat_id']}`",
                            ]
                        ),
                    )
                except Exception as _e:
                    logger.warning("owner DM join-request failed: %s", _e)
            else:
                response["join_request"] = "pending_manual"
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Telegram join-request handler failed account=%s: %s",
                _sanitize(str(account_id)),
                _sanitize(str(exc)),
            )
            response["join_request"] = "error"
        return response

    # ── channel_post: a post in a channel the bot administers ──
    # Forward-read lane: archived into telegram_channel_messages (the same
    # table the Telethon archiver dual-writes), so channel history from now
    # on is queryable without a user session.
    channel_post = extract_channel_post_update(update)
    if channel_post:
        try:
            chat_id = str(channel_post["chat_id"])
            channel = _channel_name_for(chat_id, channel_post.get("chat_title") or "")
            msg = TelegramChannelMessage(
                team_id=account.team_id,
                channel=channel,
                msg_id=int(channel_post["message_id"]),
                date=datetime.fromtimestamp(int(channel_post["date"] or 0), UTC),
                sender=str(channel_post.get("sender") or ""),
                text=str(channel_post.get("text") or ""),
                media=str(channel_post.get("media") or ""),
            )
            db.add(msg)
            try:
                await db.commit()
                response["channel_post"] = "archived"
            except IntegrityError:
                await db.rollback()
                response["channel_post"] = "duplicate"
        except Exception as exc:  # noqa: BLE001
            logger.warning("channel_post archive failed account=%s: %s", _sanitize(str(account_id)), _sanitize(str(exc)))
            response["channel_post"] = "error"
        return response

    # ── callback_query: inline-keyboard button press ──
    callback = extract_callback_query(update)
    if callback:
        client = _client_for(account)
        data = str(callback.get("data") or "")
        # Funnel decision buttons carry their own owner-gated ack path.
        if data.startswith("fd:"):
            try:
                await _handle_funnel_decision_callback(db, account, client, callback, data, response)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Telegram funnel callback failed account=%s: %s",
                    _sanitize(str(account_id)),
                    _sanitize(str(exc)),
                )
                response["callback_error"] = True
            return response
        try:
            await client.answer_callback_query(str(callback["callback_id"]))
            meta = dict(account.meta_data or {})
            meta["last_callback"] = {
                "data": callback.get("data"),
                "from_user_id": callback.get("from_user_id"),
                "chat_id": callback.get("chat_id"),
            }
            account.meta_data = meta
            flag_modified(account, "meta_data")
            await db.commit()
            response["callback_answered"] = True

            # LEAD_* button taps advance the lead-capture FSM for that DM.
            if data.startswith("LEAD_") and callback.get("chat_id") and await _lead_enabled_and_active(account, callback["chat_id"], meta):
                from app.models.lead import LeadSource
                from app.services.lead_capture import snapshot_lead_session

                snapshot = await snapshot_lead_session(LeadSource.telegram_dm, account.team_id, str(callback["chat_id"]))
                lead_reply = await _run_lead_capture(
                    db,
                    account,
                    {
                        "chat_id": callback["chat_id"],
                        "chat_type": "private",
                        "text": "",
                    },
                    payload=data,
                )
                if lead_reply:
                    await _deliver_lead_reply(client, account, callback["chat_id"], lead_reply, snapshot)
                    response["lead_capture"] = True
                    if lead_reply.completed_lead_id:
                        response["lead_id"] = str(lead_reply.completed_lead_id)
        except Exception as exc:
            logger.warning(
                "Telegram callback ack failed account=%s: %s",
                _sanitize(str(account_id)),
                _sanitize(str(exc)),
            )
            response["callback_error"] = True
        return response

    inbound = extract_inbound_text_update(update)
    if not inbound:
        return {"status": "ok", "ignored": True}

    if inbound.get("is_bot"):
        return {"status": "ok", "ignored": True, "reason": "bot_sender"}

    # ── Credential drops for the human-gate provisioner ──
    try:
        drop = _GATE_DROP_RE.search(inbound.get("text") or "")
        if drop:
            plat, secret = drop.group(1).lower(), drop.group(2)
            await _enqueue_gate_drop(account, plat, secret, inbound)
            response["gate_drop"] = plat
            try:
                await _client_for(account).send_message(
                    inbound["chat_id"],
                    f"Credential drop received ({plat}) — provisioning queued.",
                    reply_to_message_id=inbound.get("message_id"),
                )
            except Exception as _e:  # noqa: BLE001 — ack is best-effort
                logger.warning("gate-drop ack failed: %s", _sanitize(str(_e)))
            return response
    except Exception as exc:  # noqa: BLE001 — never block the webhook on this
        logger.warning(
            "Telegram gate-drop enqueue failed account=%s: %s",
            _sanitize(str(account_id)),
            _sanitize(str(exc)),
        )

    # ── BotFather cmds typed here by mistake (/mybots etc.) ──
    try:
        client = _client_for(account)
        if await handle_mistaken_botfather_command(client=client, inbound=inbound):
            return {"status": "ok", "redirected_botfather": True}
    except Exception as exc:
        logger.warning(
            "Telegram botfather redirect failed account=%s: %s",
            _sanitize(str(account_id)),
            _sanitize(str(exc)),
        )

    # ── Owner link (/start /linkowner) in private chat ──
    try:
        client = _client_for(account)
        watch_cfg, linked = await handle_owner_link_command(
            client=client,
            inbound=inbound,
            cfg=watch_cfg,
            bot_username=bot_username,
        )
        if linked:
            meta[GROUP_WATCH_META_KEY] = watch_cfg
            account.meta_data = meta
            flag_modified(account, "meta_data")
            await db.commit()
            return {"status": "ok", "owner_linked": True, "owner_chat_id": watch_cfg.get("owner_chat_id")}
    except Exception as exc:
        logger.warning(
            "Telegram owner link failed account=%s: %s",
            _sanitize(str(account_id)),
            _sanitize(str(exc)),
        )

    # ── Group watch: buffer + keyword/mention alerts ──
    chat_type = inbound.get("chat_type")
    if chat_type in {"group", "supergroup"}:
        try:
            client = _client_for(account)
            # Auto-register chat title when watching all groups
            if watch_cfg.get("enabled") and watch_cfg.get("watch_all_groups", True):
                watch_cfg = upsert_watched_chat(
                    watch_cfg,
                    chat_id=inbound["chat_id"],
                    title=inbound.get("chat_title") or "",
                    chat_type=chat_type,
                )
                meta[GROUP_WATCH_META_KEY] = watch_cfg
                account.meta_data = meta
                flag_modified(account, "meta_data")
                await db.commit()
            watch_result = await process_group_message_watch(
                client=client,
                account_id=str(account.id),
                cfg=watch_cfg,
                inbound=inbound,
                bot_username=bot_username,
            )
            response["group_watch"] = watch_result
        except Exception as exc:
            logger.warning(
                "Telegram group watch failed account=%s: %s",
                _sanitize(str(account_id)),
                _sanitize(str(exc)),
            )
            response["group_watch_error"] = True

        if not should_auto_reply_in_group(watch_cfg, inbound, bot_username):
            response["auto_reply"] = False
            response["reason"] = "group_requires_mention"
            return response

    # ── Lead capture FSM: qualify private DMs before the AI bot replies ──
    # Channel-post CTA buttons deep-link t.me/<bot>?start=audit → "/start
    # audit" hits is_lead_capture_trigger via the "audit" keyword. Reuses the
    # Messenger/Instagram state machine; LEAD_* button taps come back through
    # the callback_query branch below.
    if inbound.get("chat_type") == "private" and inbound.get("chat_id") and await _lead_enabled_and_active(account, inbound["chat_id"], meta):
        try:
            from app.models.lead import LeadSource
            from app.services.lead_capture import snapshot_lead_session

            snapshot = await snapshot_lead_session(LeadSource.telegram_dm, account.team_id, str(inbound["chat_id"]))
            lead_reply = await _run_lead_capture(db, account, inbound, payload="")
            if lead_reply:
                client = _client_for(account)
                await _deliver_lead_reply(client, account, inbound["chat_id"], lead_reply, snapshot)
                response["lead_capture"] = True
                if lead_reply.completed_lead_id:
                    response["lead_id"] = str(lead_reply.completed_lead_id)
                return response
        except TelegramAPIError:
            # Session rolled back by _deliver_lead_reply — the user's next
            # message re-asks the step they never saw. Don't hand the same
            # update to the chatbot (its send would likely fail too).
            response["lead_send_failed"] = True
            return response
        except Exception as exc:  # noqa: BLE001 — lead flow never blocks the bot
            logger.debug(
                "Telegram lead capture failed account=%s: %s",
                _sanitize(str(account_id)),
                _sanitize(str(exc)),
            )

    auto_reply = meta.get("telegram_auto_reply", {})
    if not auto_reply.get("enabled", False):
        response["auto_reply"] = False
        return response

    try:
        from app.services.telegram_chatbot import process_inbound_message

        bot_result = await process_inbound_message(
            account_id=str(account.id),
            team_id=str(account.team_id) if account.team_id else "",
            chat_id=str(inbound["chat_id"]),
            sender_name=inbound.get("sender_name") or "",
            message_text=inbound["text"],
            message_id=inbound.get("message_id"),
            config=auto_reply,
            account_name=account.display_name or account.username or "Cloudless",
        )
        if bot_result.get("skipped") or not bot_result.get("reply"):
            response.update(
                {
                    "auto_reply": True,
                    "skipped": bot_result.get("skipped", False),
                    "reason": bot_result.get("reason", ""),
                }
            )
            return response

        client = _client_for(account)
        await client.send_message(
            inbound["chat_id"],
            bot_result["reply"],
            reply_to_message_id=inbound.get("message_id"),
        )
        response.update({"auto_reply": True, "replied": True})
        return response
    except Exception as exc:
        logger.error(
            "Telegram webhook auto-reply failed account=%s: %s",
            _sanitize(str(account_id)),
            _sanitize(str(exc)),
        )
        response.update({"auto_reply": True, "error": True})
        return response
