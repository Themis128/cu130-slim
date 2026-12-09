"""Nextcloud Talk webhook bot — two-way SocialAuto commands from Talk.

Installed server-side via ``occ talk:bot:install``; Talk POSTs every message
in the bot's rooms here, signed with HMAC-SHA256 (X-Nextcloud-Talk-Random +
raw body, NEXTCLOUD_TALK_BOT_SECRET). Replies go back through the bot message
endpoint (nextcloud_talk.bot_reply).

Commands (message text, case-insensitive):
    help                 list commands
    status               accounts per platform + publish-queue counts
    heal                 run the session-heal sweep now
    digest               trigger the daily digest task
    retry <queue_id>     re-queue a failed publish-queue item
    skip <queue_id>      cancel a pending publish-queue item
    analytics            live funnel/engagement numbers (datalake digest inline)
    report               trigger the datalake digest task into this room

Bot install (on omv):
    docker exec -u www-data nextcloud php occ talk:bot:install \
        SocialAuto <secret> http://192.168.1.23:8083/api/v1/talk-bot 2
(feature 2 = webhook; bot must then be added to the room:
 occ talk:bot:setup <bot_id> <room_token>)
"""

from __future__ import annotations

import json
import logging
import uuid

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.session import async_session_maker
from app.models.queue import PublishQueue, QueueStatus
from app.models.social_account import SocialAccount
from app.services.nextcloud_talk import bot_reply, verify_bot_request

logger = logging.getLogger(__name__)

router = APIRouter()

_HELP = (
    "SocialAuto commands:\n"
    "• status — accounts + publish queue state\n"
    "• heal — run the session-heal sweep\n"
    "• digest — send the daily digest now\n"
    "• retry <queue_id> — re-queue a failed publish\n"
    "• skip <queue_id> — cancel a pending publish\n"
    "• analytics — live funnel/engagement numbers now\n"
    "• report — trigger the datalake digest into this room"
)


def _command(payload: dict) -> tuple[str, str | None, str | None, int | None]:
    """Extract (text, allowed_room, raw_room, message_id) from the payload.

    allowed_room is one of the configured command rooms; raw_room is the
    requester-supplied token, checked against the bridge room map before
    use (bridge rooms are also a fixed server-side whitelist, SSRF-safe).
    """
    if payload.get("type") != "Create":
        return "", None, None, None
    obj = payload.get("object") or {}
    target = payload.get("target") or {}
    # Echo guard: never act on messages posted by the bot itself or on
    # bridge-originated posts (mirrored inbound + room headers, marked
    # with an invisible sentinel) — else a mirrored contact message
    # routes back outbound and the contact gets an echo of their own
    # text. Actor identity is deliberately NOT used for the bridge case:
    # the app-password account is also the owner's Talk account, so a
    # uid filter would swallow real owner replies.
    s = get_settings()
    for actor in (obj.get("actor"), payload.get("actor")):
        if not isinstance(actor, dict):
            continue
        actor_type = str(actor.get("type") or actor.get("actorType") or "")
        if actor_type in ("bots", "bridged"):
            return "", None, None, None
    try:
        content = json.loads(obj.get("content") or "{}")
        text = str(content.get("message") or "").strip()
    except (TypeError, ValueError):
        text = ""
    # Bridge-originated posts (mirrored inbound + room headers) carry an
    # invisible sentinel — without this they would route back outbound and
    # echo each contact's own text to them. Actor identity can't do this
    # job: the app-password account is also the owner's Talk account.
    if text.startswith("​"):
        return "", None, None, None
    try:
        msg_id = int(obj.get("id"))
    except (TypeError, ValueError):
        msg_id = None
    # Room token is requester-supplied and lands in the reply URL — only
    # reply into the two configured rooms (whitelist = SSRF-safe constant).
    allowed = {
        (getattr(s, "NEXTCLOUD_TALK_ROOM", "") or "").strip(),
        (getattr(s, "NEXTCLOUD_TALK_ROOM_ALERTS", "") or "").strip(),
    }
    allowed.discard("")
    room = str(target.get("id") or "").strip()
    return text, (room if room in allowed else None), room, msg_id


async def _bridge_reply(text: str, room: str) -> str | bool:
    """Handle a message posted in a bridge-mapped room.

    Returns: False when room is not bridged (caller falls through to the
    command path); True when the message was forwarded to the platform
    (silent — the room reads like a normal chat); a string reply for
    errors and mute/unmute/help handling.
    """
    from app.services.talk_bridge import outbound, room_for_token

    try:
        mapped = await room_for_token(room)
    except Exception:  # noqa: BLE001 — unmapped/DB-down rooms stay silent
        logger.exception("Talk bridge room lookup failed")
        return False
    if mapped is None:
        return False
    cmd = text.lower().strip()
    if cmd in ("mute", "/mute", "stop"):
        async with async_session_maker() as db:
            db_room = await db.get(type(mapped), mapped.id)
            if db_room:
                db_room.enabled = False
                await db.commit()
        return "Bridge muted — messages in this room stay in Talk."
    if cmd in ("unmute", "/unmute", "start"):
        async with async_session_maker() as db:
            db_room = await db.get(type(mapped), mapped.id)
            if db_room:
                db_room.enabled = True
                await db.commit()
        return "Bridge unmuted — replies here go to the contact again."
    if cmd in ("help", "/help"):
        return "Bridge room: what you write is sent to the contact. Commands: mute · unmute"
    ok, detail = await outbound(room, text)
    return True if ok else f"⚠️ Send failed: {detail}"


