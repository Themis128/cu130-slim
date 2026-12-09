"""Nextcloud Talk transport + webhook bot tests.

HTTP boundary (httpx.AsyncClient) and settings are faked; everything else
runs the real code path.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.api.talk_bot as BOT
import app.services.nextcloud_talk as TALK
import app.services.slack_notifications as SN


def _settings(**over) -> SimpleNamespace:
    base = dict(
        NEXTCLOUD_TALK_NOTIFY=True,
        NEXTCLOUD_USERNAME="u@cloudless.gr",
        NEXTCLOUD_APP_PASSWORD="app-pw",
        NEXTCLOUD_DAV_URL="https://cloud.cloudless.gr/remote.php/dav/files/u@cloudless.gr",
        NEXTCLOUD_BASE_URL="",
        NEXTCLOUD_TALK_ROOM="room-ops",
        NEXTCLOUD_TALK_ROOM_ALERTS="room-approvals",
        NEXTCLOUD_TALK_BOT_SECRET="bot-secret",
    )
    base.update(over)
    return SimpleNamespace(**base)


class _Resp:
    def __init__(self, status=201, text_="ok"):
        self.status_code = status
        self.text = text_

    def json(self):
        return {}


class _Client:
    """httpx.AsyncClient fake — accepts auth/headers/json kwargs."""

    calls: list[dict] = []

    def __init__(self, *a, resp=None, **kw):
        self._resp = resp or _Resp()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kw):
        type(self).calls.append({"url": url, **kw})
        return self._resp


@pytest.fixture(autouse=True)
def _reset_calls():
    _Client.calls = []
    yield


# ── service: config + flattening ─────────────────────────────────────


def test_base_url_derived_from_dav():
    with patch.object(TALK, "get_settings", return_value=_settings()):
        assert TALK._base_url() == "https://cloud.cloudless.gr"


def test_base_url_explicit_wins():
    s = _settings(NEXTCLOUD_BASE_URL="https://nc.example.com/")
    with patch.object(TALK, "get_settings", return_value=s):
        assert TALK._base_url() == "https://nc.example.com"


def test_room_routing():
    with patch.object(TALK, "get_settings", return_value=_settings()):
        assert TALK.room_token("digest") == "room-ops"
        assert TALK.room_token("alerts") == "room-approvals"
        assert TALK.room_token("approvals") == "room-approvals"


def test_room_falls_back_to_ops():
    with patch.object(TALK, "get_settings", return_value=_settings(NEXTCLOUD_TALK_ROOM_ALERTS="")):
        assert TALK.room_token("approvals") == "room-ops"


def test_blocks_to_text():
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Headline*"}},
        {"type": "divider"},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open"},
                    "url": "https://x",
                    "action_id": "a1",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Heal"},
                    "action_id": "socialauto_session_heal",
                },
            ],
        },
        {"type": "context", "elements": [{"type": "mrkdwn", "text": "foot"}]},
    ]
    out = TALK.blocks_to_text(blocks)
    assert "*Headline*" in out
    assert "• Open → https://x" in out
    assert "socialauto_session_heal" in out
    assert "foot" in out


def test_blocks_to_text_empty():
    assert TALK.blocks_to_text(None) == ""
    assert TALK.blocks_to_text([]) == ""


# ── service: posting ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_post_to_talk_hits_chat_endpoint():
    with patch.object(TALK, "get_settings", return_value=_settings()), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.post_to_talk("hello", purpose="digest") is True
    call = _Client.calls[0]
    assert call["url"].endswith("/ocs/v2.php/apps/spreed/api/v1/chat/room-ops")
    assert call["json"]["message"] == "hello"
    assert call["auth"] == ("u@cloudless.gr", "app-pw")


@pytest.mark.asyncio
async def test_post_to_talk_disabled_noop():
    with patch.object(TALK, "get_settings", return_value=_settings(NEXTCLOUD_TALK_NOTIFY=False)):
        assert await TALK.post_to_talk("hi") is False
    assert _Client.calls == []


@pytest.mark.asyncio
async def test_post_to_talk_http_error_nonfatal():
    with (
        patch.object(TALK, "get_settings", return_value=_settings()),
        patch.object(TALK.httpx, "AsyncClient", lambda *a, **k: _Client(resp=_Resp(500, "boom"))),
    ):
        assert await TALK.post_to_talk("hi") is False


# ── service: bot HMAC ────────────────────────────────────────────────


def test_verify_bot_request():
    body = b'{"type":"Create"}'
    rnd = "abc123"
    sig = hmac.new(b"bot-secret", rnd.encode() + body, hashlib.sha256).hexdigest()
    with patch.object(TALK, "get_settings", return_value=_settings()):
        assert TALK.verify_bot_request(rnd, body, sig) is True
        assert TALK.verify_bot_request(rnd, body, "deadbeef") is False
        assert TALK.verify_bot_request("", body, sig) is False


def test_verify_bot_request_no_secret():
    with patch.object(TALK, "get_settings", return_value=_settings(NEXTCLOUD_TALK_BOT_SECRET="")):
        assert TALK.verify_bot_request("r", b"body", "s") is False


@pytest.mark.asyncio
async def test_bot_reply_signed():
    with patch.object(TALK, "get_settings", return_value=_settings()), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.bot_reply("room-ops", "done", reply_to=7) is True
    call = _Client.calls[0]
    assert "/bot/room-ops/message" in call["url"]
    hdrs = call["headers"]
    rnd, sig = (
        hdrs["X-Nextcloud-Talk-Bot-Random"],
        hdrs["X-Nextcloud-Talk-Bot-Signature"],
    )
    expect = hmac.new(b"bot-secret", rnd.encode() + call["json"]["message"].encode(), hashlib.sha256).hexdigest()
    assert sig == expect
    assert call["json"]["replyTo"] == 7


@pytest.mark.asyncio
async def test_bot_reply_silent_flag():
    with patch.object(TALK, "get_settings", return_value=_settings()), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.bot_reply("room-ops", "mirror", silent=True) is True
    assert _Client.calls[0]["json"]["silent"] is True


@pytest.mark.asyncio
async def test_post_to_room_silent_flag():
    with patch.object(TALK, "get_settings", return_value=_settings()), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.post_to_room("abc12345", "mirror", silent=True) is True
        assert await TALK.post_to_room("abc12345", "normal") is True
    assert _Client.calls[0]["json"]["silent"] is True
    assert "silent" not in _Client.calls[1]["json"]


# ── slack dual-post fanout ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_digest_dual_posts_to_talk():
    settings = _settings(
        SLACK_WEBHOOK_URL="https://hooks.slack.test/abc",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="C123",
    )
    with (
        patch.object(SN, "get_settings", return_value=settings),
        patch.object(SN.httpx, "AsyncClient", _Client),
        patch.object(TALK, "get_settings", return_value=settings),
        patch.object(TALK.httpx, "AsyncClient", _Client),
    ):
        ok, err, ts = await SN.post_digest_text_to_slack("daily digest")
    assert ok is True
    urls = [c["url"] for c in _Client.calls]
    assert "https://hooks.slack.test/abc" in urls
    assert any("/chat/room-ops" in u for u in urls)


@pytest.mark.asyncio
async def test_digest_skips_talk_when_disabled():
    settings = _settings(
        NEXTCLOUD_TALK_NOTIFY=False,
        SLACK_WEBHOOK_URL="https://hooks.slack.test/abc",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="",
    )
    with (
        patch.object(SN, "get_settings", return_value=settings),
        patch.object(SN.httpx, "AsyncClient", _Client),
        patch.object(TALK, "get_settings", return_value=settings),
    ):
        ok, _, _ = await SN.post_digest_text_to_slack("hi")
    assert ok is True
    assert len(_Client.calls) == 1


# ── talk_bot endpoint ────────────────────────────────────────────────


class _Req:
    def __init__(self, body: bytes, headers: dict):
        self._body = body
        self.headers = headers

    async def body(self):
        return self._body


def _signed_request(text: str, room: str = "room-ops"):
    payload = {
        "type": "Create",
        "actor": {"id": "operator@cloudless.gr", "type": "users"},
        "object": {"content": json.dumps({"message": text}), "id": 42},
        "target": {"id": room},
    }
    body = json.dumps(payload).encode()
    rnd = "rnd123"
    sig = hmac.new(b"bot-secret", rnd.encode() + body, hashlib.sha256).hexdigest()
    return _Req(
        body,
        {
            "x-nextcloud-talk-random": rnd,
            "x-nextcloud-talk-signature": sig,
            "x-nextcloud-talk-backend": "https://cloud.cloudless.gr",
        },
    )


@pytest.mark.asyncio
async def test_webhook_rejects_bad_signature():
    req = _Req(b"{}", {"x-nextcloud-talk-random": "x", "x-nextcloud-talk-signature": "bad"})
    with patch.object(BOT, "verify_bot_request", return_value=False):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": False}


@pytest.mark.asyncio
async def test_webhook_help_command_replies():
    req = _signed_request("help")
    replies = []

    async def _reply(room, msg, *, reply_to=None):
        replies.append((room, msg))
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(
            BOT,
            "get_settings",
            return_value=_settings(NEXTCLOUD_TALK_ROOM="room-ops", NEXTCLOUD_TALK_ROOM_ALERTS="room-approvals"),
        ),
    ):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert replies and "status" in replies[0][1]
    assert replies[0][0] == "room-ops"


@pytest.mark.asyncio
async def test_webhook_ignores_non_commands():
    req = _signed_request("just chatting")
    replies = []

    async def _reply(room, msg, **kw):
        replies.append(msg)
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(BOT, "get_settings", return_value=_settings()),
    ):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert replies == []


@pytest.mark.asyncio
async def test_webhook_ignores_foreign_room():
    """A message from a room the bot isn't configured for gets no reply."""
    req = _signed_request("help", room="some-other-room")
    replies = []

    async def _reply(room, msg, **kw):
        replies.append(msg)
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(
            BOT,
            "get_settings",
            return_value=_settings(NEXTCLOUD_TALK_ROOM="room-ops"),
        ),
    ):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert replies == []


