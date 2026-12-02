"""Coverage for the read-only funnel-brain post-sweep proof watcher."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.models.funnel_state import FunnelDecisionStatus


class _Ctx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *args):
        return False


class _CountDB:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, *_args, **_kwargs):
        return SimpleNamespace(all=lambda: self.rows)


def test_proof_counts_ok_and_status_normalization():
    from app.worker.tasks import funnel_brain_proof as T

    rows = [(FunnelDecisionStatus.proposed, 2), ("done", 1)]
    out = asyncio.run(T._proof_counts(_CountDB(rows), SimpleNamespace(isoformat=lambda: "2026-12-03")))
    assert out["verdict"] == "ok"
    assert out["total"] == 3
    assert out["proposed"] == 2
    assert out["done"] == 1
    assert out["by_status"] == {"proposed": 2, "done": 1}


def test_proof_counts_missing_and_all_failed():
    from app.worker.tasks import funnel_brain_proof as T

    day = SimpleNamespace(isoformat=lambda: "2026-12-03")
    missing = asyncio.run(T._proof_counts(_CountDB([]), day))
    assert missing["verdict"] == "missing"
    failed = asyncio.run(T._proof_counts(_CountDB([("failed", 2)]), day))
    assert failed["verdict"] == "failed"


def test_run_ok_does_not_alert(monkeypatch):
    from app.worker.tasks import funnel_brain_proof as T

    db = _CountDB([("proposed", 1)])
    artifact = AsyncMock()
    alert = AsyncMock(return_value=True)
    monkeypatch.setattr(T, "task_session", lambda: _Ctx(db))
    monkeypatch.setattr(T, "_write_artifact", artifact)
    monkeypatch.setattr(T, "_alert_missing", alert)

    out = asyncio.run(T._run())
    assert out["verdict"] == "ok"
    assert out["alerted"] is False
    artifact.assert_awaited_once()
    alert.assert_not_awaited()


def test_run_missing_alerts(monkeypatch):
    from app.worker.tasks import funnel_brain_proof as T

    db = _CountDB([])
    monkeypatch.setattr(T, "task_session", lambda: _Ctx(db))
    monkeypatch.setattr(T, "_write_artifact", AsyncMock())
    alert = AsyncMock(return_value=True)
    monkeypatch.setattr(T, "_alert_missing", alert)

    out = asyncio.run(T._run())
    assert out["verdict"] == "missing"
    assert out["alerted"] is True
    alert.assert_awaited_once()


class _ArtifactDB:
    def __init__(self, team=None, *, boom=False):
        self.team = team
        self.boom = boom
        self.added = []
        self.committed = False

    async def execute(self, *_args, **_kwargs):
        if self.boom:
            raise RuntimeError("db down")
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: self.team))

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.committed = True


def test_write_artifact_success():
    from app.worker.tasks import funnel_brain_proof as T

    result = {
        "date": "2026-12-03",
        "verdict": "ok",
        "total": 2,
        "failed": 0,
        "proposed": 1,
        "done": 1,
        "dispatched": 0,
        "by_status": {"proposed": 1, "done": 1},
    }
    db = _ArtifactDB(team=SimpleNamespace(id="team-1"))
    asyncio.run(T._write_artifact(db, result))
    assert db.committed is True
    assert len(db.added) == 1
    row = db.added[0]
    assert row.action == "funnel-brain-proof-watch"
    assert row.resource_type == "sweep"
    assert row.meta["total"] == 2


def test_write_artifact_team_none_and_failure_swallowed():
    from app.worker.tasks import funnel_brain_proof as T

    result = {"date": "d", "verdict": "missing", "total": 0, "failed": 0, "proposed": 0, "done": 0, "dispatched": 0, "by_status": {}}
    empty = _ArtifactDB(team=None)
    asyncio.run(T._write_artifact(empty, result))
    assert empty.committed is True
    assert empty.added == []

    broken = _ArtifactDB(team=SimpleNamespace(id="team-1"), boom=True)
    asyncio.run(T._write_artifact(broken, result))
    assert broken.committed is False


def test_alert_missing_success_and_failure(monkeypatch):
    import app.services.slack_notifications as SN
    from app.worker.tasks import funnel_brain_proof as T

    result = {"date": "2026-12-03", "verdict": "missing", "total": 0, "failed": 0}
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(SN, "send_telegram_alert", send)
    assert asyncio.run(T._alert_missing(result)) is True
    assert send.await_args.args[0] == "ops"
    assert "read-only" in send.await_args.args[1]
    assert "did not rerun" in send.await_args.args[1]

    monkeypatch.setattr(SN, "send_telegram_alert", AsyncMock(side_effect=RuntimeError("telegram down")))
    assert asyncio.run(T._alert_missing(result)) is False


def test_task_wrapper(monkeypatch):
    from app.worker.tasks import funnel_brain_proof as T

    monkeypatch.setattr(T, "run_async", lambda c: (c.close(), {"ok": 1})[1])
    assert T.run_funnel_brain_proof_watch.run() == {"ok": 1}
