from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.services.slack_notifications as sn


class _FakeResponse:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body

    @property
    def text(self) -> str:
        return str(self._body)

    def json(self):
        return self._body


class _FakeAsyncClient:
    def __init__(self, response: _FakeResponse):
        self._response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        return self._response


@pytest.mark.asyncio
async def test_post_digest_prefers_webhook_when_set():
    settings = SimpleNamespace(
        SLACK_WEBHOOK_URL="https://hooks.slack.test/abc",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="C123",
    )
    fake = _FakeAsyncClient(_FakeResponse(200, "ok"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        ok, err, ts = await sn.post_digest_text_to_slack("hello")

    assert ok is True
    assert err is None
    assert ts is None
    assert fake.calls[0]["url"] == settings.SLACK_WEBHOOK_URL
    assert fake.calls[0]["json"] == {
        "text": "hello",
        "username": "Cloudless",
        "icon_url": "https://cloudless.gr/icons/icon-192.png",
    }


@pytest.mark.asyncio
async def test_post_digest_falls_back_to_token_and_channel():
    settings = SimpleNamespace(
        SLACK_WEBHOOK_URL="",
        SLACK_BOT_TOKEN="xoxb-test",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="C999",
    )
    fake = _FakeAsyncClient(_FakeResponse(200, {"ok": True, "ts": "123.456"}))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        ok, err, ts = await sn.post_digest_text_to_slack("digest")

    assert ok is True
    assert err is None
    assert ts is not None
    assert fake.calls[0]["url"] == "https://api.slack.com/api/chat.postMessage"
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer xoxb-test"
    assert fake.calls[0]["json"]["channel"] == "C999"
    assert fake.calls[0]["json"]["text"] == "digest"


@pytest.mark.asyncio
async def test_post_alert_is_non_fatal_when_not_configured():
    settings = SimpleNamespace(
        SLACK_ALERTS_WEBHOOK_URL="",
        SLACK_ALERTS_CHANNEL_ID="",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
    )
    with patch.object(sn, "get_settings", return_value=settings):
        # Should not raise.
        await sn.post_alert_to_slack("alert text")


@pytest.mark.asyncio
async def test_post_alert_uses_alerts_webhook():
    settings = SimpleNamespace(
        SLACK_ALERTS_WEBHOOK_URL="https://hooks.slack.test/alerts",
        SLACK_ALERTS_CHANNEL_ID="",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
    )
    fake = _FakeAsyncClient(_FakeResponse(200, "ok"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn.post_alert_to_slack("boom")

    assert fake.calls[0]["url"] == settings.SLACK_ALERTS_WEBHOOK_URL
    assert fake.calls[0]["json"] == {
        "text": "boom",
        "username": "Cloudless",
        "icon_url": "https://cloudless.gr/icons/icon-192.png",
    }


# ---------- files.getUploadURLExternal flow ----------


class _UploadFakeClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, headers=None, json=None, data=None, files=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "data": data, "files": files})
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_upload_file_no_token_fails_soft():
    with patch.object(sn, "_get_slack_token", return_value=""):
        ok, fid, err = await sn.upload_file_to_slack(
            content=b"data",
            filename="a.png",
            channel_id="C1",
        )
    assert not ok and fid is None and "TOKEN" in err


@pytest.mark.asyncio
async def test_upload_file_empty_content_fails_soft():
    with patch.object(sn, "_get_slack_token", return_value="xoxb-t"):
        ok, fid, err = await sn.upload_file_to_slack(
            content=b"",
            filename="a.png",
            channel_id="C1",
        )
    assert not ok and "empty" in err


@pytest.mark.asyncio
async def test_upload_file_full_flow():
    fake = _UploadFakeClient(
        [
            _FakeResponse(200, {"ok": True, "upload_url": "https://up.example/u", "file_id": "F123"}),
            _FakeResponse(200, {}),  # raw PUT to upload_url
            _FakeResponse(200, {"ok": True}),
        ]
    )
    with (
        patch.object(sn, "_get_slack_token", return_value="xoxb-t"),
        patch("app.services.slack_notifications.httpx.AsyncClient", return_value=fake),
    ):
        ok, fid, err = await sn.upload_file_to_slack(
            content=b"png-bytes",
            filename="digest.png",
            channel_id="C1",
            title="Daily",
            initial_comment="hi",
            thread_ts="1.2",
        )

    assert ok and fid == "F123" and err is None
    urls = [c["url"] for c in fake.calls]
    assert urls[0].endswith("files.getUploadURLExternal")
    assert urls[1] == "https://up.example/u"
    assert urls[2].endswith("files.completeUploadExternal")
    assert fake.calls[0]["data"]["length"] == str(len(b"png-bytes"))
    assert fake.calls[2]["json"]["channel_id"] == "C1"
    assert fake.calls[2]["json"]["thread_ts"] == "1.2"


@pytest.mark.asyncio
async def test_upload_file_step1_error():
    fake = _UploadFakeClient([_FakeResponse(200, {"ok": False, "error": "invalid_auth"})])
    with (
        patch.object(sn, "_get_slack_token", return_value="xoxb-t"),
        patch("app.services.slack_notifications.httpx.AsyncClient", return_value=fake),
    ):
        ok, fid, err = await sn.upload_file_to_slack(
            content=b"x",
            filename="a.png",
            channel_id="C1",
        )
    assert not ok and "invalid_auth" in err


# ── _post_slack_text branches ────────────────────────────────────────


@pytest.mark.asyncio
async def test_post_slack_text_missing_config():
    ok, err, ts = await sn._post_slack_text(text="t", webhook_url="", token="", channel_id="", purpose="p")
    assert not ok and "isn’t configured" in err

    ok, err, ts = await sn._post_slack_text(text="t", webhook_url="", token="tok", channel_id="", purpose="p")
    assert not ok and "channel id" in err


@pytest.mark.asyncio
async def test_post_slack_text_webhook_ok_with_blocks_and_channel():
    fake = _FakeAsyncClient(_FakeResponse(200, "ok"))
    with patch.object(sn.httpx, "AsyncClient", return_value=fake):
        ok, err, ts = await sn._post_slack_text(
            text="t", webhook_url="https://hooks/x", token="", channel_id="#chan", purpose="p", blocks=[{"type": "section"}]
        )
    assert ok
    payload = fake.calls[0]["json"]
    assert payload["blocks"] == [{"type": "section"}]
    assert payload["channel"] == "#chan"


@pytest.mark.asyncio
async def test_post_slack_text_token_path_ok_and_api_error():
    ok_resp = _FakeAsyncClient(_FakeResponse(200, {"ok": True, "ts": "1.9"}))
    with patch.object(sn.httpx, "AsyncClient", return_value=ok_resp):
        ok, err, ts = await sn._post_slack_text(text="t", webhook_url="", token="tok", channel_id="C1", purpose="p")
    assert ok and ts == "1.9"
    assert ok_resp.calls[0]["url"].endswith("chat.postMessage")

    err_resp = _FakeAsyncClient(_FakeResponse(200, {"ok": False, "error": "missing_scope", "needed": "chat:write"}))
    with patch.object(sn.httpx, "AsyncClient", return_value=err_resp):
        ok, err, ts = await sn._post_slack_text(text="t", webhook_url="", token="tok", channel_id="C1", purpose="p")
    assert not ok and "missing_scope" in err and "chat:write" in err

    err_resp2 = _FakeAsyncClient(_FakeResponse(200, {"ok": False}))
    with patch.object(sn.httpx, "AsyncClient", return_value=err_resp2):
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="", token="tok", channel_id="C1", purpose="p")
    assert not ok and "unknown" in err


@pytest.mark.asyncio
async def test_post_slack_text_webhook_4xx_fallback_to_token():
    # webhook 404 -> falls back to bot token when configured
    class _Both(_FakeAsyncClient):
        def __init__(self):
            super().__init__(None)
            self.n = 0

        async def post(self, url, headers=None, json=None):
            self.calls.append({"url": url, "headers": headers, "json": json})
            self.n += 1
            return _FakeResponse(404, "no_service") if self.n == 1 else _FakeResponse(200, {"ok": True, "ts": "2.2"})

    fake = _Both()
    with patch.object(sn.httpx, "AsyncClient", return_value=fake):
        ok, err, ts = await sn._post_slack_text(text="t", webhook_url="https://hooks/dead", token="tok", channel_id="C1", purpose="p")
    assert ok and ts == "2.2"

    # webhook 400 with no token/channel -> returns error immediately
    fake2 = _FakeAsyncClient(_FakeResponse(400, "bad"))
    with patch.object(sn.httpx, "AsyncClient", return_value=fake2):
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="https://hooks/x", token="", channel_id="", purpose="p")
    assert not ok and "HTTP 400" in err