@pytest.mark.asyncio
async def test_webhook_bridge_dm_never_dispatches_ops_command():
    """A command-like DM in a bridge-mapped room forwards to the platform
    and must NOT reach the ops-command path or post a bot reply."""
    import app.services.talk_bridge as TB
    import app.worker.celery_app as CA

    req = _signed_request("heal", room="room-bridge-1")
    sent, replies, forwarded = [], [], []

    class _Celery:
        def send_task(self, name, kwargs=None):
            sent.append(name)

    async def _reply(*a, **kw):
        replies.append(a)

    async def _mapped(room):
        return SimpleNamespace(id=1, enabled=True)

    async def _sent_ok(room, text):
        forwarded.append((room, text))
        return True, "ok"

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(TB, "room_for_token", _mapped),
        patch.object(TB, "outbound", _sent_ok),
        patch.object(CA, "celery_app", _Celery()),
    ):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert forwarded == [("room-bridge-1", "heal")]
    assert sent == []
    assert replies == []


@pytest.mark.asyncio
async def test_webhook_heal_dispatches_task():
    req = _signed_request("heal")
    sent = []

    class _Celery:
        def send_task(self, name, kwargs=None):
            sent.append(name)

    async def _reply(*a, **kw):
        return True

    fake_celery = _Celery()
    import app.worker.celery_app as CA

    with patch.object(BOT, "verify_bot_request", return_value=True), patch.object(BOT, "bot_reply", _reply), patch.object(CA, "celery_app", fake_celery):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert sent == ["app.worker.tasks.session_healer.heal_sessions"]