async def _status() -> str:
    async with async_session_maker() as db:
        rows = (
            await db.execute(select(SocialAccount.platform, SocialAccount.status, func.count()).group_by(SocialAccount.platform, SocialAccount.status))
        ).all()
        q = (await db.execute(select(PublishQueue.status, func.count()).group_by(PublishQueue.status))).all()
    lines = ["*Accounts:*"]
    for platform, status, n in sorted(rows):
        lines.append(f"  {platform}: {n} ({status})")
    lines.append("*Publish queue:*")
    for status, n in sorted(q, key=lambda r: str(r[0])):
        lines.append(f"  {status}: {n}")
    return "\n".join(lines) if rows or q else "No accounts yet."


async def _queue_action(queue_id: str, action: str) -> str:
    try:
        qid = uuid.UUID(queue_id)
    except ValueError:
        return f"`{queue_id}` is not a queue id"
    async with async_session_maker() as db:
        item = await db.get(PublishQueue, qid)
        if item is None:
            return f"Queue item `{queue_id}` not found"
        if action == "retry":
            if item.status != QueueStatus.FAILED:
                return f"Queue item is `{item.status}` — only failed items retry"
            item.status = QueueStatus.PENDING
            item.locked_at = None
            item.locked_by = None
            verb = "re-queued"
        else:
            if item.status in (QueueStatus.PROCESSING, QueueStatus.COMPLETED):
                return f"Queue item is `{item.status}` — can't skip that"
            item.status = QueueStatus.CANCELLED
            verb = "cancelled"
        await db.commit()
    return f"Queue item `{queue_id}` {verb}."


async def _run_command(text: str) -> str:
    parts = text.split()
    if not parts:
        return ""
    cmd = parts[0].lower().lstrip("/!")
    args = parts[1:]
    if cmd in ("help", "commands"):
        return _HELP
    if cmd == "status":
        return await _status()
    if cmd == "heal":
        from app.worker.celery_app import celery_app

        celery_app.send_task("app.worker.tasks.session_healer.heal_sessions")
        return "Session-heal sweep queued."
    if cmd == "digest":
        from app.worker.celery_app import celery_app

        celery_app.send_task(
            "app.worker.tasks.digest.send_daily_slack_digest",
            kwargs={"days": 1},
        )
        return "Daily digest queued."
    if cmd == "analytics":
        from sqlalchemy import select as _sel

        from app.models.user import Team
        from app.services.talk_digest import collect_digest_data, render_digest

        async with async_session_maker() as db:
            team_id = (await db.execute(_sel(Team.id).limit(1))).scalar()
            if team_id is None:
                return "No team yet."
            data = await collect_digest_data(db, team_id)
        return render_digest(data)
    if cmd == "report":
        from app.worker.celery_app import celery_app

        celery_app.send_task("app.worker.tasks.talk_digest.send_talk_datalake_digest")
        return "Datalake digest queued for this room."
    if cmd in ("retry", "skip") and args:
        return await _queue_action(args[0], cmd)
    return ""  # not a command — stay silent


@router.post("/talk-bot")
async def talk_bot_webhook(request: Request) -> dict:
    body = await request.body()
    random = request.headers.get("x-nextcloud-talk-random", "")
    signature = request.headers.get("x-nextcloud-talk-signature", "")
    if not verify_bot_request(random, body, signature):
        return {"ok": False}
    try:
        payload = json.loads(body)
    except ValueError:
        return {"ok": False}
    text, room, raw_room, msg_id = _command(payload)
    if not text:
        return {"ok": True}
    if room is None and raw_room:
        # Maybe a bridge-mapped room — route text to the platform thread.
        try:
            reply = await _bridge_reply(text, raw_room)
        except Exception:  # noqa: BLE001
            logger.exception("Talk bridge routing failed")
            reply = "⚠️ Send failed — bridge error."
        if reply is True:
            # Delivered to the platform contact — stay silent.
            return {"ok": True}
        if reply:
            await bot_reply(raw_room, reply, reply_to=msg_id)
            return {"ok": True}
        # Unmapped room: fall through to the command path — it stays
        # silent for non-commands and never posts into a non-whitelisted
        # room (`reply and room` below). Mapped rooms never reach this:
        # a DM starting with e.g. "heal" must not queue an ops task.
    try:
        reply = await _run_command(text)
    except Exception:  # noqa: BLE001
        logger.exception("Talk bot command failed")
        reply = "That command failed — check worker logs."
    if reply and room:
        await bot_reply(room, reply, reply_to=msg_id)
    return {"ok": True}
