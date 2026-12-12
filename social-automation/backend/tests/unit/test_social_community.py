"""Unit tests for the Meta community-moderation lane's safety contract."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from app.services import social_community as sc
from app.worker.tasks import social_community as task


class _AllResult:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _FirstResult:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row

    def scalars(self):
        return self


def _db_mock():
    db = mock.MagicMock()
    db.execute = mock.AsyncMock()
    db.commit = mock.AsyncMock()
    return db


def test_age_h_parses_iso_and_rejects_bad_input():
    assert sc._age_h(datetime.now(UTC).isoformat()) < 0.01
    assert sc._age_h("not-a-date") is None
    assert sc._age_h(None) is None


@pytest.mark.asyncio
async def test_ig_comment_accounts_dedupes_per_user_and_prefers_graph_lane():
    graph_row = SimpleNamespace(
        id=uuid.uuid4(),
        username="cloudless.gr",
        access_token_enc="enc",
        scopes=["instagram_manage_comments"],
    )
    biz_row = SimpleNamespace(
        id=uuid.uuid4(),
        username="cloudless.gr",
        access_token_enc="enc",
        scopes=["instagram_business_manage_comments"],
    )
    no_scope = SimpleNamespace(id=uuid.uuid4(), username="other", access_token_enc="enc", scopes=[])
    db = _db_mock()
    db.execute.return_value = _AllResult([biz_row, no_scope, graph_row])

    rows = await sc._ig_comment_accounts(db)

    assert rows == [graph_row]


@pytest.mark.asyncio
async def test_fb_post_comments_filters_page_authored_comments():
    acct = SimpleNamespace(
        id=uuid.uuid4(),
        username="cloudless.gr",
        account_id="page-1",
        access_token_enc="enc",
    )
    now = datetime.now(UTC).isoformat()

    class FakeFacebookAPIClient:
        def __init__(self, access_token, page_id):
            assert access_token == "plain"
            assert page_id == "page-1"

        async def list_published_posts(self, limit=10):
            return [{"id": "post-1", "message": "post", "created_time": now}]

        async def list_comments(self, post_id, limit=50):
            assert post_id == "post-1"
            return [
                {"id": "own", "message": "page reply", "from": {"id": "page-1", "name": "cloudless.gr"}},
                {"id": "c1", "message": "how much?", "from": {"id": "u1", "name": "Maria"}, "created_time": now},
            ]

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_fb_page_accounts", one_account),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", FakeFacebookAPIClient),
    ):
        out = await sc.fb_post_comments(mock.AsyncMock(), max_posts=1)

    assert out["posts_scanned"] == 1
    assert [c["comment_id"] for c in out["comments"]] == ["c1"]
    assert out["comments"][0]["actor"] == "Maria"


@pytest.mark.asyncio
async def test_moderate_uses_ig_event_type_and_defers_replies_by_default():
    account_id = uuid.uuid4()
    team_id = uuid.uuid4()
    comment = {
        "post_id": "media-1",
        "comment_id": "comment-1",
        "actor": "maria",
        "text": "how much does this cost?",
        "social_account_id": str(account_id),
    }
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    alerts = []
    db = _db_mock()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=team_id))
    record = mock.AsyncMock()
    seed = mock.AsyncMock()

    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="question"),
        mock.patch.object(task, "_record", new=record),
        mock.patch.object(task, "_seed_reply", new=seed),
    ):
        await task._moderate(db, "instagram", [comment], stats, alerts)

    assert stats["questions"] == 1
    seed.assert_not_awaited()
    assert record.await_args.args[4] == "ig_community_comment"
    assert record.await_args.args[6] == "reply_autoreply_lane"
    assert alerts


@pytest.mark.asyncio
async def test_seed_reply_reverse_dedupes_against_comment_autoreply():
    db = _db_mock()
    db.execute.return_value = _FirstResult(None)
    comment = {"post_id": "media-1", "comment_id": "comment-1", "text": "question", "social_account_id": str(uuid.uuid4())}

    with mock.patch("app.services.comment_autoreply.already_processed", new=mock.AsyncMock(return_value=True)):
        seeded = await task._seed_reply(db, uuid.uuid4(), "instagram", comment, "question")

    assert seeded is False
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_ig_post_comments_scans_media_filters_old_own_and_missing_ids():
    account_id = uuid.uuid4()
    acct = SimpleNamespace(id=account_id, username="@cloudless.gr", account_id="ig-1", access_token_enc="enc")
    now = datetime.now(UTC).isoformat()
    old = "2020-01-01T00:00:00+00:00"
    calls = []

    class FakeIG:
        async def list_recent_media(self, limit=10):
            assert limit == 4
            return [
                {"id": "m1", "timestamp": now, "permalink": "https://ig/p/m1"},
                {"id": "old", "timestamp": old},
                {"id": "", "timestamp": now},
            ]

        async def list_comments(self, media_id, limit=50):
            calls.append(media_id)
            assert media_id == "m1"
            return {
                "data": [
                    {"id": "own", "username": "cloudless.gr", "text": "ours", "timestamp": now},
                    {"id": "c1", "username": "Maria", "text": "how much?", "timestamp": now},
                ]
            }

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_ig_comment_accounts", one_account),
        mock.patch.object(sc, "_ig_client", return_value=FakeIG()),
    ):
        out = await sc.ig_post_comments(mock.AsyncMock(), max_media=4, max_age_h=24)

    assert calls == ["m1"]
    assert out["media_scanned"] == 3
    assert out["errors"] == []
    assert [c["comment_id"] for c in out["comments"]] == ["c1"]
    row = out["comments"][0]
    assert row["actor"] == "Maria"
    assert row["post_permalink"] == "https://ig/p/m1"
    assert row["social_account_id"] == str(account_id)


@pytest.mark.asyncio
async def test_ig_post_comments_records_media_and_comment_errors():
    acct = SimpleNamespace(id=uuid.uuid4(), username="cloudless.gr", account_id="ig-1", access_token_enc="enc")
    now = datetime.now(UTC).isoformat()

    class FakeIG:
        async def list_recent_media(self, limit=10):
            return [{"id": "m1", "timestamp": now}]

        async def list_comments(self, media_id, limit=50):
            raise RuntimeError("boom")

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_ig_comment_accounts", one_account),
        mock.patch.object(sc, "_ig_client", return_value=FakeIG()),
    ):
        out = await sc.ig_post_comments(mock.AsyncMock(), max_media=1)

    assert out["media_scanned"] == 1
    assert out["comments"] == []
    assert out["errors"] == ["ig:cloudless.gr: comments m1 RuntimeError"]

    class BrokenMediaIG:
        async def list_recent_media(self, limit=10):
            raise RuntimeError("media boom")

    with (
        mock.patch.object(sc, "_ig_comment_accounts", one_account),
        mock.patch.object(sc, "_ig_client", return_value=BrokenMediaIG()),
    ):
        out = await sc.ig_post_comments(mock.AsyncMock(), max_media=1)

    assert out["media_scanned"] == 0
    assert out["errors"] == ["ig:cloudless.gr: media list RuntimeError"]


@pytest.mark.asyncio
async def test_fb_post_comments_skips_old_or_idless_posts_and_records_comment_errors():
    acct = SimpleNamespace(id=uuid.uuid4(), username="cloudless.gr", account_id="123", access_token_enc="enc")
    now = datetime.now(UTC).isoformat()

    class FakeFacebookAPIClient:
        def __init__(self, access_token, page_id):
            pass

        async def list_published_posts(self, limit=10):
            return [
                {"id": "", "created_time": now},
                {"id": "old", "created_time": "2020-01-01T00:00:00+00:00"},
                {"id": "123_456", "created_time": now},
            ]

        async def list_comments(self, post_id, limit=50):
            raise RuntimeError("comments boom")

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_fb_page_accounts", one_account),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", FakeFacebookAPIClient),
    ):
        out = await sc.fb_post_comments(mock.AsyncMock(), max_posts=3, max_age_h=24)

    assert out["posts_scanned"] == 3
    assert out["comments"] == []
    assert out["errors"] == ["fb:cloudless.gr: comments 123_456 RuntimeError"]


@pytest.mark.asyncio
async def test_record_writes_analytics_event_shape():
    db = _db_mock()
    team_id = uuid.uuid4()
    account_id = uuid.uuid4()
    comment = {
        "post_id": "p1",
        "comment_id": "c1",
        "actor": "maria",
        "text": "question",
        "social_account_id": str(account_id),
    }

    await task._record(db, team_id, comment, "instagram", "ig_community_comment", "question", "reply_autoreply_lane")

    event = db.add.call_args.args[0]
    assert event.team_id == team_id
    assert event.social_account_id == account_id
    assert event.event_type == "ig_community_comment"
    assert event.platform == "instagram"
    assert event.platform_event_id == "c1"
    assert event.meta_data["bucket"] == "question"
    assert event.meta_data["action"] == "reply_autoreply_lane"


@pytest.mark.asyncio
async def test_seed_reply_creates_candidate_and_human_gate_action():
    db = _db_mock()
    db.execute.return_value = _FirstResult(None)
    team_id = uuid.uuid4()
    account_id = uuid.uuid4()
    comment = {
        "post_id": "media-1",
        "comment_id": "comment-1",
        "actor": "maria",
        "text": "how much?",
        "social_account_id": str(account_id),
        "account_user": "cloudless.gr",
        "post_permalink": "https://ig/p/media-1",
    }

    with mock.patch("app.services.comment_autoreply.already_processed", new=mock.AsyncMock(return_value=False)):
        seeded = await task._seed_reply(db, team_id, "instagram", comment, "question")

    assert seeded is True
    assert db.add.call_count == 2
    candidate = db.add.call_args_list[0].args[0]
    action = db.add.call_args_list[1].args[0]
    assert candidate.post_id == "media-1"
    assert candidate.meta_data["source"] == "community_reply"
    assert action.status == "pending_human_gate"
    assert action.action == "comment"
    assert action.meta_data["reply_to_comment"] == "comment-1"
    assert action.meta_data["social_account_id"] == str(account_id)


@pytest.mark.asyncio
async def test_moderate_returns_without_team_and_seeds_replies_when_enabled(monkeypatch):
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    db = _db_mock()
    db.execute.return_value = _FirstResult(None)
    await task._moderate(db, "facebook", [{"comment_id": "c", "social_account_id": str(uuid.uuid4())}], stats, [])
    assert stats == {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}

    team_id = uuid.uuid4()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=team_id))
    comment = {"post_id": "p", "comment_id": "c", "actor": "m", "text": "price?", "social_account_id": str(uuid.uuid4())}
    monkeypatch.setattr(task, "SEED_REPLIES", True)
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="lead"),
        mock.patch.object(task, "_seed_reply", new=mock.AsyncMock(return_value=True)) as seed,
        mock.patch.object(task, "_record", new=mock.AsyncMock()) as record,
    ):
        await task._moderate(db, "facebook", [comment], stats, [])

    assert stats["leads"] == 1
    assert stats["reply_seeded"] == 1
    seed.assert_awaited_once()
    assert record.await_args.args[6] == "reply_seeded"


@pytest.mark.asyncio
async def test_moderate_spam_hide_dry_run_success_and_failure(monkeypatch):
    account_id = uuid.uuid4()
    team_id = uuid.uuid4()
    acc = SimpleNamespace(team_id=team_id, access_token_enc="enc", account_id="123")
    db = _db_mock()
    db.execute.return_value = _FirstResult(acc)

    class FakeFacebookAPIClient:
        def __init__(self, access_token, page_id):
            assert access_token == "plain"
            assert page_id == "123"

        async def hide_comment(self, comment_id, hide=True):
            if comment_id == "bad":
                raise RuntimeError("hide boom")
            return {"success": True}

    def spam_comment(cid):
        return {"post_id": "p", "comment_id": cid, "actor": "m", "text": "crypto promo", "social_account_id": str(account_id)}

    monkeypatch.setattr(task, "FB_HIDE", True)
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=mock.AsyncMock()) as record,
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", FakeFacebookAPIClient),
    ):
        await task._moderate(db, "facebook", [spam_comment("good"), spam_comment("bad")], stats, [])

    assert stats["spam"] == 2
    assert stats["hidden"] == 1
    assert stats["errors"] == ["hide bad: RuntimeError"]
    assert [call.args[6] for call in record.await_args_list] == ["hidden", "hide_failed"]

    monkeypatch.setattr(task, "FB_HIDE", False)
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    alerts = []
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=mock.AsyncMock()),
    ):
        await task._moderate(db, "facebook", [spam_comment("dry")], stats, alerts)

    assert stats["hide_dry_run"] == 1
    assert alerts and "hide disabled" in alerts[0]


@pytest.mark.asyncio
async def test_run_collects_scans_moderates_and_alerts(monkeypatch):
    db = _db_mock()

    class Session:
        async def __aenter__(self):
            return db

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_ig(db, max_media, max_age_h):
        return {"comments": [{"comment_id": "i1"}], "errors": ["igerr"]}

    async def fake_fb(db, max_posts, max_age_h):
        return {"comments": [{"comment_id": "f1"}, {"comment_id": "f2"}], "errors": []}

    async def fake_moderate(db, platform, comments, stats, alerts):
        stats["leads"] += len(comments)
        if platform == "instagram":
            alerts.append("instagram lead @m: price?")

    send_alert = mock.AsyncMock()
    with (
        mock.patch.object(task, "task_session", return_value=Session()),
        mock.patch.object(task.social_community, "ig_post_comments", new=fake_ig),
        mock.patch.object(task.social_community, "fb_post_comments", new=fake_fb),
        mock.patch.object(task, "_moderate", new=fake_moderate),
        mock.patch("app.services.slack_notifications.send_telegram_alert", new=send_alert),
    ):
        stats = await task._run()

    assert stats["comments"] == 3
    assert stats["ig"]["comments"] == 1
    assert stats["fb"]["comments"] == 2
    assert stats["ig"]["errors"] == ["igerr"]
    assert stats["leads"] == 3
    db.commit.assert_awaited_once()
    send_alert.assert_awaited_once()
    assert "Meta community" in send_alert.await_args.args[1]


def test_ig_client_honors_business_login_lane():
    acct = SimpleNamespace(
        access_token_enc="enc",
        account_id="ig-1",
        meta_data={"login_type": "business_login"},
    )
    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.instagram_api.InstagramAPIClient", return_value="client") as client_cls,
    ):
        assert sc._ig_client(acct) == "client"
    client_cls.assert_called_once_with(access_token="plain", ig_user_id="ig-1", use_business_login_api=True)


@pytest.mark.asyncio
async def test_fb_page_accounts_requires_token_and_both_scopes():
    good = SimpleNamespace(access_token_enc="enc", scopes=["pages_read_engagement", "pages_manage_engagement"])
    missing_scope = SimpleNamespace(access_token_enc="enc", scopes=["pages_read_engagement"])
    missing_token = SimpleNamespace(access_token_enc="", scopes=["pages_read_engagement", "pages_manage_engagement"])
    db = _db_mock()
    db.execute.return_value = _AllResult([good, missing_scope, missing_token])

    assert await sc._fb_page_accounts(db) == [good]


@pytest.mark.asyncio
async def test_fb_post_comments_records_post_list_error():
    acct = SimpleNamespace(id=uuid.uuid4(), username="cloudless.gr", account_id="123", access_token_enc="enc")

    class BrokenFacebookAPIClient:
        def __init__(self, access_token, page_id):
            pass

        async def list_published_posts(self, limit=10):
            raise RuntimeError("posts boom")

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_fb_page_accounts", one_account),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", BrokenFacebookAPIClient),
    ):
        out = await sc.fb_post_comments(_db_mock(), max_posts=1)

    assert out == {"comments": [], "posts_scanned": 0, "errors": ["fb:cloudless.gr: posts list RuntimeError"]}


def test_celery_wrapper_delegates(monkeypatch):
    monkeypatch.setattr(task, "_run", lambda: "coroutine")
    monkeypatch.setattr(task, "run_async", lambda coro: {"wrapped": coro})
    assert task.moderate_social_community.run() == {"wrapped": "coroutine"}


@pytest.mark.asyncio
async def test_already_seen_true_and_false():
    db = _db_mock()
    db.execute.return_value = _FirstResult((uuid.uuid4(),))
    assert await task._already_seen(db, uuid.uuid4(), "ig_community_comment", "c1") is True
    db.execute.return_value = _FirstResult(None)
    assert await task._already_seen(db, uuid.uuid4(), "ig_community_comment", "c1") is False


@pytest.mark.asyncio
async def test_seed_reply_rejects_missing_ids_and_existing_action():
    db = _db_mock()
    assert await task._seed_reply(db, uuid.uuid4(), "instagram", {"post_id": "p"}, "question") is False

    db.execute.return_value = _FirstResult((uuid.uuid4(),))
    seeded = await task._seed_reply(db, uuid.uuid4(), "instagram", {"post_id": "p", "comment_id": "c"}, "question")
    assert seeded is False
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_moderate_dedupes_seen_or_idless_comments():
    team_id = uuid.uuid4()
    db = _db_mock()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=team_id))
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    comments = [
        {"post_id": "p", "comment_id": "", "social_account_id": str(uuid.uuid4())},
        {"post_id": "p", "comment_id": "seen", "social_account_id": str(uuid.uuid4())},
    ]
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=True)),
        mock.patch.object(task, "_record", new=mock.AsyncMock()) as record,
    ):
        await task._moderate(db, "instagram", comments, stats, [])
    assert stats["dedup"] == 2
    record.assert_not_awaited()


@pytest.mark.asyncio
async def test_moderate_instagram_hide_uses_ig_client(monkeypatch):
    team_id = uuid.uuid4()
    acc = SimpleNamespace(team_id=team_id, access_token_enc="enc", account_id="ig-1")
    db = _db_mock()
    db.execute.return_value = _FirstResult(acc)
    hidden = []

    class FakeIG:
        async def hide_comment(self, comment_id, hide=True):
            hidden.append((comment_id, hide))

    comment = {"post_id": "p", "comment_id": "c", "actor": "m", "text": "crypto", "social_account_id": str(uuid.uuid4())}
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    monkeypatch.setattr(task, "IG_HIDE", True)
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=mock.AsyncMock()) as record,
        mock.patch.object(task.social_community, "_ig_client", return_value=FakeIG()),
    ):
        await task._moderate(db, "instagram", [comment], stats, [])

    assert hidden == [("c", True)]
    assert stats["hidden"] == 1
    assert record.await_args.args[6] == "hidden"


@pytest.mark.asyncio
async def test_moderate_seed_reply_deduped_marks_action(monkeypatch):
    team_id = uuid.uuid4()
    db = _db_mock()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=team_id))
    comment = {"post_id": "p", "comment_id": "c", "actor": "m", "text": "price?", "social_account_id": str(uuid.uuid4())}
    stats = {"dedup": 0, "spam": 0, "hidden": 0, "hide_dry_run": 0, "leads": 0, "questions": 0, "reply_seeded": 0, "errors": []}
    monkeypatch.setattr(task, "SEED_REPLIES", True)
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="question"),
        mock.patch.object(task, "_seed_reply", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "_record", new=mock.AsyncMock()) as record,
    ):
        await task._moderate(db, "facebook", [comment], stats, [])

    assert stats["questions"] == 1
    assert stats["reply_seeded"] == 0
    assert record.await_args.args[6] == "reply_deduped"