# ── talk_bot command coverage ────────────────────────────────────────


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeDB:
    """async_session stub — feeds _status() its two selects, _queue_action() its get."""

    def __init__(self, rows=None, q=None, item=None, fail=False):
        self._results = iter([_FakeResult(rows or []), _FakeResult(q or [])])
        self._item = item
        self._fail = fail
        self.committed = False

    async def execute(self, stmt):
        if self._fail:
            raise RuntimeError("db down")
        return next(self._results)

    async def get(self, model, key):
        return self._item

    async def commit(self):
        self.committed = True


class _SessionCtx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


def _session_maker(db):
    return lambda: _SessionCtx(db)


def _queue_item(status):
    return SimpleNamespace(status=status, locked_at="x", locked_by="worker-1")


@pytest.mark.asyncio
async def test_command_non_create_ignored():
    with patch.object(BOT, "get_settings", return_value=_settings()):
        assert BOT._command({"type": "Update"}) == ("", None, None, None)


@pytest.mark.asyncio
async def test_command_bad_content_and_bad_id():
    payload = {
        "type": "Create",
        "object": {"content": "not-json", "id": "abc"},
        "target": {"id": "room-ops"},
    }
    with patch.object(BOT, "get_settings", return_value=_settings()):
        assert BOT._command(payload) == ("", "room-ops", "room-ops", None)


