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
    db = mock.AsyncMock()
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
    db = mock.AsyncMock()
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
    db = mock.AsyncMock()
    db.execute.return_value = _FirstResult(None)
    comment = {"post_id": "media-1", "comment_id": "comment-1", "text": "question", "social_account_id": str(uuid.uuid4())}

    with mock.patch("app.services.comment_autoreply.already_processed", new=mock.AsyncMock(return_value=True)):
        seeded = await task._seed_reply(db, uuid.uuid4(), "instagram", comment, "question")

    assert seeded is False
    db.add.assert_not_called()