@pytest.mark.asyncio
async def test_post_slack_text_webhook_5xx_retries_then_fails():
    fake = _FakeAsyncClient(_FakeResponse(500, "oops"))
    with (
        patch.object(sn.httpx, "AsyncClient", return_value=fake),
        patch.object(sn.asyncio, "sleep", AsyncMock()),
    ):
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="https://hooks/x", token="", channel_id="", purpose="p")
    # 5xx does not hit the <500 fallback branch — loop just returns last_err
    assert not ok and "HTTP 500" in err


@pytest.mark.asyncio
async def test_post_slack_text_connect_errors_retry_and_fallback():
    import httpx as _hx

    class _Flaky(_FakeAsyncClient):
        def __init__(self, calls_before_ok):
            super().__init__(None)
            self.n = 0
            self._ok_after = calls_before_ok

        async def post(self, url, headers=None, json=None):
            self.calls.append({"url": url})
            self.n += 1
            if self.n <= self._ok_after:
                raise _hx.ConnectError("conn refused")
            return _FakeResponse(200, {"ok": True, "ts": "3.3"})

    # retries then gives up on attempt 4 -> falls back to token
    fake = _Flaky(99)
    with (
        patch.object(sn.httpx, "AsyncClient", return_value=fake),
        patch.object(sn.asyncio, "sleep", AsyncMock()),
    ):
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="https://hooks/x", token="tok", channel_id="C1", purpose="p")
    # after 4 webhook failures, the token attempt also fails ConnectError
    # inside _via_token which raises -> caught by outer except? No —
    # _via_token raise propagates inside the retry loop's try -> treated
    # as attempt failure... but attempts are exhausted, so falls into
    # fallback call which also raises ConnectError -> outer except.
    assert not ok

    # retry succeeds on attempt 2 via webhook path
    fake2 = _Flaky(1)
    fake2.resp = _FakeResponse(200, "ok")
    with (
        patch.object(sn.httpx, "AsyncClient", return_value=fake2),
        patch.object(sn.asyncio, "sleep", AsyncMock()),
    ):
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="https://hooks/x", token="", channel_id="", purpose="p")
    assert ok


@pytest.mark.asyncio
async def test_post_slack_text_outer_exception():
    class _Boom(_FakeAsyncClient):
        async def post(self, url, headers=None, json=None):
            raise ValueError("weird")

    with patch.object(sn.httpx, "AsyncClient", return_value=_Boom(None)):
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="https://hooks/x", token="", channel_id="", purpose="p")
    assert not ok and "weird" in err


# ── alert / digest / sender wrappers ─────────────────────────────────