@pytest.mark.asyncio
async def test_status_command_lists_accounts_and_queue():
    db = _FakeDB(
        rows=[("instagram", "active", 2), ("linkedin", "active", 1)],
        q=[("pending", 3), ("published", 7)],
    )
    replies = []

    async def _reply(room, msg, **kw):
        replies.append(msg)
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(BOT, "get_settings", return_value=_settings()),
        patch.object(BOT, "async_session_maker", _session_maker(db)),
    ):
        out = await BOT.talk_bot_webhook(_signed_request("status"))
    assert out == {"ok": True}
    assert "instagram: 2 (active)" in replies[0]
    assert "linkedin: 1 (active)" in replies[0]
    assert "pending: 3" in replies[0]
    assert "published: 7" in replies[0]


@pytest.mark.asyncio
async def test_status_command_empty_db():
    with patch.object(BOT, "async_session_maker", _session_maker(_FakeDB())):
        assert await BOT._status() == "No accounts yet."


@pytest.mark.asyncio
async def test_run_command_empty_and_unknown():
    assert await BOT._run_command("") == ""
    assert await BOT._run_command("nonexistent") == ""
    assert await BOT._run_command("retry") == ""  # no args → silent


@pytest.mark.asyncio
async def test_retry_rejects_bad_uuid():
    assert await BOT._queue_action("not-a-uuid", "retry") == "`not-a-uuid` is not a queue id"


@pytest.mark.asyncio
async def test_retry_item_not_found():
    qid = str(uuid.uuid4())
    with patch.object(BOT, "async_session_maker", _session_maker(_FakeDB(item=None))):
        assert await BOT._queue_action(qid, "retry") == f"Queue item `{qid}` not found"


@pytest.mark.asyncio
async def test_retry_requires_failed_status():
    from app.models.queue import QueueStatus

    qid = str(uuid.uuid4())
    db = _FakeDB(item=_queue_item(QueueStatus.PENDING))
    with patch.object(BOT, "async_session_maker", _session_maker(db)):
        out = await BOT._queue_action(qid, "retry")
    assert "only failed items retry" in out


@pytest.mark.asyncio
async def test_retry_failed_item_requeues():
    from app.models.queue import QueueStatus

    qid = str(uuid.uuid4())
    item = _queue_item(QueueStatus.FAILED)
    db = _FakeDB(item=item)
    with patch.object(BOT, "async_session_maker", _session_maker(db)):
        out = await BOT._queue_action(qid, "retry")
    assert item.status == QueueStatus.PENDING
    assert item.locked_at is None and item.locked_by is None
    assert db.committed is True
    assert out == f"Queue item `{qid}` re-queued."


@pytest.mark.asyncio
async def test_skip_refuses_processing_and_completed():
    from app.models.queue import QueueStatus

    qid = str(uuid.uuid4())
    for status in (QueueStatus.PROCESSING, QueueStatus.COMPLETED):
        db = _FakeDB(item=_queue_item(status))
        with patch.object(BOT, "async_session_maker", _session_maker(db)):
            out = await BOT._queue_action(qid, "skip")
        assert "can't skip that" in out


