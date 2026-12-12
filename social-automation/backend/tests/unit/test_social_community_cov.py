"""Coverage for the Meta community-moderation lane — gaps behind test_social_community.py.

Covers: ``services/social_community`` (client/account plumbing + scan error
paths), ``worker/tasks/social_community`` (wrapper, dedupe, seed, record,
moderate branches, _run), the ``_api_comment_reply`` lanes in fb/ig actors,
the new ``FacebookAPIClient`` comment methods, and the comment_autoreply
account-skip branch.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

import app.services.facebook_api as fbapi
from app.services import comment_autoreply
from app.services import social_community as sc
from app.services.engagement_actors import fb_actor, ig_actor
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


def _closing_run_async(ret=None):
    def _run(coro):
        if hasattr(coro, "close"):
            coro.close()
        return ret

    return _run


class _Sess:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {}

    def json(self):
        return self._body

    @property
    def text(self):
        return str(self._body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise fbapi.FacebookAPIError(self.status_code, self.text, "u")


class _Client:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def _next(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        return self._responses.pop(0) if self._responses else _Resp(500, "empty")

    async def get(self, url, **kw):
        return await self._next("GET", url, **kw)

    async def post(self, url, **kw):
        return await self._next("POST", url, **kw)


# ── services/social_community ─────────────────────────────────────────────


def test_ig_client_picks_login_lane():
    acct = SimpleNamespace(
        meta_data={"login_type": "business_login"}, access_token_enc="enc", account_id="1784"
    )
    captured = {}

    class FakeClient:
        def __init__(self, access_token, ig_user_id, use_business_login_api):
            captured.update(
                token=access_token, uid=ig_user_id, biz=use_business_login_api
            )

    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.instagram_api.InstagramAPIClient", FakeClient),
    ):
        sc._ig_client(acct)
    assert captured == {"token": "plain", "uid": "1784", "biz": True}


@pytest.mark.asyncio
async def test_ig_comment_accounts_keeps_first_graph_lane_row():
    graph_first = SimpleNamespace(
        id=uuid.uuid4(),
        username="cloudless.gr",
        access_token_enc="enc",
        scopes=["instagram_manage_comments"],
    )
    biz_second = SimpleNamespace(
        id=uuid.uuid4(),
        username="cloudless.gr",
        access_token_enc="enc",
        scopes=["instagram_manage_comments", "instagram_business_manage_comments"],
    )
    db = mock.AsyncMock()
    db.execute.return_value = _AllResult([graph_first, biz_second])

    with mock.patch(
        "app.services.comment_autoreply.ig_account_allowed", return_value=True
    ):
        rows = await sc._ig_comment_accounts(db)

    assert rows == [graph_first]


@pytest.mark.asyncio
async def test_ig_post_comments_scans_filters_and_collects_errors():
    acct = SimpleNamespace(id=uuid.uuid4(), username="cloudless.gr", access_token_enc="enc")
    now = datetime.now(UTC).isoformat()
    old = (datetime.now(UTC) - timedelta(hours=400)).isoformat()

    class FakeIG:
        async def list_recent_media(self, limit=10):
            return [
                {"id": "m-old", "timestamp": old},  # filtered by age
                {"id": "", "timestamp": now},  # filtered: no id
                {"id": "m-err", "timestamp": now},
                {"id": "m-ok", "timestamp": now, "permalink": "https://ig/p/m-ok"},
            ]

        async def list_comments(self, media_id, limit=50):
            if media_id == "m-err":
                raise RuntimeError("graph down")
            return {
                "data": [
                    {"id": "c-own", "username": "cloudless.gr", "text": "ours"},
                    {
                        "id": "c-1",
                        "username": "maria",
                        "text": "nice",
                        "timestamp": now,
                    },
                    {"id": "c-2", "username": "", "text": "anon"},
                ]
            }

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_ig_comment_accounts", one_account),
        mock.patch.object(sc, "_ig_client", return_value=FakeIG()),
    ):
        out = await sc.ig_post_comments(mock.AsyncMock(), max_age_h=168)

    assert out["media_scanned"] == 4
    assert [c["comment_id"] for c in out["comments"]] == ["c-1", "c-2"]
    assert out["comments"][0]["post_permalink"] == "https://ig/p/m-ok"
    assert out["comments"][1]["actor"] == "commenter"
    assert any("m-err" in e for e in out["errors"])


@pytest.mark.asyncio
async def test_ig_post_comments_media_list_failure_records_error():
    acct = SimpleNamespace(id=uuid.uuid4(), username="bad", access_token_enc="enc")

    class FailingIG:
        async def list_recent_media(self, limit=10):
            raise TimeoutError("slow")

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_ig_comment_accounts", one_account),
        mock.patch.object(sc, "_ig_client", return_value=FailingIG()),
    ):
        out = await sc.ig_post_comments(mock.AsyncMock())

    assert out["comments"] == []
    assert out["media_scanned"] == 0
    assert any("media list" in e for e in out["errors"])


@pytest.mark.asyncio
async def test_fb_page_accounts_requires_both_scopes_and_token():
    good = SimpleNamespace(
        access_token_enc="enc",
        scopes=["pages_read_engagement", "pages_manage_engagement"],
    )
    no_token = SimpleNamespace(
        access_token_enc=None,
        scopes=["pages_read_engagement", "pages_manage_engagement"],
    )
    no_scope = SimpleNamespace(access_token_enc="enc", scopes=["pages_read_engagement"])
    db = mock.AsyncMock()
    db.execute.return_value = _AllResult([good, no_token, no_scope])

    rows = await sc._fb_page_accounts(db)

    assert rows == [good]


@pytest.mark.asyncio
async def test_fb_post_comments_error_and_filter_paths():
    acct = SimpleNamespace(
        id=uuid.uuid4(), username="cloudless.gr", account_id="page-1", access_token_enc="enc"
    )
    now = datetime.now(UTC).isoformat()
    old = (datetime.now(UTC) - timedelta(hours=500)).isoformat()

    class FailingFacebook:
        def __init__(self, access_token, page_id):
            pass

        async def list_published_posts(self, limit=10):
            raise ConnectionError("dead")

    class OkFacebook:
        def __init__(self, access_token, page_id):
            pass

        async def list_published_posts(self, limit=10):
            return [
                {"id": "p-old", "created_time": old},  # age filtered
                {"id": "", "created_time": now},  # no id filtered
                {"id": "p-err", "created_time": now},
                {"id": "p-ok", "created_time": now},
            ]

        async def list_comments(self, post_id, limit=50):
            if post_id == "p-err":
                raise RuntimeError("comments boom")
            return [{"id": "c-1", "message": "hi", "from": {"id": "u1", "name": "Ana"}}]

    async def one_account(db):
        return [acct]

    with (
        mock.patch.object(sc, "_fb_page_accounts", one_account),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", FailingFacebook),
    ):
        out = await sc.fb_post_comments(mock.AsyncMock())
    assert out["comments"] == []
    assert any("posts list" in e for e in out["errors"])

    with (
        mock.patch.object(sc, "_fb_page_accounts", one_account),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", OkFacebook),
    ):
        out = await sc.fb_post_comments(mock.AsyncMock())

    assert out["posts_scanned"] == 4
    assert [c["comment_id"] for c in out["comments"]] == ["c-1"]
    assert any("comments p-err" in e for e in out["errors"])


# ── worker/tasks/social_community ─────────────────────────────────────────


def test_task_wrapper_drains_run_async():
    with mock.patch.object(task, "run_async", _closing_run_async(ret={"comments": 0})):
        assert task.moderate_social_community() == {"comments": 0}


@pytest.mark.asyncio
async def test_already_seen_true_and_false():
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(SimpleNamespace(id=1))
    assert await task._already_seen(db, uuid.uuid4(), "ig_community_comment", "c1") is True
    db.execute.return_value = _FirstResult(None)
    assert await task._already_seen(db, uuid.uuid4(), "ig_community_comment", "c1") is False


@pytest.mark.asyncio
async def test_seed_reply_missing_ids_and_existing_action():
    db = mock.AsyncMock()
    assert await task._seed_reply(db, uuid.uuid4(), "instagram", {"post_id": ""}, "lead") is False
    db.add.assert_not_called()

    db.execute.return_value = _FirstResult(SimpleNamespace(id=9))
    comment = {"post_id": "p", "comment_id": "c", "text": "x"}
    assert await task._seed_reply(db, uuid.uuid4(), "instagram", comment, "lead") is False
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_seed_reply_adds_candidate_and_action():
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(None)
    comment = {
        "post_id": "media-1",
        "comment_id": "comment-1",
        "actor": "maria",
        "text": "how much?",
        "social_account_id": str(uuid.uuid4()),
        "account_user": "cloudless.gr",
        "post_permalink": "https://ig/p/media-1",
    }

    with mock.patch(
        "app.services.comment_autoreply.already_processed",
        new=mock.AsyncMock(return_value=False),
    ):
        assert await task._seed_reply(db, uuid.uuid4(), "instagram", comment, "question") is True

    assert db.add.call_count == 2
    cand, action = db.add.call_args_list[0].args[0], db.add.call_args_list[1].args[0]
    assert cand.post_id == "media-1"
    assert cand.meta_data["source"] == "community_reply"
    assert action.status == "pending_human_gate"
    assert action.meta_data["reply_to_comment"] == "comment-1"
    assert action.meta_data["comment_bucket"] == "question"


@pytest.mark.asyncio
async def test_seed_reply_reuses_existing_candidate():
    db = mock.AsyncMock()
    cand = SimpleNamespace(post_id="media-1")
    db.execute.side_effect = [_FirstResult(None), _FirstResult(cand)]
    comment = {"post_id": "media-1", "comment_id": "c2", "text": "?", "actor": "a"}

    with mock.patch(
        "app.services.comment_autoreply.already_processed",
        new=mock.AsyncMock(return_value=False),
    ):
        assert await task._seed_reply(db, uuid.uuid4(), "facebook", comment, "lead") is True

    assert db.add.call_count == 1  # only the action, candidate already existed


@pytest.mark.asyncio
async def test_record_adds_analytics_event_with_uuid():
    db = mock.AsyncMock()
    acct = str(uuid.uuid4())
    team = uuid.uuid4()
    comment = {
        "comment_id": "c-1",
        "social_account_id": acct,
        "post_id": "p",
        "actor": "maria",
        "text": "hi",
    }
    await task._record(db, team, comment, "instagram", "ig_community_comment", "question", "reply_autoreply_lane")
    ev = db.add.call_args.args[0]
    assert ev.team_id == team
    assert ev.social_account_id == uuid.UUID(acct)
    assert ev.platform_event_id == "c-1"
    assert ev.meta_data["action"] == "reply_autoreply_lane"

    db.reset_mock()
    comment["social_account_id"] = None
    await task._record(db, team, comment, "facebook", "fb_community_comment", "other", "journal")
    assert db.add.call_args.args[0].social_account_id is None


def _stats():
    return {
        "dedup": 0,
        "spam": 0,
        "hidden": 0,
        "hide_dry_run": 0,
        "leads": 0,
        "questions": 0,
        "reply_seeded": 0,
        "errors": [],
    }


@pytest.mark.asyncio
async def test_moderate_no_team_id_returns_early():
    stats, alerts, db = _stats(), [], mock.AsyncMock()
    comment = {"comment_id": "c", "text": "x"}  # no social_account_id
    await task._moderate(db, "instagram", [comment], stats, alerts)
    db.execute.assert_not_called()
    assert not alerts

    # Account row resolves to nothing → still no team
    db.execute.return_value = _FirstResult(None)
    comment["social_account_id"] = str(uuid.uuid4())
    await task._moderate(db, "instagram", [comment], stats, alerts)
    assert not alerts


@pytest.mark.asyncio
async def test_moderate_dedupes_seen_comments():
    stats, alerts = _stats(), []
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=uuid.uuid4()))
    comment = {"comment_id": "c1", "text": "x", "social_account_id": str(uuid.uuid4())}

    with mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=True)):
        await task._moderate(db, "instagram", [comment], stats, alerts)

    assert stats["dedup"] == 1
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_moderate_spam_hide_disabled_alerts():
    stats, alerts = _stats(), []
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=uuid.uuid4()))
    comment = {
        "comment_id": "c1",
        "text": "buy followers cheap spam",
        "actor": "bot",
        "social_account_id": str(uuid.uuid4()),
    }

    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=mock.AsyncMock()),
        mock.patch.object(task, "IG_HIDE", False),
    ):
        await task._moderate(db, "instagram", [comment], stats, alerts)

    assert stats["spam"] == 1 and stats["hide_dry_run"] == 1
    assert any("hide disabled" in a for a in alerts)


@pytest.mark.asyncio
async def test_moderate_spam_hide_enabled_ig_and_failure():
    team = uuid.uuid4()
    acc = SimpleNamespace(
        team_id=team,
        id=uuid.uuid4(),
        access_token_enc="enc",
        account_id="ig1",
        meta_data={},
    )
    comment = {
        "comment_id": "c1",
        "text": "spam",
        "actor": "bot",
        "social_account_id": str(acc.id),
    }
    client = SimpleNamespace(hide_comment=mock.AsyncMock(return_value={"ok": True}))
    record = mock.AsyncMock()

    stats, alerts = _stats(), []
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(acc)
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=record),
        mock.patch.object(task, "IG_HIDE", True),
        mock.patch.object(sc, "_ig_client", return_value=client),
    ):
        await task._moderate(db, "instagram", [comment], stats, alerts)

    assert stats["hidden"] == 1
    client.hide_comment.assert_awaited_once_with("c1", hide=True)
    assert record.await_args.args[6] == "hidden"

    # Failure path → hide_failed + error recorded
    stats, alerts = _stats(), []
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(acc)
    client.hide_comment = mock.AsyncMock(side_effect=RuntimeError("graph"))
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=record),
        mock.patch.object(task, "IG_HIDE", True),
        mock.patch.object(sc, "_ig_client", return_value=client),
    ):
        await task._moderate(db, "instagram", [comment], stats, alerts)

    assert stats["hidden"] == 0
    assert record.await_args.args[6] == "hide_failed"
    assert any("hide c1" in e for e in stats["errors"])


@pytest.mark.asyncio
async def test_moderate_spam_hide_enabled_fb():
    team = uuid.uuid4()
    acc = SimpleNamespace(
        team_id=team, id=uuid.uuid4(), access_token_enc="enc", account_id="page-1"
    )
    comment = {
        "comment_id": "c9",
        "text": "spam",
        "actor": "bot",
        "social_account_id": str(acc.id),
    }
    fake_client = SimpleNamespace(hide_comment=mock.AsyncMock(return_value={"ok": True}))
    record = mock.AsyncMock()
    stats, alerts = _stats(), []
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(acc)

    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="spam"),
        mock.patch.object(task, "_record", new=record),
        mock.patch.object(task, "FB_HIDE", True),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", return_value=fake_client),
    ):
        await task._moderate(db, "facebook", [comment], stats, alerts)

    assert stats["hidden"] == 1
    fake_client.hide_comment.assert_awaited_once_with("c9")
    assert record.await_args.args[4] == "fb_community_comment"


@pytest.mark.asyncio
async def test_moderate_seed_replies_opt_in():
    team = uuid.uuid4()
    stats, alerts = _stats(), []
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(SimpleNamespace(team_id=team))
    comment = {
        "comment_id": "c1",
        "text": "how much?",
        "actor": "maria",
        "social_account_id": str(uuid.uuid4()),
    }
    seed = mock.AsyncMock(return_value=True)
    record = mock.AsyncMock()

    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="lead"),
        mock.patch.object(task, "_record", new=record),
        mock.patch.object(task, "_seed_reply", new=seed),
        mock.patch.object(task, "SEED_REPLIES", True),
    ):
        await task._moderate(db, "facebook", [comment], stats, alerts)

    assert stats["leads"] == 1 and stats["reply_seeded"] == 1
    assert record.await_args.args[6] == "reply_seeded"

    # seed deduped → reply_deduped action
    stats, alerts = _stats(), []
    seed.return_value = False
    with (
        mock.patch.object(task, "_already_seen", new=mock.AsyncMock(return_value=False)),
        mock.patch.object(task, "classify_comment", return_value="lead"),
        mock.patch.object(task, "_record", new=record),
        mock.patch.object(task, "_seed_reply", new=seed),
        mock.patch.object(task, "SEED_REPLIES", True),
    ):
        await task._moderate(db, "facebook", [comment], stats, alerts)
    assert record.await_args.args[6] == "reply_deduped"


@pytest.mark.asyncio
async def test_run_scans_moderates_commits_and_alerts():
    db = mock.AsyncMock()
    ig_res = {"comments": [{"comment_id": "c1"}], "errors": ["ig-e"]}
    fb_res = {"comments": [], "errors": []}
    alert = mock.AsyncMock()

    with (
        mock.patch.object(task, "task_session", lambda: _Sess(db)),
        mock.patch.object(
            sc, "ig_post_comments", new=mock.AsyncMock(return_value=ig_res)
        ),
        mock.patch.object(
            sc, "fb_post_comments", new=mock.AsyncMock(return_value=fb_res)
        ),
        mock.patch.object(
            task, "_moderate", new=mock.AsyncMock(side_effect=lambda db, p, c, s, a: a.append(f"{p} alert"))
        ),
        mock.patch("app.services.slack_notifications.send_telegram_alert", new=alert),
    ):
        stats = await task._run()

    assert stats["comments"] == 1
    assert stats["ig"]["comments"] == 1 and stats["ig"]["errors"] == ["ig-e"]
    db.commit.assert_awaited()
    alert.assert_awaited_once()
    assert "Meta community" in alert.await_args.args[1]


# ── fb_actor._api_comment_reply ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_fb_act_routes_comment_reply_to_api_lane():
    action = SimpleNamespace(
        action="comment",
        meta_data={"reply_to_comment": "c1"},
        comment_draft="hi",
    )
    reply = mock.AsyncMock(return_value={"ok": True})
    with mock.patch.object(fb_actor, "_api_comment_reply", reply):
        assert await fb_actor.act(action, mock.AsyncMock()) == {"ok": True}
    reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_fb_api_comment_reply_missing_reply_to():
    action = SimpleNamespace(meta_data={}, comment_draft="x")
    out = await fb_actor._api_comment_reply(action, mock.AsyncMock())
    assert out["skip"] is True and "missing reply_to_comment" in out["error"]


@pytest.mark.asyncio
async def test_fb_api_comment_reply_no_page_account():
    action = SimpleNamespace(
        meta_data={"reply_to_comment": "c1", "social_account_id": "not-a-uuid"},
        comment_draft="x",
    )
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(None)  # fallback page lookup → nothing
    out = await fb_actor._api_comment_reply(action, db)
    assert out == {"error": "no-fb-page-account", "skip": True}

    acc_no_token = SimpleNamespace(access_token_enc=None)
    db.execute.return_value = _FirstResult(acc_no_token)
    out = await fb_actor._api_comment_reply(action, db)
    assert out == {"error": "no-fb-page-account", "skip": True}


@pytest.mark.asyncio
async def test_fb_api_comment_reply_success_and_refusal():
    acc = SimpleNamespace(id=uuid.uuid4(), access_token_enc="enc", account_id="page-1")
    action = SimpleNamespace(
        meta_data={"reply_to_comment": "c1", "social_account_id": str(acc.id)},
        comment_draft="thanks!",
    )
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(acc)
    fake_client = SimpleNamespace(
        reply_to_comment=mock.AsyncMock(return_value={"id": "r-1"})
    )

    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", return_value=fake_client),
    ):
        out = await fb_actor._api_comment_reply(action, db)
    assert out == {"ok": True, "resp": {"via": "graph-reply", "reply_id": "r-1"}}
    fake_client.reply_to_comment.assert_awaited_once_with("c1", "thanks!")

    fake_client.reply_to_comment = mock.AsyncMock(side_effect=RuntimeError("no scope"))
    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", return_value=fake_client),
    ):
        out = await fb_actor._api_comment_reply(action, db)
    assert out["skip"] is True and "api_refused" in out["error"]


@pytest.mark.asyncio
async def test_fb_api_comment_reply_bad_uuid_falls_back_to_page_lookup():
    page = SimpleNamespace(id=uuid.uuid4(), access_token_enc="enc", account_id="page-9")
    action = SimpleNamespace(
        meta_data={"reply_to_comment": "c1", "social_account_id": "garbage"},
        comment_draft="x",
    )
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(page)  # uuid parse fails → page lookup
    fake_client = SimpleNamespace(reply_to_comment=mock.AsyncMock(return_value={"id": "r"}))
    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.facebook_api.FacebookAPIClient", return_value=fake_client),
    ):
        out = await fb_actor._api_comment_reply(action, db)
    assert out["ok"] is True


# ── ig_actor._api_comment_reply / _resolve_graph_media_id ────────────────


@pytest.mark.asyncio
async def test_ig_act_comment_branch_skip_and_route():
    action = SimpleNamespace(action="comment", meta_data={}, comment_draft="x")
    out = await ig_actor.act(action, mock.AsyncMock())
    assert out == {"error": "ig: comment not auto-acted", "skip": True}

    action.meta_data = {"reply_to_comment": "c1"}
    reply = mock.AsyncMock(return_value={"ok": True})
    with mock.patch.object(ig_actor, "_api_comment_reply", reply):
        assert await ig_actor.act(action, mock.AsyncMock()) == {"ok": True}
    reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_ig_api_comment_reply_missing_reply_to():
    action = SimpleNamespace(meta_data=None, comment_draft="x")
    out = await ig_actor._api_comment_reply(action, mock.AsyncMock())
    assert out["skip"] is True and "missing reply_to_comment" in out["error"]


@pytest.mark.asyncio
async def test_ig_api_comment_reply_no_lane():
    action = SimpleNamespace(
        meta_data={"reply_to_comment": "c1", "social_account_id": "bad-uuid"},
        comment_draft="x",
    )
    with mock.patch.object(
        ig_actor, "_fb_lane_client", new=mock.AsyncMock(return_value=(None, None))
    ):
        out = await ig_actor._api_comment_reply(action, mock.AsyncMock())
    assert out == {"error": "no-ig-api-lane", "skip": True}


@pytest.mark.asyncio
async def test_ig_api_comment_reply_success_biz_and_fb_lane():
    # Direct account pin with business_login lane
    acc = SimpleNamespace(
        id=uuid.uuid4(),
        access_token_enc="enc",
        account_id="ig-1",
        meta_data={"login_type": "business_login"},
    )
    action = SimpleNamespace(
        meta_data={"reply_to_comment": "c1", "social_account_id": str(acc.id)},
        comment_draft="on it",
    )
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(acc)
    captured = {}

    class FakeIGClient:
        def __init__(self, access_token, ig_user_id, use_business_login_api):
            captured["biz"] = use_business_login_api

        async def reply_to_comment(self, cid, msg):
            return {"id": "r-ig"}

    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.instagram_api.InstagramAPIClient", FakeIGClient),
    ):
        out = await ig_actor._api_comment_reply(action, db)
    assert out == {"ok": True, "resp": {"via": "graph-reply", "reply_id": "r-ig"}}
    assert captured["biz"] is True

    # Fallback lane: account id lookup fails → _fb_lane_client supplies acc
    fb_acc = SimpleNamespace(
        id=uuid.uuid4(), access_token_enc="enc", account_id="ig-2", meta_data={}
    )
    action.meta_data = {"reply_to_comment": "c2", "social_account_id": "bad"}
    with (
        mock.patch.object(
            ig_actor, "_fb_lane_client", new=mock.AsyncMock(return_value=(fb_acc, None))
        ),
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.instagram_api.InstagramAPIClient", FakeIGClient),
    ):
        out = await ig_actor._api_comment_reply(action, db)
    assert out["ok"] is True and captured["biz"] is False

    # Refusal → api_refused skip
    class RefusingClient:
        def __init__(self, *a, **k):
            pass

        async def reply_to_comment(self, cid, msg):
            raise RuntimeError("OAuthException 10")

    action.meta_data = {"reply_to_comment": "c3", "social_account_id": str(acc.id)}
    db.execute.return_value = _FirstResult(acc)
    with (
        mock.patch("app.core.security.decrypt_token", return_value="plain"),
        mock.patch("app.services.instagram_api.InstagramAPIClient", RefusingClient),
    ):
        out = await ig_actor._api_comment_reply(action, db)
    assert out["skip"] is True and "api_refused" in out["error"]


@pytest.mark.asyncio
async def test_resolve_graph_media_id_skips_non_digit_and_matches():
    client = SimpleNamespace(
        business_discovery=mock.AsyncMock(
            return_value={
                "business_discovery": {
                    "media": {
                        "data": [
                            {"permalink": "https://instagram.com/p/ABC123/", "id": "notanum"},
                            {"permalink": "https://instagram.com/p/ABC123/", "id": "98765"},
                        ]
                    }
                }
            }
        )
    )
    action = SimpleNamespace(
        target_post_id="https://www.instagram.com/p/ABC123/",
        target_author="maria",
        meta_data={},
    )
    mid = await ig_actor._resolve_graph_media_id(client, action)
    assert mid == "98765"
    assert action.meta_data["graph_media_id"] == "98765"

    # Cached short-circuit
    action.meta_data = {"graph_media_id": "555"}
    assert await ig_actor._resolve_graph_media_id(client, action) == "555"

    # Non-digit-only media → None
    client.business_discovery = mock.AsyncMock(
        return_value={
            "business_discovery": {
                "media": {"data": [{"permalink": "https://instagram.com/p/ABC123/", "id": "x"}]}
            }
        }
    )
    action.meta_data = {}
    assert await ig_actor._resolve_graph_media_id(client, action) is None

    # Discovery error → None
    client.business_discovery = mock.AsyncMock(side_effect=RuntimeError("down"))
    assert await ig_actor._resolve_graph_media_id(client, action) is None


# ── facebook_api new comment methods ─────────────────────────────────────


@pytest.mark.asyncio
async def test_list_published_posts_and_comments_and_hide():
    client = fbapi.FacebookAPIClient(access_token="tok", page_id="123")
    fake = _Client(
        _Resp(200, {"data": [{"id": "p1", "message": "m"}]}),
        _Resp(200, {"data": [{"id": "c1", "message": "hi", "from": {"id": "u"}}]}),
        _Resp(200, {"success": True}),
        _Resp(200, {"success": True}),
    )
    with mock.patch("app.services.facebook_api.httpx.AsyncClient", return_value=fake):
        posts = await client.list_published_posts(limit=5)
        comments = await client.list_comments("123_456", limit=20)
        await client.hide_comment("789")
        await client.hide_comment("789", hide=False)

    assert posts == [{"id": "p1", "message": "m"}]
    assert comments[0]["id"] == "c1"
    assert "published_posts" in fake.calls[0]["url"]
    assert "toplevel" in fake.calls[1]["params"]["filter"]
    assert fake.calls[2]["data"]["is_hidden"] == "true"
    assert fake.calls[3]["data"]["is_hidden"] == "false"


@pytest.mark.asyncio
async def test_upload_cover_photo_missing_id_raises():
    client = fbapi.FacebookAPIClient(access_token="tok", page_id="123")
    fake = _Client(_Resp(200, {"noid": True}))
    with (
        mock.patch("app.services.facebook_api.httpx.AsyncClient", return_value=fake),
        pytest.raises(fbapi.FacebookAPIError),
    ):
        await client.upload_cover_photo(b"png-bytes")


# ── comment_autoreply line-425 account-skip branch ────────────────────────


@pytest.mark.asyncio
async def test_fetch_instagram_comments_skips_disallowed_accounts():
    blocked = SimpleNamespace(
        username="personal_ig",
        account_id="ig-1",
        access_token_enc=b"x",
        meta_data={},
    )
    db = mock.AsyncMock()
    db.execute.return_value = _AllResult([blocked])

    with mock.patch(
        "app.services.comment_autoreply.ig_account_allowed", return_value=False
    ):
        out = await comment_autoreply.fetch_instagram_comments(db, uuid.uuid4())

    assert out == []


@pytest.mark.asyncio
async def test_ig_act_non_like_repost_action_skips():
    action = SimpleNamespace(action="follow", meta_data={})
    out = await ig_actor.act(action, mock.AsyncMock())
    assert out == {"error": "ig: follow not auto-acted", "skip": True}