@pytest.mark.asyncio
async def test_post_alert_to_slack():
    called = {}

    async def fake_post(**kw):
        called.update(kw)
        return True, None, None

    settings = SimpleNamespace(
        SLACK_ALERTS_WEBHOOK_URL="https://hooks/alerts",
        SLACK_ALERTS_CHANNEL_ID="C1",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
    )
    with (
        patch.object(sn, "get_settings", return_value=settings),
        patch.object(sn, "_post_slack_text", fake_post),
    ):
        await sn.post_alert_to_slack("alert!", blocks=[{"b": 1}])
    assert called["purpose"] == "alerts" and called["blocks"] == [{"b": 1}]

    # failure path — only logs
    async def fake_fail(**kw):
        return False, "nope", None

    with (
        patch.object(sn, "get_settings", return_value=settings),
        patch.object(sn, "_post_slack_text", fake_fail),
    ):
        await sn.post_alert_to_slack("alert!")


@pytest.mark.asyncio
async def test_post_publishing_to_slack():
    settings = SimpleNamespace(
        SLACK_PUBLISHING_WEBHOOK_URL="",
        SLACK_PUBLISHING_CHANNEL_ID="",
        SLACK_WEBHOOK_URL="",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="",
    )
    with patch.object(sn, "get_settings", return_value=settings):
        await sn.post_publishing_to_slack("t")  # nothing configured → early return

    called = {}

    async def fake_post(**kw):
        called.update(kw)
        return False, "err", None

    settings2 = SimpleNamespace(
        SLACK_PUBLISHING_WEBHOOK_URL="https://hooks/pub",
        SLACK_PUBLISHING_CHANNEL_ID="CPUB",
        SLACK_WEBHOOK_URL="",
        SLACK_BOT_TOKEN="xoxb",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="CMAIN",
    )
    with (
        patch.object(sn, "get_settings", return_value=settings2),
        patch.object(sn, "_get_slack_token", lambda: "xoxb"),
        patch.object(sn, "_post_slack_text", fake_post),
    ):
        await sn.post_publishing_to_slack("t")
    assert called["purpose"] == "publishing"
    assert called["token"] == "xoxb"
    assert called["channel_id"] == "CPUB"


@pytest.mark.asyncio
async def test_billing_and_paddle_and_support_senders():
    settings = SimpleNamespace(
        SLACK_BILLING_WEBHOOK_URL="",
        SLACK_PADDLE_WEBHOOK_URL="",
        SLACK_BILLING_CHANNEL_ID="",
        SLACK_PADDLE_CHANNEL_ID="",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
        SLACK_SUPPORT_WEBHOOK_URL="",
        SLACK_SUPPORT_CHANNEL_ID="",
    )
    with patch.object(sn, "get_settings", return_value=settings):
        ok, err = await sn.post_billing_digest_to_slack("t")
        assert not ok and "not configured" in err
        ok, err = await sn.post_support_report_to_slack("t")
        assert not ok and "not configured" in err

    settings2 = SimpleNamespace(
        SLACK_BILLING_WEBHOOK_URL="https://hooks/bill",
        SLACK_PADDLE_WEBHOOK_URL="",
        SLACK_BILLING_CHANNEL_ID="",
        SLACK_PADDLE_CHANNEL_ID="C9",
        SLACK_BOT_TOKEN="t",
        SLACK_ACCESS_TOKEN="",
        SLACK_SUPPORT_WEBHOOK_URL="https://hooks/sup",
        SLACK_SUPPORT_CHANNEL_ID="",
    )
    calls = []

    async def fake_post(**kw):
        calls.append(kw["purpose"])
        return True, None, "1.1"

    with (
        patch.object(sn, "get_settings", return_value=settings2),
        patch.object(sn, "_post_slack_text", fake_post),
    ):
        ok, err = await sn.post_billing_digest_to_slack("t")
        assert ok and err is None
        ok, err = await sn.post_paddle_digest_to_slack("t")
        assert ok
        ok, err = await sn.post_support_report_to_slack("t")
        assert ok
    assert calls == ["billing-digest", "billing-digest", "support"]


@pytest.mark.asyncio
async def test_post_thread_reply():
    # no token -> early return
    with patch.object(sn, "_get_slack_token", return_value=""):
        await sn.post_thread_reply(channel_id="C", thread_ts="1", text="t")
    # blank channel/ts -> early return
    with patch.object(sn, "_get_slack_token", return_value="tok"):
        await sn.post_thread_reply(channel_id="", thread_ts="1", text="t")

    ok_resp = _FakeAsyncClient(_FakeResponse(200, {"ok": True}))
    with (
        patch.object(sn, "_get_slack_token", return_value="tok"),
        patch.object(sn.httpx, "AsyncClient", return_value=ok_resp),
    ):
        await sn.post_thread_reply(channel_id="C", thread_ts="1.1", text="t")
    assert ok_resp.calls[0]["json"]["thread_ts"] == "1.1"

    err_resp = _FakeAsyncClient(_FakeResponse(200, {"ok": False, "error": "e"}))
    with (
        patch.object(sn, "_get_slack_token", return_value="tok"),
        patch.object(sn.httpx, "AsyncClient", return_value=err_resp),
    ):
        await sn.post_thread_reply(channel_id="C", thread_ts="1", text="t")

    class _Boom(_FakeAsyncClient):
        async def post(self, url, headers=None, json=None):
            raise RuntimeError("x")

    with (
        patch.object(sn, "_get_slack_token", return_value="tok"),
        patch.object(sn.httpx, "AsyncClient", return_value=_Boom(None)),
    ):
        await sn.post_thread_reply(channel_id="C", thread_ts="1", text="t")


# ── block-kit buttons ────────────────────────────────────────────────


def test_button_variants():
    b = sn._button("T", "act")
    assert b["action_id"] == "act" and b["value"] == "act"
    b2 = sn._button("T", "act", value="v", style="danger", confirm="sure?")
    assert b2["style"] == "danger" and b2["confirm"]["text"]["text"] == "sure?"
    b3 = sn._button("T", "act", url="https://x")
    assert b3["url"] == "https://x" and "value" not in b3


def test_session_heal_buttons():
    blocks = sn.session_heal_buttons()
    actions = blocks[0]["elements"]
    ids = [a["action_id"] for a in actions]
    assert "socialauto_session_heal" in ids and "socialauto_ops_status" in ids
    assert any(a.get("url", "").endswith("/admin") for a in actions)