@pytest.mark.asyncio
async def test_skip_cancels_pending_item():
    from app.models.queue import QueueStatus

    qid = str(uuid.uuid4())
    item = _queue_item(QueueStatus.PENDING)
    db = _FakeDB(item=item)
    with patch.object(BOT, "async_session_maker", _session_maker(db)):
        out = await BOT._queue_action(qid, "skip")
    assert item.status == QueueStatus.CANCELLED
    assert db.committed is True
    assert out == f"Queue item `{qid}` cancelled."


@pytest.mark.asyncio
async def test_retry_command_via_webhook():
    from app.models.queue import QueueStatus

    qid = str(uuid.uuid4())
    item = _queue_item(QueueStatus.FAILED)
    db = _FakeDB(item=item)
    replies = []

    async def _reply(room, msg, **kw):
        replies.append(msg)
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(BOT, "get_settings", return_value=_settings()),
        patch.object(BOT, "async_session_maker", _session_maker(db)),
    ):
        out = await BOT.talk_bot_webhook(_signed_request(f"retry {qid}"))
    assert out == {"ok": True}
    assert replies == [f"Queue item `{qid}` re-queued."]


@pytest.mark.asyncio
async def test_digest_dispatches_task_with_days():
    req = _signed_request("digest")
    sent = []

    class _Celery:
        def send_task(self, name, kwargs=None):
            sent.append((name, kwargs))

    async def _reply(*a, **kw):
        return True

    import app.worker.celery_app as CA

    with patch.object(BOT, "verify_bot_request", return_value=True), patch.object(BOT, "bot_reply", _reply), patch.object(CA, "celery_app", _Celery()):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert sent == [("app.worker.tasks.digest.send_daily_slack_digest", {"days": 1})]


@pytest.mark.asyncio
async def test_webhook_replies_error_when_command_raises():
    db = _FakeDB(fail=True)
    replies = []

    async def _reply(room, msg, **kw):
        replies.append(msg)
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(BOT, "get_settings", return_value=_settings()),
        patch.object(BOT, "async_session_maker", _session_maker(db)),
    ):
        out = await BOT.talk_bot_webhook(_signed_request("status"))
    assert out == {"ok": True}
    assert replies == ["That command failed — check worker logs."]


@pytest.mark.asyncio
async def test_webhook_bad_json_body_returns_not_ok():
    req = _Req(b"{unclosed", {"x-nextcloud-talk-random": "x", "x-nextcloud-talk-signature": "y"})
    with patch.object(BOT, "verify_bot_request", return_value=True):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": False}


@pytest.mark.asyncio
async def test_webhook_empty_message_stays_silent():
    """A Create payload whose message extracts to '' returns ok without replying."""
    replies = []

    async def _reply(room, msg, **kw):
        replies.append(msg)
        return True

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch.object(BOT, "get_settings", return_value=_settings()),
    ):
        out = await BOT.talk_bot_webhook(_signed_request(""))
    assert out == {"ok": True}
    assert replies == []


# ── nextcloud_talk transport error paths ─────────────────────────────


@pytest.mark.asyncio
async def test_post_to_talk_no_room_configured():
    """talk_enabled() but no room/base → early False, no HTTP call."""
    _Client.calls = []
    s = _settings(NEXTCLOUD_TALK_ROOM="", NEXTCLOUD_TALK_ROOM_ALERTS="", NEXTCLOUD_BASE_URL="", NEXTCLOUD_DAV_URL="")
    with patch.object(TALK, "get_settings", return_value=s):
        assert await TALK.post_to_talk("hi") is False
    assert _Client.calls == []


@pytest.mark.asyncio
async def test_post_to_talk_http_error_returns_false():
    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", lambda **kw: _Client(resp=_Resp(500, "boom"), **kw)):
        assert await TALK.post_to_talk("hi") is False


