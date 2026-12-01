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


# ── funnel_sync subprocess shells ────────────────────────────────────────


def test_funnel_sync_run_helper(monkeypatch):
    from app.worker.tasks import funnel_sync as FY

    monkeypatch.setattr(
        FY.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="out-", stderr="err-"),
    )
    rc, out = FY._run("mautic_sync.py")
    assert rc == 0 and out == "out-err-"


def test_funnel_sync_dbt_run(monkeypatch):
    from app.worker.tasks import funnel_sync as FY

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:s3cret@db.host:5432/x")
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, env=kw.get("env"))
        return SimpleNamespace(returncode=0, stdout="dbt out", stderr="")

    monkeypatch.setattr(FY.subprocess, "run", fake_run)
    rc, out = FY._dbt_run()
    assert rc == 0 and "dbt out" in out
    assert seen["env"]["PGPASSWORD"] == "s3cret"
    assert seen["env"]["DBT_LOG_PATH"] == "/tmp/dbt/logs"


def test_run_funnel_sync_aggregates_all_steps(monkeypatch):
    from app.worker.tasks import funnel_sync as FY

    monkeypatch.setattr(FY, "_run", lambda script, timeout=600: (0, f"{script}-ok"))
    monkeypatch.setattr(FY, "_dbt_run", lambda: (0, "dbt-ok"))
    monkeypatch.setattr(FY, "_funnel_state_refresh", lambda: (0, "state-ok"))
    out = FY.run_funnel_sync.run()
    assert out == {
        "mautic_rc": 0,
        "lake_rc": 0,
        "dbt_rc": 0,
        "funnel_state_rc": 0,
        "mautic": "mautic_sync.py-ok",
        "lake": "lake_export.py-ok",
        "dbt": "dbt-ok",
        "funnel_state": "state-ok",
    }


# ── funnel_audit funnel-channel mirror ──────────────────────────────────


def test_funnel_audit_post_funnel_sends_alert(monkeypatch):
    import app.services.slack_notifications as sn
    from app.worker.tasks import funnel_audit as FA

    alert = AsyncMock()
    monkeypatch.setattr(sn, "send_telegram_alert", alert)
    asyncio.run(FA._post_funnel("audit body"))
    alert.assert_awaited_once_with("funnel", "audit body")


def test_funnel_audit_post_funnel_failure_isolated(monkeypatch):
    import app.services.slack_notifications as sn
    from app.worker.tasks import funnel_audit as FA

    monkeypatch.setattr(sn, "send_telegram_alert", AsyncMock(side_effect=RuntimeError("tg down")))
    asyncio.run(FA._post_funnel("audit body"))  # must not raise