def test_publish_failure_buttons():
    blocks = sn.publish_failure_buttons("q1")
    ids = [a["action_id"] for a in blocks[0]["elements"]]
    assert "socialauto_retry_queue" in ids and "socialauto_cancel_queue" in ids
    cancel = next(a for a in blocks[0]["elements"] if a["action_id"] == "socialauto_cancel_queue")
    assert cancel["style"] == "danger" and "confirm" in cancel

    blocks2 = sn.publish_failure_buttons("unknown")
    ids2 = [a["action_id"] for a in blocks2[0]["elements"]]
    assert "socialauto_retry_queue" not in ids2
    assert "open_socialauto_queue" in ids2


@pytest.mark.asyncio
async def test_upload_file_step2_and_step3_errors():
    responses = [
        _FakeResponse(200, {"ok": True, "upload_url": "https://up/u", "file_id": "F1"}),
        _FakeResponse(500, {}),  # PUT fails
    ]
    fake = _UploadFakeClient(responses)
    with (
        patch.object(sn, "_get_slack_token", return_value="t"),
        patch.object(sn.httpx, "AsyncClient", return_value=fake),
    ):
        ok, fid, err = await sn.upload_file_to_slack(content=b"x", filename="f", channel_id="C")
        assert not ok and "HTTP 500" in err

    responses2 = [
        _FakeResponse(200, {"ok": True, "upload_url": "https://up/u", "file_id": "F1"}),
        _FakeResponse(200, {}),  # PUT ok
        _FakeResponse(200, {"ok": False, "error": "bad_channel"}),
    ]
    fake2 = _UploadFakeClient(responses2)
    with (
        patch.object(sn, "_get_slack_token", return_value="t"),
        patch.object(sn.httpx, "AsyncClient", return_value=fake2),
    ):
        ok, fid, err = await sn.upload_file_to_slack(content=b"x", filename="f", channel_id="C")
        assert not ok and "bad_channel" in err


@pytest.mark.asyncio
async def test_upload_file_no_token_and_empty_content():
    with patch.object(sn, "_get_slack_token", return_value=""):
        ok, fid, err = await sn.upload_file_to_slack(content=b"x", filename="f", channel_id="C")
        assert not ok and "needs SLACK_BOT_TOKEN" in err
    with patch.object(sn, "_get_slack_token", return_value="t"):
        ok, fid, err = await sn.upload_file_to_slack(content=b"", filename="f", channel_id="C")
        assert not ok and "empty" in err


@pytest.mark.asyncio
async def test_upload_file_exception_soft():
    class _Boom:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            raise RuntimeError("net down")

    with (
        patch.object(sn, "_get_slack_token", return_value="t"),
        patch.object(sn.httpx, "AsyncClient", return_value=_Boom()),
    ):
        ok, fid, err = await sn.upload_file_to_slack(content=b"x", filename="f", channel_id="C")
        assert not ok and "net down" in err


@pytest.mark.asyncio
async def test_post_slack_text_connect_error_no_fallback():
    import httpx as _hx

    class _Down(_FakeAsyncClient):
        async def post(self, url, headers=None, json=None):
            raise _hx.ConnectError("refused")

    with (
        patch.object(sn.httpx, "AsyncClient", return_value=_Down(None)),
        patch.object(sn.asyncio, "sleep", AsyncMock()),
    ):
        # webhook unreachable, no token/channel for fallback -> last_err
        ok, err, _ = await sn._post_slack_text(text="t", webhook_url="https://hooks/x", token="", channel_id="", purpose="p")
        assert not ok and "ConnectError" in err


@pytest.mark.asyncio
async def test_billing_and_support_failure_warning_paths():
    settings = SimpleNamespace(
        SLACK_BILLING_WEBHOOK_URL="https://hooks/b",
        SLACK_PADDLE_WEBHOOK_URL="",
        SLACK_BILLING_CHANNEL_ID="",
        SLACK_PADDLE_CHANNEL_ID="",
        SLACK_BOT_TOKEN="",
        SLACK_ACCESS_TOKEN="",
        SLACK_SUPPORT_WEBHOOK_URL="https://hooks/s",
        SLACK_SUPPORT_CHANNEL_ID="",
    )

    async def fake_fail(**kw):
        return False, "delivery failed", None

    with (
        patch.object(sn, "get_settings", return_value=settings),
        patch.object(sn, "_post_slack_text", fake_fail),
    ):
        ok, err = await sn.post_billing_digest_to_slack("t")
        assert not ok and err == "delivery failed"
        ok, err = await sn.post_support_report_to_slack("t")
        assert not ok and err == "delivery failed"


# ── post_publishing_to_slack: webhook + bot-token fallback ───────────


def _pub_settings(**kw):
    base = dict(
        SLACK_PUBLISHING_WEBHOOK_URL="",
        SLACK_PUBLISHING_CHANNEL_ID="",
        SLACK_WEBHOOK_URL="",
        SLACK_BOT_TOKEN="xoxb-test",
        SLACK_ACCESS_TOKEN="",
        SLACK_CHANNEL_ID="CMAIN",
    )
    base.update(kw)
    return SimpleNamespace(**base)


class _Recording(_FakeAsyncClient):
    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        if url.startswith("https://hooks"):
            return _FakeResponse(404, "no_service")
        return _FakeResponse(200, {"ok": True, "ts": "9.9"})


@pytest.mark.asyncio
async def test_post_publishing_unconfigured_returns_without_calling():
    fake = _Recording(None)
    with patch.object(sn, "get_settings", return_value=_pub_settings(SLACK_BOT_TOKEN="")), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn.post_publishing_to_slack("published!")
    assert fake.calls == []  # no webhook, no channel → nothing attempted