@pytest.mark.asyncio
async def test_post_to_talk_exception_returns_false():
    class _Boom:
        async def __aenter__(self):
            raise RuntimeError("conn refused")

        async def __aexit__(self, *a):
            return False

    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", lambda **kw: _Boom()):
        assert await TALK.post_to_talk("hi") is False


def test_verify_bot_request_rejects_missing_parts():
    s = _settings(NEXTCLOUD_TALK_BOT_SECRET="")
    with patch.object(TALK, "get_settings", return_value=s):
        assert TALK.verify_bot_request("r", b"body", "sig") is False
    with patch.object(TALK, "get_settings", return_value=_settings()):
        assert TALK.verify_bot_request("", b"body", "sig") is False
        assert TALK.verify_bot_request("r", b"body", "") is False


@pytest.mark.asyncio
async def test_bot_reply_rejects_unconfigured_room():
    """A room that isn't one of the two configured tokens fails closed."""
    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s):
        assert await TALK.bot_reply("attacker-room", "hi") is False
    s2 = _settings(NEXTCLOUD_TALK_BOT_SECRET="", NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s2):
        assert await TALK.bot_reply("room-ops", "hi") is False


@pytest.mark.asyncio
async def test_bot_reply_retries_without_reply_to_on_400():
    """replyTo rejected (400) → resend without it, then succeed."""
    calls = []

    class _SeqClient:
        def __init__(self, *a, **kw):
            self._n = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            calls.append(dict(kw.get("json")))
            self._n += 1
            return _Resp(400, "bad replyTo") if self._n == 1 else _Resp(201)

    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", lambda **kw: _SeqClient(**kw)):
        assert await TALK.bot_reply("room-ops", "hi", reply_to=42) is True
    assert calls[0].get("replyTo") == 42
    assert "replyTo" not in calls[1]


@pytest.mark.asyncio
async def test_bot_reply_http_error_and_exception_return_false():
    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", lambda **kw: _Client(resp=_Resp(500, "boom"), **kw)):
        assert await TALK.bot_reply("room-ops", "hi") is False

    class _Boom:
        async def __aenter__(self):
            raise RuntimeError("conn refused")

        async def __aexit__(self, *a):
            return False

    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", lambda **kw: _Boom()):
        assert await TALK.bot_reply("room-ops", "hi") is False


# ── coverage batch: echo guard + bridge reply commands ──────────────


def test_command_drops_bot_and_self_actors():
    base_obj = {"object": {"content": json.dumps({"message": "hi"}), "id": 1}, "target": {"id": "room-ops"}, "type": "Create"}
    with patch.object(BOT, "get_settings", return_value=_settings()):
        p = dict(base_obj, actor={"id": "bot-1", "type": "bots"})
        assert BOT._command(p) == ("", None, None, None)
        # Owner replies must NOT be dropped — the room owner's uid is the
        # same account the bridge mirrors through, so uid filtering would
        # swallow real replies (bare uid and ActivityPub "users/<uid>"
        # forms alike).
        for uid in ("u@cloudless.gr", "users/u@cloudless.gr"):
            p2 = dict(base_obj, actor={"id": uid, "type": "users"})
            text, room, raw, mid = BOT._command(p2)
            assert text == "hi" and raw == "room-ops"
        # Bridge-originated posts (mirrored inbound + room headers) carry
        # the zero-width sentinel — dropped regardless of actor.
        for uid in ("u@cloudless.gr", "users/u@cloudless.gr", "bot-1"):
            p2b = dict(base_obj, actor={"id": uid, "type": "users"}, object={"content": json.dumps({"message": "​**them**\ncontact\nhi there"}), "id": 2})
            assert BOT._command(p2b) == ("", None, None, None)
        # non-dict actor is skipped, not a drop
        p3 = dict(base_obj, actor="weird")
        text, room, raw, mid = BOT._command(p3)
        assert text == "hi" and raw == "room-ops"


class _FakeDB2:
    def __init__(self, room):
        self._room = room
        self.commits = 0

    async def get(self, model, pk):
        return self._room

    async def commit(self):
        self.commits += 1


