"""Worker-task coverage for the funnel brain sweep + projection refresh.

The service layer (funnel_brain.run_for_team, funnel_state.rebuild) has its
own suites; here we prove the Celery shells wire teams → run_for_team and
keep the projection refresh failure-isolated.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock


class _Ctx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


class _TeamDB:
    """execute(select(Team)) → scalars().all() → teams; commit() recorded."""

    def __init__(self, teams):
        self._teams = teams
        self.committed = False

    async def execute(self, *a, **k):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self._teams))

    async def commit(self):
        self.committed = True


# ── funnel_brain task ─────────────────────────────────────────────────────


def test_funnel_brain_task_runs_per_team(monkeypatch):
    from app.worker.tasks import funnel_brain as T

    teams = [SimpleNamespace(id="t1"), SimpleNamespace(id="t2")]
    db = _TeamDB(teams)
    seen = []

    async def _per_team(db_arg, team):
        seen.append(team.id)
        return {"team_id": team.id, "status": "ok"}

    monkeypatch.setattr(T, "task_session", lambda: _Ctx(db))
    monkeypatch.setattr(T, "run_for_team", _per_team)
    monkeypatch.setattr(T, "run_async", lambda c: asyncio.run(c))

    out = T.run_funnel_brain.run()
    assert out == {
        "teams": 2,
        "results": [
            {"team_id": "t1", "status": "ok"},
            {"team_id": "t2", "status": "ok"},
        ],
    }
    assert seen == ["t1", "t2"]
    assert db.committed is True


def test_funnel_brain_task_team_failure_is_isolated(monkeypatch):
    from app.worker.tasks import funnel_brain as T

    teams = [SimpleNamespace(id="bad"), SimpleNamespace(id="good")]
    db = _TeamDB(teams)

    async def _per_team(db_arg, team):
        if team.id == "bad":
            raise RuntimeError("boom")
        return {"team_id": team.id, "status": "ok"}

    monkeypatch.setattr(T, "task_session", lambda: _Ctx(db))
    monkeypatch.setattr(T, "run_for_team", _per_team)
    monkeypatch.setattr(T, "run_async", lambda c: asyncio.run(c))

    out = T.run_funnel_brain.run()
    assert out["teams"] == 2
    assert out["results"][0]["status"] == "failed" and "boom" in out["results"][0]["reason"]
    assert out["results"][1] == {"team_id": "good", "status": "ok"}
    assert db.committed is True


# ── funnel_sync._funnel_state_refresh ─────────────────────────────────────


def test_funnel_state_refresh_success(monkeypatch):
    from app.services import funnel_state
    from app.worker import _async as wa
    from app.worker.tasks import funnel_sync as FY

    monkeypatch.setattr(funnel_state, "rebuild", lambda **kw: object())
    monkeypatch.setattr(wa, "get_session_factory", lambda: object())
    monkeypatch.setattr(wa, "run_async", lambda c, timeout=None: {"persons": 3})

    rc, out = FY._funnel_state_refresh()
    assert rc == 0
    assert '"persons": 3' in out


def test_funnel_state_refresh_failure_isolated(monkeypatch):
    from app.services import funnel_state
    from app.worker import _async as wa
    from app.worker.tasks import funnel_sync as FY

    monkeypatch.setattr(funnel_state, "rebuild", lambda **kw: object())
    monkeypatch.setattr(wa, "get_session_factory", lambda: object())

    def _boom(c, timeout=None):
        raise RuntimeError("projection exploded")

    monkeypatch.setattr(wa, "run_async", _boom)

    rc, out = FY._funnel_state_refresh()
    assert rc == 1
    assert "projection exploded" in out