@pytest.mark.asyncio
async def test_post_publishing_webhook_dead_falls_back_to_bot_token():
    fake = _Recording(None)
    with (
        patch.object(
            sn,
            "get_settings",
            return_value=_pub_settings(SLACK_PUBLISHING_WEBHOOK_URL="https://hooks/dead"),
        ),
        patch.object(sn.httpx, "AsyncClient", return_value=fake),
    ):
        await sn.post_publishing_to_slack("published!")
    urls = [c["url"] for c in fake.calls]
    assert urls[0].startswith("https://hooks")  # webhook tried first
    assert urls[1].endswith("chat.postMessage")  # then the bot token
    assert fake.calls[1]["json"]["channel"] == "CMAIN"  # falls back to SLACK_CHANNEL_ID
    assert fake.calls[1]["headers"]["Authorization"] == "Bearer xoxb-test"


@pytest.mark.asyncio
async def test_post_publishing_no_webhook_uses_token_and_dedicated_channel():
    fake = _Recording(None)
    with (
        patch.object(
            sn,
            "get_settings",
            return_value=_pub_settings(SLACK_PUBLISHING_CHANNEL_ID="CPUB"),
        ),
        patch.object(sn.httpx, "AsyncClient", return_value=fake),
    ):
        await sn.post_publishing_to_slack("published!")
    assert len(fake.calls) == 1
    assert fake.calls[0]["url"].endswith("chat.postMessage")
    assert fake.calls[0]["json"]["channel"] == "CPUB"  # dedicated channel wins


@pytest.mark.asyncio
async def test_post_telegram_to_slack_dedicated_channel_wins():
    fake = _Recording(None)
    with (
        patch.object(
            sn,
            "get_settings",
            return_value=SimpleNamespace(
                SLACK_TELEGRAM_WEBHOOK_URL="",
                SLACK_TELEGRAM_CHANNEL_ID="CTG",
                SLACK_WEBHOOK_URL="https://hooks/main",
                SLACK_CHANNEL_ID="CMAIN",
                SLACK_BOT_TOKEN="xoxb-test",
                SLACK_ACCESS_TOKEN="",
            ),
        ),
        patch.object(sn.httpx, "AsyncClient", return_value=fake),
    ):
        ok, err = await sn.post_telegram_to_slack("tg event")
    assert ok and err is None
    assert fake.calls[0]["url"].startswith("https://hooks")  # webhook tried first
    assert fake.calls[1]["url"].endswith("chat.postMessage")  # 404 → token path
    assert fake.calls[1]["json"]["channel"] == "CTG"


@pytest.mark.asyncio
async def test_post_telegram_to_slack_unconfigured_reports():
    with patch.object(
        sn,
        "get_settings",
        return_value=SimpleNamespace(
            SLACK_TELEGRAM_WEBHOOK_URL="",
            SLACK_TELEGRAM_CHANNEL_ID="",
            SLACK_WEBHOOK_URL="",
            SLACK_CHANNEL_ID="",
            SLACK_BOT_TOKEN="",
            SLACK_ACCESS_TOKEN="",
        ),
    ):
        ok, err = await sn.post_telegram_to_slack("tg event")
    assert not ok and "not configured" in err


@pytest.mark.asyncio
async def test_fanout_talk_failure_is_silent(monkeypatch):
    """nextcloud_talk.post_to_talk raising → fanout swallows it (never blocks Slack path)."""
    import sys
    from types import ModuleType

    mod = ModuleType("app.services.nextcloud_talk")

    async def _boom(*a, **k):
        raise RuntimeError("talk down")

    mod.post_to_talk = _boom
    mod.blocks_to_text = lambda blocks: ""
    monkeypatch.setitem(sys.modules, "app.services.nextcloud_talk", mod)
    await sn._fanout_talk("hello", "digest")


@pytest.mark.asyncio
async def test_fanout_talk_failure_is_swallowed(monkeypatch):
    import app.services.nextcloud_talk as nt

    async def boom(*a, **kw):
        raise RuntimeError("talk down")

    monkeypatch.setattr(nt, "post_to_talk", boom)
    import app.services.slack_notifications as SN

    await SN._fanout_talk("text", "digest")  # must not raise


# ---------- ntfy fan-out ----------


class _FakeNtfyClient:
    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, content=None, headers=None, json=None):
        self.calls.append({"url": url, "content": content, "headers": headers})
        if self._exc is not None:
            raise self._exc
        return self._response