def _sf2(db):
    class _SF:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    return _SF()


@pytest.mark.asyncio
async def test_bridge_reply_mute_unmute_help_and_error():
    room_obj = SimpleNamespace(id=1, enabled=True)
    mapped = SimpleNamespace(id=1, enabled=True)
    db = _FakeDB2(room_obj)

    async def _mapped(room):
        return mapped

    with (
        patch("app.services.talk_bridge.room_for_token", _mapped),
        patch.object(BOT, "async_session_maker", _sf2(db)),
    ):
        out = await BOT._bridge_reply("mute", "room-x")
        assert "muted" in out and room_obj.enabled is False and db.commits == 1
        out = await BOT._bridge_reply("unmute", "room-x")
        assert "unmuted" in out and room_obj.enabled is True and db.commits == 2
        out = await BOT._bridge_reply("help", "room-x")
        assert "Commands" in out

    async def _boom(room):
        raise RuntimeError("db down")

    with patch("app.services.talk_bridge.room_for_token", _boom):
        assert await BOT._bridge_reply("hi", "room-x") is False

    async def _none(room):
        return None

    with patch("app.services.talk_bridge.room_for_token", _none):
        assert await BOT._bridge_reply("hi", "room-x") is False

    # outbound fails → warning string reply
    mapped2 = SimpleNamespace(id=1, enabled=True)

    async def _mapped2(room):
        return mapped2

    async def _fail(room, text):
        return False, "no recipient"

    with (
        patch("app.services.talk_bridge.room_for_token", _mapped2),
        patch("app.services.talk_bridge.outbound", _fail),
    ):
        out = await BOT._bridge_reply("hello", "room-x")
    assert out.startswith("⚠️")


@pytest.mark.asyncio
async def test_webhook_bridge_reply_string_posts_to_room():
    """A mute command in a bridged room gets its reply posted via bot_reply."""
    req = _signed_request("mute", room="room-bridge-1")
    replies = []

    async def _reply(room, msg, **kw):
        replies.append((room, msg))
        return True

    room_obj = SimpleNamespace(id=1, enabled=True)

    async def _mapped(room):
        return SimpleNamespace(id=1, enabled=True)

    with (
        patch.object(BOT, "verify_bot_request", return_value=True),
        patch.object(BOT, "bot_reply", _reply),
        patch("app.services.talk_bridge.room_for_token", _mapped),
        patch.object(BOT, "async_session_maker", _sf2(_FakeDB2(room_obj))),
    ):
        out = await BOT.talk_bot_webhook(req)
    assert out == {"ok": True}
    assert replies and replies[0][0] == "room-bridge-1" and "muted" in replies[0][1]


# ── bridge-mapped room whitelist (db lookup) ────────────────────────


class _TokenDB:
    def __init__(self, token=None, exc=None):
        self._token = token
        self._exc = exc
        self.queries = 0

    async def execute(self, *a, **kw):
        self.queries += 1
        if self._exc:
            raise self._exc
        tok = self._token

        class _R:
            def scalar_one_or_none(self):
                return tok

        return _R()


@pytest.mark.asyncio
async def test_bot_reply_allows_bridge_mapped_room_from_db():
    """A non-configured room is allowed only when the TalkRoom map has it."""
    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    db = _TokenDB(token="bridge-room")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.bot_reply("bridge-room", "hi", db=db) is True
    assert db.queries == 1
    assert _Client.calls[0]["url"] == "https://cloud.cloudless.gr/ocs/v2.php/apps/spreed/api/v1/bot/bridge-room/message"


@pytest.mark.asyncio
async def test_bot_reply_unmapped_room_and_db_error_fail_closed():
    s = _settings(NEXTCLOUD_BASE_URL="https://cloud.cloudless.gr")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.bot_reply("attacker-room", "hi", db=_TokenDB(token=None)) is False
        assert await TALK.bot_reply("bridge-room", "hi", db=_TokenDB(exc=RuntimeError("db down"))) is False
    assert _Client.calls == []

    # configured rooms short-circuit — no DB lookup
    db = _TokenDB(token="ignored")
    with patch.object(TALK, "get_settings", return_value=s), patch.object(TALK.httpx, "AsyncClient", _Client):
        assert await TALK.bot_reply("room-ops", "hi", db=db) is True
    assert db.queries == 0


