"""Unit tests for the Talk anomaly alerter pure cores."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.talk_anomaly_alerter import (
    _signature,
    detect_anomalies,
    render_alert,
    run_anomaly_alert_check,
)


def test_render_engagement_spike():
    out = render_alert(
        {
            "kind": "engagement_failure_spike",
            "platform": "linkedin",
            "action": "like",
            "last_hour": 14,
            "baseline_hourly": 0.6,
        }
    )
    assert "linkedin like failures spiking" in out
    assert "last hour: 14 failed" in out
    assert "baseline: 0.6/hour" in out
    assert "social.cloudless.gr/analytics?platform=linkedin" in out


def test_render_publish_burst():
    out = render_alert({"kind": "publish_failure_burst", "last_hour": 5})
    assert "publish failures spiking" in out
    assert "last hour: 5 posts failed" in out
    assert "/posts?status=failed" in out


def test_render_unknown_kind_falls_back():
    assert render_alert({"kind": "mystery"}) == "Anomaly: mystery"


def test_signature_stable_and_kind_scoped():
    a = {"kind": "engagement_failure_spike", "platform": "linkedin", "action": "like"}
    b = {"kind": "engagement_failure_spike", "platform": "linkedin", "action": "like"}
    c = {"kind": "publish_failure_burst"}
    assert _signature(a) == _signature(b)
    assert _signature(a) != _signature(c)
    assert len(_signature(a)) == 16


# --- async boundary coverage (diff-coverage gate) --------------------------


def _result(rows=None, scalar=None):
    r = MagicMock()
    r.all.return_value = rows or []
    r.scalar.return_value = scalar
    return r


def _spike_db():
    db = MagicMock()

    async def execute(stmt, params=None):
        sql = str(stmt)
        if "engagement_actions" in sql:
            # linkedin like: 14 in last hour, ~0 baseline -> spike
            return _result(rows=[("linkedin", "like", 14, 2), ("twitter", "like", 1, 30)])
        if "FROM posts" in sql:
            return _result(scalar=5)
        return _result()

    db.execute = AsyncMock(side_effect=execute)
    return db


@pytest.mark.asyncio
async def test_detect_spikes_and_bursts():
    out = await detect_anomalies(_spike_db())
    kinds = sorted(a["kind"] for a in out)
    assert kinds == ["engagement_failure_spike", "publish_failure_burst"]
    spike = next(a for a in out if a["kind"] == "engagement_failure_spike")
    assert spike["platform"] == "linkedin"
    assert spike["last_hour"] == 14
    # twitter: 1 last hour but high baseline — correctly NOT flagged
    assert not any(a.get("platform") == "twitter" for a in out)


@pytest.mark.asyncio
async def test_detect_fault_tolerant():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=RuntimeError("db down"))
    assert await detect_anomalies(db) == []


@pytest.mark.asyncio
async def test_detect_below_floor_no_alerts():
    db = MagicMock()

    async def execute(stmt, params=None):
        sql = str(stmt)
        if "engagement_actions" in sql:
            return _result(rows=[("linkedin", "like", 2, 0)])  # below floor 5
        if "FROM posts" in sql:
            return _result(scalar=1)  # below floor 3
        return _result()

    db.execute = AsyncMock(side_effect=execute)
    assert await detect_anomalies(db) == []


@pytest.mark.asyncio
async def test_run_check_talk_disabled():
    with patch("app.services.nextcloud_talk.talk_enabled", return_value=False):
        out = await run_anomaly_alert_check(_spike_db())
    assert out == {"posted": 0, "reason": "talk disabled"}


@pytest.mark.asyncio
async def test_run_check_posts_fresh_and_skips_dupes():
    with (
        patch("app.services.nextcloud_talk.talk_enabled", return_value=True),
        patch("app.services.nextcloud_talk.post_to_talk", new=AsyncMock(return_value=True)) as post,
        patch("app.services.talk_anomaly_alerter._dedup_check_and_mark", new=AsyncMock(side_effect=[True, False])),
    ):
        out = await run_anomaly_alert_check(_spike_db())
    assert out["posted"] == 1
    assert out["skipped_dedup"] == 1
    assert out["detected"] == 2
    body = post.await_args_list[0].args[0]
    assert "linkedin like failures spiking" in body
    assert "last hour: 14 failed" in body


@pytest.mark.asyncio
async def test_run_check_post_failure_never_raises():
    with (
        patch("app.services.nextcloud_talk.talk_enabled", return_value=True),
        patch("app.services.nextcloud_talk.post_to_talk", new=AsyncMock(side_effect=RuntimeError("talk down"))),
        patch("app.services.talk_anomaly_alerter._dedup_check_and_mark", new=AsyncMock(return_value=True)),
    ):
        out = await run_anomaly_alert_check(_spike_db())
    assert out["posted"] == 0
    assert out["detected"] == 2


@pytest.mark.asyncio
async def test_dedup_fails_open_without_redis():
    from app.services.talk_anomaly_alerter import _dedup_check_and_mark

    with patch("app.core.config.get_settings", side_effect=RuntimeError("no settings")):
        assert await _dedup_check_and_mark("sig") is True


@pytest.mark.asyncio
async def test_dedup_redis_marks_and_blocks_repeat():
    import redis.asyncio as aioredis

    from app.services.talk_anomaly_alerter import _dedup_check_and_mark

    store = {}
    closed = []

    class _Redis:
        async def get(self, key):
            return store.get(key)

        async def set(self, key, value, ex=None):
            store[key] = value

        async def aclose(self):
            closed.append(True)

    with (
        patch.object(aioredis, "from_url", return_value=_Redis()),
        patch(
            "app.core.config.get_settings",
            return_value=SimpleNamespace(REDIS_URL="redis://fake"),
        ),
    ):
        assert await _dedup_check_and_mark("sig-a") is True
        assert await _dedup_check_and_mark("sig-a") is False
    assert closed == [True, True]


def test_run_talk_anomaly_alerts_task_wrapper(monkeypatch):
    import asyncio

    import app.services.talk_anomaly_alerter as SVC
    import app.worker.tasks.talk_anomaly_alerter as TD

    class _FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    async def _fake_check(db):
        return {"posted": 2, "skipped_dedup": 1, "detected": 3}

    monkeypatch.setattr(TD, "run_async", lambda c: asyncio.run(c))
    monkeypatch.setattr(TD, "task_session", lambda: _FakeSession())
    monkeypatch.setattr(SVC, "run_anomaly_alert_check", _fake_check)

    out = TD.run_talk_anomaly_alerts()
    assert out == {"posted": 2, "skipped_dedup": 1, "detected": 3}