@pytest.mark.asyncio
async def test_ntfy_alert_posts_when_configured():
    settings = SimpleNamespace(
        NTFY_ALERT_BASE_URL="https://ntfy.example.com/",
        NTFY_ALERT_TOKEN="tk-test",
        NTFY_ALERT_TOPIC="cloudless-alerts",
    )
    fake = _FakeNtfyClient(response=_FakeResponse(200, "ok"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn._post_ntfy_alert("ops", "disk full")

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["url"] == "https://ntfy.example.com/cloudless-alerts"
    assert call["content"] == b"disk full"
    assert call["headers"]["Authorization"] == "Bearer tk-test"
    # Recurrence-aware tuning (2026-11-21): first-seen ops soft-beeps at 3.
    assert call["headers"]["Priority"] == "3"
    assert call["headers"]["Tags"] == "ops"
    assert "Mozilla" in call["headers"]["User-Agent"]


@pytest.mark.asyncio
async def test_ntfy_priority_escalates_with_recurrence():
    settings = SimpleNamespace(
        NTFY_ALERT_BASE_URL="https://ntfy.example.com",
        NTFY_ALERT_TOKEN="tk-test",
    )
    fake = _FakeNtfyClient(response=_FakeResponse(200, "ok"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        for text, _expected in (
            ("first-seen without recur marker", None),
            ("[ops-agent/critical] db down\nrecur=0", None),
            ("[ops-agent/critical] db down\nrecur=2", None),
            ("[ops-agent/critical] db down\nrecur=9", None),
        ):
            await sn._post_ntfy_alert("critical", text)

    prios = [c["headers"]["Priority"] for c in fake.calls]
    assert prios == ["3", "3", "4", "5"]


@pytest.mark.asyncio
async def test_ntfy_alert_uses_default_topic_and_priority():
    settings = SimpleNamespace(
        NTFY_ALERT_BASE_URL="https://ntfy.example.com",
        NTFY_ALERT_TOKEN="tk-test",
    )
    fake = _FakeNtfyClient(response=_FakeResponse(200, "ok"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn._post_ntfy_alert("unknown-sev", "hi")

    call = fake.calls[0]
    assert call["url"] == "https://ntfy.example.com/cloudless-alerts"
    assert call["headers"]["Priority"] == "3"


@pytest.mark.asyncio
async def test_ntfy_alert_swallows_errors():
    settings = SimpleNamespace(
        NTFY_ALERT_BASE_URL="https://ntfy.example.com",
        NTFY_ALERT_TOKEN="tk-test",
    )
    fake = _FakeNtfyClient(exc=RuntimeError("ntfy down"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn._post_ntfy_alert("ops", "boom")  # must not raise


@pytest.mark.asyncio
async def test_ntfy_alert_skips_when_unconfigured():
    settings = SimpleNamespace()
    fake = _FakeNtfyClient(response=_FakeResponse(200, "ok"))

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn._post_ntfy_alert("ops", "boom")

    assert fake.calls == []


@pytest.mark.asyncio
async def test_ntfy_alert_sends_actions_header():
    settings = SimpleNamespace(
        NTFY_ALERT_BASE_URL="https://ntfy.example.com",
        NTFY_ALERT_TOKEN="tk-test",
    )
    fake = _FakeNtfyClient(response=_FakeResponse(200, "ok"))
    actions = [
        {"action": "http", "label": "Approve, now", "url": "https://x.test/a", "method": "POST", "clear": True},
        {"action": "http", "label": "Reject", "url": "https://x.test/r", "method": "POST"},
        {"action": "view", "label": "ignored", "url": "https://x.test/v"},
    ]

    with patch.object(sn, "get_settings", return_value=settings), patch.object(sn.httpx, "AsyncClient", return_value=fake):
        await sn._post_ntfy_alert("funnel", "needs call", actions)

    header = fake.calls[0]["headers"]["Actions"]
    assert header.startswith("http, Approve now, https://x.test/a, method=POST, clear=true")
    assert "; http, Reject, https://x.test/r, method=POST" in header
    assert header.count("http,") == 2  # non-http actions are dropped
    assert fake.calls[0]["url"] == "https://ntfy.example.com/cloudless-funnel"


# ---------------- telegram alert tracked / edit / delete lifecycle ----------------


class _FakeRedis:
    def __init__(self, exists=False):
        self._exists = exists
        self.closed = False

    async def exists(self, key):
        return self._exists

    async def setex(self, key, ttl, val):
        return True

    async def aclose(self):
        self.closed = True


def _tg_patch(client):
    return patch.object(sn, "_tg_client", new=AsyncMock(return_value=client))


@pytest.mark.asyncio
async def test_tracked_send_returns_receipt():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 777})
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=_FakeRedis()):
        sent, chat, mid = await sn.send_telegram_alert_tracked("ops", "hello")
    assert sent is True
    assert mid == 777
    assert chat is not None


@pytest.mark.asyncio
async def test_tracked_send_with_markup_and_actions():
    client = AsyncMock()
    client.send_message_with_markup = AsyncMock(return_value={"message_id": 778})
    ntfy = AsyncMock()
    markup = {"inline_keyboard": [[{"text": "Approve", "callback_data": "fd:1:a"}]]}
    actions = [{"action": "http", "label": "Approve", "url": "https://x.test/a", "method": "POST"}]
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=ntfy), patch("redis.asyncio.from_url", return_value=_FakeRedis()):
        sent, chat, mid = await sn.send_telegram_alert_tracked("funnel", "needs call", reply_markup=markup, ntfy_actions=actions)
    assert sent is True and mid == 778
    client.send_message_with_markup.assert_awaited_once()
    assert client.send_message_with_markup.await_args.args[2] == markup
    client.send_message.assert_not_awaited()
    ntfy.assert_awaited_once_with("funnel", "needs call", actions)


@pytest.mark.asyncio
async def test_tracked_send_critical_mirrors_to_ops():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 5})
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=_FakeRedis()):
        sent, _, _ = await sn.send_telegram_alert_tracked("critical", "boom")
    assert sent is True
    assert client.send_message.await_count == 2  # severity channel + ops mirror


@pytest.mark.asyncio
async def test_tracked_send_deduped_returns_no_refs():
    client = AsyncMock()
    redis_patch = patch("redis.asyncio.from_url", return_value=_FakeRedis(exists=True))
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), redis_patch:
        sent, chat, mid = await sn.send_telegram_alert_tracked("ops", "hello")
    assert sent is True
    assert chat is None and mid is None
    client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_tracked_send_no_token_fails():
    with _tg_patch(None), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=_FakeRedis()):
        sent, chat, mid = await sn.send_telegram_alert_tracked("ops", "hello")
    assert sent is False and chat is None and mid is None


@pytest.mark.asyncio
async def test_tracked_send_api_error_fails():
    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=RuntimeError("api down"))
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=_FakeRedis()):
        sent, _, _ = await sn.send_telegram_alert_tracked("ops", "hello")
    assert sent is False


@pytest.mark.asyncio
async def test_send_telegram_alert_bool_contract():
    with patch.object(sn, "send_telegram_alert_tracked", new=AsyncMock(return_value=(True, "1", 2))):
        assert await sn.send_telegram_alert("ops", "x") is True
    with patch.object(sn, "send_telegram_alert_tracked", new=AsyncMock(return_value=(False, None, None))):
        assert await sn.send_telegram_alert("ops", "x") is False