def test_valid_room_token_accepts_legacy_and_numeric_newstyle():
    from app.services.nextcloud_talk import valid_room_token

    # legacy 8-char lowercase alnum
    assert valid_room_token("abc123xy")
    # newer Nextcloud 34 numeric 10-digit tokens (observed live 2026-11-25)
    assert valid_room_token("6961273562")
    # SSRF guard: hostnames, paths, empties never pass
    for bad in ("", None, "evil.com", "a/b", "../x", "Abc123xy", "x" * 17, "short"):
        assert not valid_room_token(bad or "")


@pytest.mark.asyncio
async def test_rename_room_success_failure_and_guardrails():
    class _Client:
        def __init__(self, *a, **kw):
            self._resp = getattr(_Client, "resp", None)
            self._raise = getattr(_Client, "raise_exc", False)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def put(self, url, data=None, auth=None, headers=None):
            if self._raise:
                raise RuntimeError("boom")
            return self._resp

    with patch.object(TALK, "get_settings", return_value=_settings()):
        _Client.resp, _Client.raise_exc = _Resp(200), False
        with patch.object(TALK.httpx, "AsyncClient", _Client):
            assert await TALK.rename_room("abc123xy", "new name") is True
        _Client.resp = _Resp(500)
        with patch.object(TALK.httpx, "AsyncClient", _Client):
            assert await TALK.rename_room("abc123xy", "new name") is False
        _Client.raise_exc = True
        with patch.object(TALK.httpx, "AsyncClient", _Client):
            assert await TALK.rename_room("abc123xy", "new name") is False

        # invalid tokens never reach the network — a client that witnesses
        # any construction raises, so passing means the guard fired first
        class _Witness:
            def __init__(self, *a, **kw):
                raise AssertionError("network attempted")

        with patch.object(TALK.httpx, "AsyncClient", _Witness):
            assert await TALK.rename_room("bad token!", "x") is False

    # talk disabled -> False without any network
    with patch.object(TALK, "get_settings", return_value=_settings(NEXTCLOUD_TALK_NOTIFY=False)):
        with patch.object(TALK.httpx, "AsyncClient", _Witness):
            assert await TALK.rename_room("abc123xy", "x") is False


# ── analytics / report command coverage (diff-coverage gate) ──────────


class _ScalarDB:
    """async_session stub for the /analytics command — execute().scalar() only."""

    def __init__(self, team_id):
        self._team_id = team_id

    async def execute(self, stmt):
        return SimpleNamespace(scalar=lambda: self._team_id)


@pytest.mark.asyncio
async def test_analytics_command_renders_digest():
    team_id = uuid.uuid4()
    with (
        patch.object(BOT, "async_session_maker", _session_maker(_ScalarDB(team_id))),
        patch(
            "app.services.talk_digest.collect_digest_data",
            new=AsyncMock(return_value={"k": 1}),
        ) as collect,
        patch("app.services.talk_digest.render_digest", return_value="DIGEST-BODY"),
    ):
        assert await BOT._run_command("analytics") == "DIGEST-BODY"
    collect.assert_awaited_once()


@pytest.mark.asyncio
async def test_analytics_command_no_team():
    with patch.object(BOT, "async_session_maker", _session_maker(_ScalarDB(None))):
        assert await BOT._run_command("analytics") == "No team yet."


@pytest.mark.asyncio
async def test_report_command_queues_talk_digest():
    sent = []

    class _Celery:
        def send_task(self, name, kwargs=None):
            sent.append((name, kwargs))

    with patch("app.worker.celery_app.celery_app", _Celery()):
        out = await BOT._run_command("report")
    assert out == "Datalake digest queued for this room."
    assert sent == [("app.worker.tasks.talk_digest.send_talk_datalake_digest", None)]
