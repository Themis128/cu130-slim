"""Behavioral coverage for the comment-autoreply service and sweep.

The guardrail-only suite in test_comment_autoreply.py covers classification;
these tests exercise the async adapter/dedupe/reply paths with platform and
DB boundaries faked. No external API, DMR, Redis, or Postgres needed.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import comment_autoreply as car
from app.worker.tasks import comment_autoreply as task


class _ExecResult:
    def __init__(self, rows=(), first=None, scalar=None):
        self._rows = list(rows)
        self._first = first
        self._scalar = scalar

    def first(self):
        return self._first

    def scalar(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, results=()):
        self.results = list(results)
        self.added = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, _stmt):
        if self.results:
            return self.results.pop(0)
        return _ExecResult()

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _stats():
    return {
        "status": "ok",
        "scanned": {},
        "replied": 0,
        "skipped": 0,
        "alerted": 0,
        "draft_failed": 0,
        "post_failed": 0,
        "deferred": 0,
        "hourly-capped": 0,
        "errors": [],
    }


def _patch_draft_deps(monkeypatch, responses, *, quality=True, grounded=True, style=True):
    import app.core.config as config
    import app.services.dmr as dmr
    import app.services.engagement as engagement
    import app.services.engagement_grounding as grounding

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(DMR_MID_MODEL="mid-model"))
    call = AsyncMock(side_effect=responses)
    monkeypatch.setattr(dmr, "call_dmr_chat", call)
    monkeypatch.setattr(engagement, "min_draft_score", lambda: 0)
    monkeypatch.setattr(engagement, "quality_gate", lambda *a, **k: (quality, {}, {}))
    monkeypatch.setattr(grounding, "normalize_llm_comment", lambda text: (text or "").strip())
    monkeypatch.setattr(grounding, "groundedness_check", lambda *a: (grounded, "ground-reason"))
    monkeypatch.setattr(grounding, "comment_style_check", lambda *a: (style, "style-reason"))
    return call


# ── service: drafting gate chain ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_draft_reply_success(monkeypatch):
    call = _patch_draft_deps(monkeypatch, [{"text": "Thanks Maria — glad it helped."}])
    draft, reason = await car.draft_reply("great post", "post body", "Maria", "linkedin", "praise")
    assert draft == "Thanks Maria — glad it helped."
    assert reason == ""
    assert call.await_count == 1
    assert call.await_args.kwargs["model_override"] == "mid-model"


@pytest.mark.asyncio
async def test_draft_reply_dmr_unavailable(monkeypatch):
    _patch_draft_deps(monkeypatch, [RuntimeError("dmr down")])
    draft, reason = await car.draft_reply("question?", "post", "A", "facebook", "question")
    assert draft is None and reason == "dmr-unavailable"


@pytest.mark.asyncio
async def test_draft_reply_empty_then_quality_failure(monkeypatch):
    _patch_draft_deps(monkeypatch, [{"text": ""}, {"text": "bad draft"}], quality=False)
    draft, reason = await car.draft_reply("question?", "post", "A", "facebook", "question")
    assert draft is None and reason == "quality-gate"


@pytest.mark.asyncio
async def test_draft_reply_groundedness_failure(monkeypatch):
    _patch_draft_deps(monkeypatch, [{"text": "ungrounded answer"}, {"text": "ungrounded answer"}], grounded=False)
    draft, reason = await car.draft_reply("question?", "post", "A", "facebook", "question")
    assert draft is None and reason == "ungrounded: ground-reason"


@pytest.mark.asyncio
async def test_draft_reply_style_failure(monkeypatch):
    _patch_draft_deps(monkeypatch, [{"text": "bad style"}, {"text": "bad style"}], style=False)
    draft, reason = await car.draft_reply("question?", "post", "A", "facebook", "question")
    assert draft is None and reason == "style: style-reason"


@pytest.mark.asyncio
async def test_draft_reply_too_long(monkeypatch):
    _patch_draft_deps(monkeypatch, [{"text": "x" * 601}, {"text": "x" * 601}])
    draft, reason = await car.draft_reply("question?", "post", "A", "linkedin", "question")
    assert draft is None and reason == "too-long"


# ── service: dedupe/event helpers ────────────────────────────────────────


@pytest.mark.asyncio
async def test_already_processed_true_false():
    team = uuid.uuid4()
    assert await car.already_processed(_FakeDB([_ExecResult(first=(1,))]), team, "facebook", "c1") is True
    assert await car.already_processed(_FakeDB([_ExecResult(first=None)]), team, "facebook", "c1") is False


@pytest.mark.asyncio
async def test_record_event_writes_dedupe_row_with_occurred_at():
    db = _FakeDB()
    team = uuid.uuid4()
    await car.record_event(db, team, "instagram", "c9", "replied", {"author": "A"})
    event = db.added[0]
    assert event.team_id == team
    assert event.event_type == car.EVENT_TYPE
    assert event.platform == "instagram"
    assert event.platform_event_id == "comment:instagram:c9"
    assert event.occurred_at is not None
    assert event.meta_data["outcome"] == "replied"
    assert event.meta_data["author"] == "A"


@pytest.mark.asyncio
async def test_replies_last_hour_scalar():
    assert await car.replies_last_hour(_FakeDB([_ExecResult(scalar=7)]), uuid.uuid4()) == 7
    assert await car.replies_last_hour(_FakeDB([_ExecResult(scalar=None)]), uuid.uuid4()) == 0


@pytest.mark.asyncio
async def test_pacing_delay_uses_human_jitter(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(car.random, "uniform", lambda a, b: 0.01)
    await car.pacing_delay()
    sleep.assert_awaited_once_with(0.01)


@pytest.mark.asyncio
async def test_alert_escalation_success_and_failure(monkeypatch):
    import app.services.slack_notifications as slack

    send = AsyncMock()
    monkeypatch.setattr(slack, "send_telegram_alert", send)
    await car.alert_escalation("facebook", "Alice", "refund please", "https://post")
    send.assert_awaited_once()
    assert send.await_args.args[0] == "P2"
    assert "Alice" in send.await_args.args[1]

    send.side_effect = RuntimeError("down")
    await car.alert_escalation("facebook", "Alice", "refund please", "")


# ── service: LinkedIn adapters ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_linkedin_comments_maps_and_filters(monkeypatch):
    import app.services.linkedin_community as community

    monkeypatch.setattr(
        community,
        "org_post_comments",
        AsyncMock(
            return_value={
                "comments": [
                    {
                        "comment_id": "c1",
                        "comment_urn": "urn:li:comment:1",
                        "post_urn": "urn:li:share:1",
                        "post_text": "post",
                        "post_url": "https://linkedin/post",
                        "actor": "Maria",
                        "text": "nice",
                    },
                    {"comment_id": "", "text": "dropped"},
                ]
            }
        ),
    )
    out = await car.fetch_linkedin_comments()
    assert out == [
        {
            "comment_id": "c1",
            "comment_urn": "urn:li:comment:1",
            "post_ref": "urn:li:share:1",
            "post_text": "post",
            "post_url": "https://linkedin/post",
            "author": "Maria",
            "text": "nice",
        }
    ]


@pytest.mark.asyncio
async def test_reply_linkedin_no_context_and_success(monkeypatch):
    import app.services.linkedin_feed as feed

    monkeypatch.setattr(feed, "org_ctx", AsyncMock(return_value=None))
    assert await car.reply_linkedin({"post_ref": "p"}, "hi") == {"error": "no-org-context"}

    comment = AsyncMock(return_value={"id": "reply"})
    monkeypatch.setattr(feed, "org_ctx", AsyncMock(return_value=("tok", "org-actor")))
    monkeypatch.setattr(feed, "comment", comment)
    out = await car.reply_linkedin({"post_ref": "p", "comment_urn": "urn:li:comment:1"}, "hi")
    assert out == {"id": "reply"}
    comment.assert_awaited_once_with("org-actor", "p", "hi", parent_comment="urn:li:comment:1")


# ── service: Meta adapters ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_decrypt_handles_bytes_and_foreign_buffer(monkeypatch):
    import app.core.security as security

    decrypts = []
    monkeypatch.setattr(security, "decrypt_token", lambda raw: decrypts.append(raw) or "token")
    assert await car._decrypt(SimpleNamespace(access_token_enc=b"enc")) == "token"
    assert await car._decrypt(SimpleNamespace(access_token_enc=memoryview(b"enc"))) == "token"
    assert decrypts == [b"enc", b"enc"]


def _account(platform_id="acct", username="cloudless.gr"):
    return SimpleNamespace(access_token_enc=b"enc", account_id=platform_id, username=username)


@pytest.mark.asyncio
async def test_fetch_instagram_comments_filters_and_maps(monkeypatch):
    import app.services.instagram_api as ig_api

    acc = _account("ig-user", "cloudless.gr")
    db = _FakeDB([_ExecResult(rows=[acc])])
    monkeypatch.setattr(car, "_decrypt", AsyncMock(return_value="tok"))
    now = datetime.now(UTC).isoformat()
    media = [
        {"id": "m1", "timestamp": now, "comments_count": 3, "caption": "caption", "permalink": "https://ig/post"},
        {"id": "old", "timestamp": (datetime.now(UTC) - timedelta(days=90)).isoformat(), "comments_count": 2},
        {"id": "zero", "timestamp": now, "comments_count": 0},
        {"id": "bad-date", "timestamp": "not-a-date", "comments_count": 0},
    ]
    comments = {
        "data": [
            {"id": "c1", "username": "fan", "text": "great"},
            {"id": "self", "username": "@cloudless.gr", "text": "own"},
            {"id": "", "username": "noid", "text": "dropped"},
        ]
    }

    class FakeIG:
        def __init__(self, access_token, ig_user_id, use_business_login_api=False):
            assert access_token == "tok" and ig_user_id == "ig-user"

        async def list_recent_media(self, limit):
            assert limit == car.scan_post_count()
            return media

        async def list_comments(self, media_id, limit):
            assert media_id == "m1" and limit == 50
            return comments

    monkeypatch.setattr(ig_api, "InstagramAPIClient", FakeIG)
    out = await car.fetch_instagram_comments(db, uuid.uuid4())
    assert len(out) == 1
    assert out[0]["comment_id"] == "c1"
    assert out[0]["post_ref"] == "m1"
    assert out[0]["post_text"] == "caption"
    assert out[0]["author"] == "fan"
    assert isinstance(out[0]["_client"], FakeIG)


@pytest.mark.asyncio
async def test_fetch_instagram_comments_failure_paths(monkeypatch):
    import app.services.instagram_api as ig_api

    good = _account("good", "cloudless.gr")
    bad_decrypt = _account("bad-decrypt", "cloudless.gr")
    bad_media = _account("bad-media", "cloudless.gr")
    bad_comments = _account("bad-comments", "cloudless.gr")
    db = _FakeDB([_ExecResult(rows=[bad_decrypt, bad_media, bad_comments, good])])
    monkeypatch.setattr(
        car,
        "_decrypt",
        AsyncMock(side_effect=[RuntimeError("bad blob"), "tok", "tok", "tok"]),
    )
    now = datetime.now(UTC).isoformat()

    class FakeIG:
        def __init__(self, access_token, ig_user_id, use_business_login_api=False):
            self.ig_user_id = ig_user_id

        async def list_recent_media(self, limit):
            if self.ig_user_id == "bad-media":
                raise RuntimeError("media down")
            return [{"id": "m1", "timestamp": now, "comments_count": 1}]

        async def list_comments(self, media_id, limit):
            if self.ig_user_id == "bad-comments":
                raise RuntimeError("comments down")
            return {"data": [{"id": "ok", "username": "someone", "text": "hi"}]}

    monkeypatch.setattr(ig_api, "InstagramAPIClient", FakeIG)
    out = await car.fetch_instagram_comments(db, uuid.uuid4())
    assert [c["comment_id"] for c in out] == ["ok"]


@pytest.mark.asyncio
async def test_reply_instagram_paths():
    assert await car.reply_instagram({"comment_id": "c"}, "hi") == {"error": "no-client"}

    class Client:
        async def reply_to_comment(self, cid, text):
            return {"id": "r1", "cid": cid, "text": text}

    out = await car.reply_instagram({"comment_id": "c", "_client": Client()}, "hi")
    assert out["id"] == "r1"

    class BadClient:
        async def reply_to_comment(self, cid, text):
            raise RuntimeError("boom")

    out = await car.reply_instagram({"comment_id": "c", "_client": BadClient()}, "hi")
    assert "boom" in out["error"]


@pytest.mark.asyncio
async def test_fetch_facebook_comments_filters_and_maps(monkeypatch):
    import app.services.facebook_api as fb_api

    acc = _account("page-1", "Cloudless")
    db = _FakeDB([_ExecResult(rows=[acc])])
    monkeypatch.setattr(car, "_decrypt", AsyncMock(return_value="tok"))
    now = datetime.now(UTC).isoformat()
    posts = [
        {"id": "p1", "created_time": now, "message": "post copy", "permalink_url": "https://fb/post"},
        {"id": "old", "created_time": (datetime.now(UTC) - timedelta(days=90)).isoformat(), "message": "old"},
        {"id": "bad-date", "created_time": "not-a-date", "message": "still scanned"},
    ]
    comments = [
        {"id": "c1", "from": {"id": "user-1", "name": "Maria"}, "message": "question"},
        {"id": "nested", "parent": {"id": "c1"}, "from": {"id": "user-2", "name": "Nested"}, "message": "nested"},
        {"id": "self", "from": {"id": "page-1", "name": "Cloudless"}, "message": "own"},
        {"id": "", "from": {"id": "user-3", "name": "NoId"}, "message": "dropped"},
    ]

    class FakeFB:
        def __init__(self, access_token, page_id):
            assert access_token == "tok" and page_id == "page-1"
            self.calls = 0

        async def list_page_posts(self, limit):
            assert limit == car.scan_post_count()
            return posts

        async def list_post_comments(self, post_id, limit):
            self.calls += 1
            assert limit == 50
            return comments if post_id in {"p1", "bad-date"} else []

    monkeypatch.setattr(fb_api, "FacebookAPIClient", FakeFB)
    out = await car.fetch_facebook_comments(db, uuid.uuid4())
    assert len(out) == 2  # p1 and bad-date each contribute the one valid top-level external comment
    assert out[0]["comment_id"] == "c1"
    assert out[0]["post_ref"] == "p1"
    assert out[0]["post_text"] == "post copy"
    assert out[0]["author"] == "Maria"
    assert out[0]["own_page_id"] == "page-1"
    assert isinstance(out[0]["_client"], FakeFB)


@pytest.mark.asyncio
async def test_fetch_facebook_comments_failure_paths(monkeypatch):
    import app.services.facebook_api as fb_api

    rows = [_account("bad-decrypt"), _account("bad-posts"), _account("bad-comments"), _account("good")]
    db = _FakeDB([_ExecResult(rows=rows)])
    monkeypatch.setattr(car, "_decrypt", AsyncMock(side_effect=[RuntimeError("bad blob"), "tok", "tok", "tok"]))

    class FakeFB:
        def __init__(self, access_token, page_id):
            self.page_id = page_id

        async def list_page_posts(self, limit):
            if self.page_id == "bad-posts":
                raise RuntimeError("posts down")
            return [{"id": "p1", "created_time": datetime.now(UTC).isoformat(), "message": "post"}]

        async def list_post_comments(self, post_id, limit):
            if self.page_id == "bad-comments":
                raise RuntimeError("comments down")
            return [{"id": "ok", "from": {"id": "u", "name": "Fan"}, "message": "hi"}]

    monkeypatch.setattr(fb_api, "FacebookAPIClient", FakeFB)
    out = await car.fetch_facebook_comments(db, uuid.uuid4())
    assert [c["comment_id"] for c in out] == ["ok"]


@pytest.mark.asyncio
async def test_reply_facebook_paths():
    assert await car.reply_facebook({"comment_id": "c"}, "hi") == {"error": "no-client"}

    class Client:
        async def reply_to_comment(self, cid, text):
            return {"id": "r1"}

    assert (await car.reply_facebook({"comment_id": "c", "_client": Client()}, "hi"))["id"] == "r1"

    class BadClient:
        async def reply_to_comment(self, cid, text):
            raise RuntimeError("boom")

    assert "boom" in (await car.reply_facebook({"comment_id": "c", "_client": BadClient()}, "hi"))["error"]


# ── worker sweep helpers ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_teams_returns_scalar_rows():
    teams = [uuid.uuid4(), uuid.uuid4()]
    out = await task._resolve_teams(_FakeDB([_ExecResult(rows=teams)]))
    assert out == teams


@pytest.mark.asyncio
async def test_seeded_in_human_gate_empty_true_false():
    assert await task._seeded_in_human_gate(_FakeDB(), "") is False
    assert await task._seeded_in_human_gate(_FakeDB([_ExecResult(first=(1,))]), "urn") is True
    assert await task._seeded_in_human_gate(_FakeDB([_ExecResult(first=None)]), "urn") is False


def _patch_process_common(monkeypatch, *, already=False, seeded=False, hourly=0, draft=("reply", ""), replier_result=None):
    monkeypatch.setattr(car, "already_processed", AsyncMock(return_value=already))
    monkeypatch.setattr(task, "_seeded_in_human_gate", AsyncMock(return_value=seeded))
    monkeypatch.setattr(car, "replies_last_hour", AsyncMock(return_value=hourly))
    monkeypatch.setattr(car, "draft_reply", AsyncMock(return_value=draft))
    monkeypatch.setattr(car, "record_event", AsyncMock())
    monkeypatch.setattr(car, "alert_escalation", AsyncMock())
    monkeypatch.setattr(car, "pacing_delay", AsyncMock())
    replier = AsyncMock(return_value=replier_result if replier_result is not None else {})
    monkeypatch.setitem(car.REPLIERS, "facebook", replier)
    return replier


@pytest.mark.asyncio
async def test_process_platform_unknown_and_fetch_error(monkeypatch):
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "unknown", stats)
    assert stats["scanned"] == {}

    async def bad_fetch(db, team):
        raise RuntimeError("fetch down")

    monkeypatch.setitem(car.FETCHERS, "facebook", bad_fetch)
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert "facebook-fetch" in stats["errors"][0]


@pytest.mark.asyncio
async def test_process_platform_successful_reply(monkeypatch):
    comments = [{"comment_id": "c1", "text": "Great post", "author": "Maria", "post_text": "post"}]

    async def fetch(db, team):
        return comments

    monkeypatch.setitem(car.FETCHERS, "facebook", fetch)
    replier = _patch_process_common(monkeypatch)
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["scanned"] == {"facebook": 1}
    assert stats["replied"] == 1
    replier.assert_awaited_once_with(comments[0], "reply")
    assert car.record_event.await_args.args[4] == "replied"
    car.pacing_delay.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_platform_skip_alert_and_failure_buckets(monkeypatch):
    comments = [
        {"comment_id": ""},
        {"comment_id": "spam", "text": "make money with passive income bit.ly/x", "author": "Spammer"},
        {"comment_id": "legal", "text": "I want a refund", "author": "Angry", "post_url": "u"},
        {"comment_id": "draftfail", "text": "How much does it cost?", "author": "Lead"},
        {"comment_id": "postfail", "text": "Great post", "author": "Maria"},
    ]

    async def fetch(db, team):
        return comments

    monkeypatch.setitem(car.FETCHERS, "facebook", fetch)
    draft = AsyncMock(side_effect=[(None, "quality-gate"), ("reply", "")])
    monkeypatch.setattr(car, "draft_reply", draft)
    _patch_process_common(monkeypatch, replier_result={"error": "permission"})
    # Restore the side_effect overwritten by the common patch.
    monkeypatch.setattr(car, "draft_reply", draft)
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["skipped"] == 1
    assert stats["alerted"] == 1
    assert stats["draft_failed"] == 1
    assert stats["post_failed"] == 1
    outcomes = [call.args[4] for call in car.record_event.await_args_list]
    assert outcomes == ["skipped-spam", "alerted", "draft-failed", "post-failed"]


@pytest.mark.asyncio
async def test_process_platform_already_processed_gate_cap_and_deferred(monkeypatch):
    async def fetch(db, team):
        return [{"comment_id": "c1", "text": "Great post", "author": "A"}]

    monkeypatch.setitem(car.FETCHERS, "facebook", fetch)

    _patch_process_common(monkeypatch, already=True)
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["replied"] == 0 and car.record_event.await_count == 0

    _patch_process_common(monkeypatch, seeded=True)
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["skipped"] == 1
    assert car.record_event.await_args.args[4] == "owned-by-gate-queue"

    _patch_process_common(monkeypatch, hourly=car.max_per_hour())
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["hourly-capped"] == 1
    assert car.record_event.await_count == 0

    _patch_process_common(monkeypatch)
    stats = _stats()
    stats["replied"] = car.max_per_run()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["deferred"] == 1


@pytest.mark.asyncio
async def test_process_platform_replier_exception_records_post_failed(monkeypatch):
    async def fetch(db, team):
        return [{"comment_id": "c1", "text": "Great post", "author": "A"}]

    async def bad_replier(comment, draft):
        raise RuntimeError("api down")

    monkeypatch.setitem(car.FETCHERS, "facebook", fetch)
    _patch_process_common(monkeypatch)
    monkeypatch.setitem(car.REPLIERS, "facebook", bad_replier)
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "facebook", stats)
    assert stats["post_failed"] == 1
    assert car.record_event.await_args.args[4] == "post-failed"


@pytest.mark.asyncio
async def test_process_platform_linkedin_post_text_map(monkeypatch):
    import app.services.linkedin_feed as feed

    async def fetch(db, team):
        return [{"comment_id": "c1", "comment_urn": "cu", "post_ref": "urn:li:share:1", "text": "Great post", "author": "A"}]

    monkeypatch.setitem(car.FETCHERS, "linkedin", fetch)
    _patch_process_common(monkeypatch, draft=(None, "quality-gate"))
    monkeypatch.setitem(car.REPLIERS, "linkedin", AsyncMock(return_value={}))
    monkeypatch.setattr(feed, "org_ctx", AsyncMock(return_value=("tok", "org")))
    monkeypatch.setattr(
        feed,
        "list_posts",
        AsyncMock(
            return_value={
                "posts": [
                    {"id": "urn:li:share:1", "commentary": {"text": "grounding post"}},
                    {"id": "urn:li:share:2", "commentary": "plain commentary"},
                ]
            }
        ),
    )
    stats = _stats()
    await task._process_platform(_FakeDB(), uuid.uuid4(), "linkedin", stats)
    assert stats["draft_failed"] == 1
    assert car.draft_reply.await_args.args[1] == "grounding post"

    monkeypatch.setattr(feed, "org_ctx", AsyncMock(side_effect=RuntimeError("ctx down")))
    await task._process_platform(_FakeDB(), uuid.uuid4(), "linkedin", _stats())  # exception is non-fatal


# ── worker: run orchestration ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_disabled(monkeypatch):
    monkeypatch.delenv("COMMENT_AUTOREPLY_ENABLED", raising=False)
    out = await task._run()
    assert out["status"] == "disabled"


class _SessionCM:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_run_enabled_processes_platforms_and_rolls_back_errors(monkeypatch):
    monkeypatch.setenv("COMMENT_AUTOREPLY_ENABLED", "true")
    monkeypatch.setenv("COMMENT_AUTOREPLY_PLATFORMS", "linkedin,facebook")
    db = _FakeDB()
    monkeypatch.setattr(task, "task_session", lambda: _SessionCM(db))
    team = uuid.uuid4()
    monkeypatch.setattr(task, "_resolve_teams", AsyncMock(return_value=[team]))
    process = AsyncMock(side_effect=[None, RuntimeError("boom"), None])
    monkeypatch.setattr(task, "_process_platform", process)
    out = await task._run()
    assert out["status"] == "ok"
    assert process.await_count == 2
    assert db.commits == 1
    assert db.rollbacks == 1
    assert len(out["errors"]) == 1 and "facebook" in out["errors"][0]


def test_celery_wrapper_delegates(monkeypatch):
    monkeypatch.setattr(task, "_run", lambda: "coroutine")
    monkeypatch.setattr(task, "run_async", lambda coro: {"wrapped": coro})
    assert task.comment_autoreply_sweep.run() == {"wrapped": "coroutine"}