@pytest.mark.asyncio
async def test_edit_telegram_alert_success():
    client = AsyncMock()
    with _tg_patch(client):
        assert await sn.edit_telegram_alert("-1001", 777, "resolved") is True
    client.edit_message_text.assert_awaited_once_with("-1001", 777, "resolved")


@pytest.mark.asyncio
async def test_edit_telegram_alert_no_client():
    with _tg_patch(None):
        assert await sn.edit_telegram_alert("-1001", 777, "x") is False


@pytest.mark.asyncio
async def test_edit_telegram_alert_error_swallowed():
    client = AsyncMock()
    client.edit_message_text = AsyncMock(side_effect=RuntimeError("gone"))
    with _tg_patch(client):
        assert await sn.edit_telegram_alert("-1001", 777, "x") is False


@pytest.mark.asyncio
async def test_delete_telegram_alert_success():
    client = AsyncMock()
    client.delete_message = AsyncMock(return_value=True)
    with _tg_patch(client):
        assert await sn.delete_telegram_alert("-1001", 777) is True


@pytest.mark.asyncio
async def test_delete_telegram_alert_error_swallowed():
    client = AsyncMock()
    client.delete_message = AsyncMock(side_effect=RuntimeError("gone"))
    with _tg_patch(client):
        assert await sn.delete_telegram_alert("-1001", 777) is False


@pytest.mark.asyncio
async def test_post_ops_closure_sends_without_dedup_or_ntfy():
    client = AsyncMock()
    ntfy = AsyncMock()
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=ntfy):
        assert await sn.post_ops_closure("resolved: x") is True
        # identical repeat closures within the dedup window must ALL reach the
        # record channel (no dedup on closures) — and silently
        assert await sn.post_ops_closure("resolved: x") is True
    assert client.send_message.await_count == 2
    assert client.send_message.await_args.kwargs.get("disable_notification") is True
    ntfy.assert_not_awaited()  # closures are record-keeping, not push-worthy


@pytest.mark.asyncio
async def test_post_ops_closure_no_client():
    with _tg_patch(None):
        assert await sn.post_ops_closure("x") is False


@pytest.mark.asyncio
async def test_post_ops_closure_error_swallowed():
    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=RuntimeError("down"))
    with _tg_patch(client):
        assert await sn.post_ops_closure("x") is False


@pytest.mark.asyncio
async def test_tracked_send_closes_redis_clients():
    fakes = [_FakeRedis(), _FakeRedis()]
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 1})
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", side_effect=fakes):
        await sn.send_telegram_alert_tracked("ops", "hello")
    # check client and stamp client are distinct connections — both must close
    assert all(f.closed for f in fakes)
    assert len(fakes) == 2


@pytest.mark.asyncio
async def test_tracked_send_critical_mirror_failure_keeps_primary_receipt():
    """A failing ops mirror must not discard the critical-channel receipt —
    otherwise the retry duplicates the primary and strands the first copy."""
    client = AsyncMock()
    calls = []

    async def _send(chat, text, **kw):
        calls.append(chat)
        if chat == sn.TG_CHANNELS["ops"] and len(calls) > 1:
            raise RuntimeError("ops channel down")
        return {"message_id": 42}

    client.send_message = AsyncMock(side_effect=_send)
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=_FakeRedis()):
        sent, chat, mid = await sn.send_telegram_alert_tracked("critical", "boom")
    assert sent is True
    assert mid == 42  # primary receipt survives the mirror failure


@pytest.mark.asyncio
async def test_tracked_send_ntfy_fires_even_when_deduped():
    """ntfy/archive fanout must not be starved by telegram dedup — the
    incident archive feeds off repeats."""
    client = AsyncMock()
    ntfy = AsyncMock()
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=ntfy), patch("redis.asyncio.from_url", return_value=_FakeRedis(exists=True)):
        sent, _, _ = await sn.send_telegram_alert_tracked("ops", "hello")
    assert sent is True
    ntfy.assert_awaited_once()  # archive informed despite telegram suppression


@pytest.mark.asyncio
async def test_tracked_send_failure_leaves_dedup_unstamped():
    """A rejected send must not stamp dedup — the retry has to get through."""
    stamped = []

    class _SpyRedis(_FakeRedis):
        async def setex(self, key, ttl, val):
            stamped.append(key)
            return True

    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=RuntimeError("rejected"))
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=_SpyRedis()):
        sent, _, _ = await sn.send_telegram_alert_tracked("ops", "hello")
    assert sent is False
    assert stamped == []


# ---------------- phase 3: digest batching at the funnel ----------------


class _QueueRedis:
    def __init__(self, items=None):
        self.items = list(items or [])
        self.deleted = []
        self.sets = {}
        self.closed = False

    async def rpush(self, key, *vals):
        self.items.extend(vals)
        return len(self.items)

    async def lrange(self, key, start, end):
        return list(self.items)

    async def delete(self, key):
        self.deleted.append(key)
        self.items.clear()
        return 1

    async def get(self, key):
        return self.sets.get(key)

    async def set(self, key, val):
        self.sets[key] = val
        return True

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_tracked_send_intel_is_batched_not_posted():
    client = AsyncMock()
    rq = _QueueRedis()
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=rq):
        sent, chat, mid = await sn.send_telegram_alert_tracked("intel", "some insight")
    assert sent is True
    assert mid is None  # batched — no message receipt
    client.send_message.assert_not_awaited()
    assert len(rq.items) == 1
    assert "some insight" in rq.items[0]


@pytest.mark.asyncio
async def test_tracked_send_ops_and_critical_bypass_digest_queue():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 1})
    rq = _QueueRedis()
    with _tg_patch(client), patch.object(sn, "_post_ntfy_alert", new=AsyncMock()), patch("redis.asyncio.from_url", return_value=rq):
        await sn.send_telegram_alert_tracked("ops", "ops alert")
    assert len(rq.items) == 0
    client.send_message.assert_awaited()


