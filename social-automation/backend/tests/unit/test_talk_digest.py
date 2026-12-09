"""Unit tests for the Talk datalake digest renderer (pure-function core)."""

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.talk_digest import (
    collect_digest_data,
    post_talk_digest,
    render_digest,
    run_talk_digest_for_all_teams,
)

NOW = datetime(2026, 12, 9, 7, 45, tzinfo=UTC)


def test_render_full_digest():
    data = {
        "follower_deltas": [
            {"platform": "linkedin", "followers": 1200, "delta7d": 35},
            {"platform": "twitter", "followers": 800, "delta7d": -4},
        ],
        "engagement_24h": {"linkedin": {"like": 5, "comment": 2}, "instagram": {"like": 7}},
        "published_24h": 3,
        "published_7d": 18,
        "queue_depth": 12,
        "failures_24h": [{"platform": "twitter", "action": "like", "count": 9}],
    }
    out = render_digest(data, now=NOW)
    assert "2026-12-09" in out
    assert "linkedin 1200 (+35 7d)" in out
    assert "twitter 800 (-4 7d)" in out
    assert "Engagement acts 24h: 14" in out
    assert "Published: 3 posts 24h · 18 posts 7d" in out
    assert "queue depth: 12" in out.lower() or "Queue depth: 12" in out
    assert "twitter like: 9 failed" in out
    assert "social.cloudless.gr/analytics" in out


def test_render_empty_sections_omitted():
    out = render_digest({}, now=NOW)
    assert "2026-12-09" in out
    assert "Followers:" not in out
    assert "Published:" not in out
    assert "Anomalies 24h: none" in out


def test_render_no_failures():
    out = render_digest({"failures_24h": []}, now=NOW)
    assert "Anomalies 24h: none" in out
    assert "drill down" not in out


def test_render_failure_cap_at_five():
    data = {
        "failures_24h": [
            {"platform": f"p{i}", "action": "like", "count": 100 - i} for i in range(8)
        ]
    }
    out = render_digest(data, now=NOW)
    anomaly_lines = [line for line in out.splitlines() if line.startswith("- ")]
    assert len(anomaly_lines) == 5
    # sorted by count desc — p0 (100) first
    assert anomaly_lines[0].startswith("- p0")


# --- async collector coverage (diff-coverage gate) -------------------------


def _result(rows=None, scalar=None):
    r = MagicMock()
    r.all.return_value = rows or []
    r.scalar.return_value = scalar
    scalars = MagicMock()
    scalars.all.return_value = rows or []
    r.scalars.return_value = scalars
    return r


def _fake_db():
    db = MagicMock()

    async def execute(stmt, params=None):
        sql = str(stmt)
        if "follower_snapshots" in sql:
            return _result(rows=[("linkedin", 1200, 35), ("twitter", 800, -4)])
        if "engagement_actions" in sql and "acted" in sql:
            return _result(rows=[("linkedin", "like", 5), ("instagram", "like", 7)])
        if "engagement_actions" in sql and "failed" in sql:
            return _result(rows=[("twitter", "like", 9)])
        if "FROM posts" in sql:
            return _result(scalar=3)
        if "publish_queue" in sql:
            return _result(scalar=12)
        return _result()

    db.execute = AsyncMock(side_effect=execute)
    return db


@pytest.mark.asyncio
async def test_collect_digest_data_populates_sections():
    data = await collect_digest_data(_fake_db(), uuid.uuid4())
    assert data["follower_deltas"][0]["platform"] in ("linkedin", "twitter")
    assert data["engagement_24h"]["linkedin"]["like"] == 5
    assert data["failures_24h"][0]["count"] == 9
    assert data["published_24h"] == 3
    assert data["queue_depth"] == 12


@pytest.mark.asyncio
async def test_collect_digest_data_section_faults_omitted():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=RuntimeError("db down"))
    data = await collect_digest_data(db, uuid.uuid4())
    assert data == {}


@pytest.mark.asyncio
async def test_post_talk_digest_disabled():
    with patch("app.services.nextcloud_talk.talk_enabled", return_value=False):
        out = await post_talk_digest(_fake_db(), uuid.uuid4())
    assert out["posted"] is False
    assert out["reason"] == "talk disabled"


@pytest.mark.asyncio
async def test_post_talk_digest_posts_when_enabled():
    with (
        patch("app.services.nextcloud_talk.talk_enabled", return_value=True),
        patch("app.services.nextcloud_talk.post_to_room", new=AsyncMock(return_value=True)) as post,
        patch("app.core.config.get_settings") as gs,
    ):
        gs.return_value.NEXTCLOUD_TALK_ROOM = "ops-room"
        out = await post_talk_digest(_fake_db(), uuid.uuid4())
    assert out["posted"] is True
    assert post.await_count == 1
    assert "sections" in out


@pytest.mark.asyncio
async def test_post_talk_digest_no_room():
    with (
        patch("app.services.nextcloud_talk.talk_enabled", return_value=True),
        patch("app.core.config.get_settings") as gs,
    ):
        gs.return_value.NEXTCLOUD_TALK_ROOM = ""
        out = await post_talk_digest(_fake_db(), uuid.uuid4())
    assert out["posted"] is False
    assert "no ops room" in out["reason"]


@pytest.mark.asyncio
async def test_run_for_all_teams_fans_out_and_tolerates_team_failure():
    team_a, team_b = uuid.uuid4(), uuid.uuid4()
    db = _fake_db()

    # First execute call is the Team select — hijack via scalars.
    real_execute = db.execute

    async def execute(stmt, params=None):
        sql = str(stmt)
        is_select = "SELECT" in sql.upper()
        is_data_query = any(k in sql for k in ("follower", "engagement", "posts", "publish_queue"))
        if "team" not in (params or {}) and is_select and not is_data_query:
            return _result(rows=[team_a, team_b])
        return await real_execute(stmt, params)

    db.execute = AsyncMock(side_effect=execute)

    with patch(
        "app.services.talk_digest.post_talk_digest",
        new=AsyncMock(side_effect=[{"posted": True}, RuntimeError("boom")]),
    ):
        results = await run_talk_digest_for_all_teams(db)
    assert len(results) == 2
    assert results[0]["posted"] is True
    assert results[1]["posted"] is False
    assert "error" in results[1]
def test_send_talk_datalake_digest_task_wrapper(monkeypatch):
    import asyncio

    import app.services.talk_digest as SVC
    import app.worker.tasks.talk_digest as TD

    class _FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    async def _fake_run_all(db):
        return [{"posted": True}, {"posted": False}, {}]

    monkeypatch.setattr(TD, "run_async", lambda c: asyncio.run(c))
    monkeypatch.setattr(TD, "task_session", lambda: _FakeSession())
    monkeypatch.setattr(SVC, "run_talk_digest_for_all_teams", _fake_run_all)

    out = TD.send_talk_datalake_digest()
    assert out == {"teams": 3, "posted": 1, "results": [{"posted": True}, {"posted": False}, {}]}