@pytest.mark.asyncio
async def test_flush_digest_queue_sends_one_batched_message():
    import json as _json

    items = [_json.dumps({"sev": "intel", "text": f"insight-{i}", "ts": 1.0}) for i in range(3)]
    rq = _QueueRedis(items=items)
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 5})
    with _tg_patch(client), patch("redis.asyncio.from_url", return_value=rq):
        n = await sn.flush_digest_queue()
    assert n == 3
    client.send_message.assert_awaited_once()
    body = client.send_message.await_args.args[1]
    assert "3 item(s)" in body
    assert "insight-0" in body and "insight-2" in body
    assert not rq.items  # queue cleared


@pytest.mark.asyncio
async def test_flush_digest_queue_empty_is_noop():
    rq = _QueueRedis()
    client = AsyncMock()
    with _tg_patch(client), patch("redis.asyncio.from_url", return_value=rq):
        n = await sn.flush_digest_queue()
    assert n == 0
    client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_digest_flushed_today_reads_stamp():
    from datetime import UTC, datetime

    rq = _QueueRedis()
    rq.sets[sn.DIGEST_FLUSH_KEY] = datetime.now(UTC).date().isoformat()
    with patch("redis.asyncio.from_url", return_value=rq):
        assert await sn.digest_flushed_today() is True
    rq2 = _QueueRedis()
    with patch("redis.asyncio.from_url", return_value=rq2):
        assert await sn.digest_flushed_today() is False


@pytest.mark.asyncio
async def test_flush_requeues_when_delivery_fails():
    rq = _QueueRedis()
    import json as _json

    rq.items = [_json.dumps({"sev": "intel", "text": "report", "ts": 1})]
    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=RuntimeError("telegram down"))
    with _tg_patch(client), patch("redis.asyncio.from_url", return_value=rq):
        n = await sn.flush_digest_queue()
    assert n == 0
    assert len(rq.items) == 1  # re-queued — not dropped


@pytest.mark.asyncio
async def test_flush_requeues_when_no_client():
    rq = _QueueRedis()
    import json as _json

    rq.items = [_json.dumps({"sev": "intel", "text": "report", "ts": 1})]
    with _tg_patch(None), patch("redis.asyncio.from_url", return_value=rq):
        n = await sn.flush_digest_queue()
    assert n == 0
    assert len(rq.items) == 1


@pytest.mark.asyncio
async def test_empty_flush_still_stamps_the_window():
    rq = _QueueRedis()
    rq.items = []
    client = AsyncMock()
    with _tg_patch(client), patch("redis.asyncio.from_url", return_value=rq):
        n = await sn.flush_digest_queue()
    assert n == 0
    client.send_message.assert_not_awaited()
    from datetime import UTC, datetime

    assert rq.sets.get(sn.DIGEST_FLUSH_KEY) == datetime.now(UTC).date().isoformat()


@pytest.mark.asyncio
async def test_tracked_send_falls_back_to_direct_post_when_queue_fails():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 5})
    with (
        _tg_patch(client),
        patch.object(sn, "queue_digest", new=AsyncMock(return_value=False)),
        patch.object(sn, "_post_ntfy_alert", new=AsyncMock()),
        patch("redis.asyncio.from_url", side_effect=RuntimeError("no redis")),
    ):
        ok, chat, mid = await sn.send_telegram_alert_tracked("intel", "report text")
    assert ok is True
    client.send_message.assert_awaited()  # direct post, not dropped


@pytest.mark.asyncio
async def test_queue_digest_redis_failure_returns_false():
    with patch("redis.asyncio.from_url", side_effect=RuntimeError("no redis")):
        assert await sn.queue_digest("intel", "x") is False


@pytest.mark.asyncio
async def test_flush_redis_failure_returns_zero():
    with patch("redis.asyncio.from_url", side_effect=RuntimeError("no redis")):
        assert await sn.flush_digest_queue() == 0


@pytest.mark.asyncio
async def test_flush_handles_unparseable_items():
    rq = _QueueRedis(items=["not-json{{"])
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 1})
    with _tg_patch(client), patch("redis.asyncio.from_url", return_value=rq):
        n = await sn.flush_digest_queue()
    assert n == 1
    assert "not-json" in client.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_flush_requeue_failure_is_swallowed():
    rq = _QueueRedis(items=['{"sev":"intel","text":"x","ts":1}'])

    class FlakyRedis:
        def __init__(self):
            self.inner = rq
            self.calls = 0

        async def lrange(self, *a):
            return await self.inner.lrange(*a)

        async def delete(self, *a):
            return await self.inner.delete(*a)

        async def rpush(self, *a):
            self.rpush_attempted = True
            raise RuntimeError("redis died mid-requeue")

        async def get(self, *a):
            return None

        async def set(self, *a):
            return True

        async def aclose(self):
            pass

    flaky = FlakyRedis()
    flaky.rpush_attempted = False
    client = AsyncMock()
    client.send_message = AsyncMock(side_effect=RuntimeError("tg down"))
    with _tg_patch(client), patch("redis.asyncio.from_url", return_value=flaky):
        assert await sn.flush_digest_queue() == 0  # no raise
    assert flaky.rpush_attempted  # the requeue was actually attempted


@pytest.mark.asyncio
async def test_digest_flushed_today_redis_failure_returns_false():
    with patch("redis.asyncio.from_url", side_effect=RuntimeError("no redis")):
        assert await sn.digest_flushed_today() is False


def test_ntfy_actions_header_extras():
    header = sn._ntfy_actions_header(
        [
            {"action": "http", "label": "Go", "url": "https://x.test/a", "headers": {"X-Key": "v1"}, "body": "b=1"},
            "not-a-dict",
            {"action": "http", "url": "https://x.test/b"},
        ]
    )
    assert "headers.X-Key=v1" in header
    assert "body=b=1" in header
    assert "http, Open, https://x.test/b" in header  # empty label falls back
