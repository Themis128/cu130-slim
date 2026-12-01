"""Coverage for funnel_audit — subprocess audit + slack post arms."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.worker.tasks.funnel_audit as FA

pytestmark = pytest.mark.asyncio


def test_run_audit_ok(monkeypatch):
    monkeypatch.setattr(FA.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="stage table\nok", stderr=""))
    monkeypatch.setattr(FA, "_run_audit", lambda: (0, "line1\nsqlalchemy noise\nline2"))
    import app.worker._async as _WA

    monkeypatch.setattr(_WA, "run_async", lambda c: None)
    out = FA.run_funnel_audit()
    assert out["status"] == "ok" and out["rc"] == 0


def test_run_audit_broken(monkeypatch):
    monkeypatch.setattr(FA, "_run_audit", lambda: (1, "broken stage output"))
    import app.worker._async as _WA

    monkeypatch.setattr(_WA, "run_async", lambda c: None)
    out = FA.run_funnel_audit()
    assert out["status"] == "broken-stage" and out["rc"] == 1


def test_run_audit_subprocess_shape(monkeypatch):
    called = {}

    def fake_run(args, **kw):
        called.update(kw)
        return SimpleNamespace(returncode=0, stdout="o", stderr="e")

    monkeypatch.setattr(FA.subprocess, "run", fake_run)
    rc, out = FA._run_audit()
    assert rc == 0 and "o" in out and "e" in out and called["timeout"] == 180


async def test_post_arms(monkeypatch):
    import app.services.slack_notifications as SN

    monkeypatch.setattr(SN, "post_alert_to_slack", AsyncMock())
    monkeypatch.setattr(SN, "post_digest_text_to_slack", AsyncMock())
    await FA._post("alert", alert=True)
    SN.post_alert_to_slack.assert_awaited_once()
    await FA._post("digest", alert=False)
    SN.post_digest_text_to_slack.assert_awaited_once()
    monkeypatch.setattr(SN, "post_alert_to_slack", AsyncMock(side_effect=Exception("down")))
    await FA._post("failsafe", alert=True)  # exception swallowed


class _FakeResult:
    def __init__(self, team):
        self._team = team

    def scalars(self):
        return SimpleNamespace(first=lambda: self._team)


class _FakeSession:
    def __init__(self, team=None, fail=False):
        self._team = team
        self._fail = fail
        self.added = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _query):
        if self._fail:
            raise RuntimeError("db down")
        return _FakeResult(self._team)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True


def _patch_session_factory(monkeypatch, session):
    import app.worker._async as _WA

    monkeypatch.setattr(_WA, "get_session_factory", lambda: lambda: session)


async def test_audit_row_writes_log(monkeypatch):
    team = SimpleNamespace(id="team-1")
    session = _FakeSession(team=team)
    _patch_session_factory(monkeypatch, session)
    await FA._audit_row("ok", 0)
    assert session.committed is True
    assert len(session.added) == 1
    row = session.added[0]
    assert row.action == "funnel-audit"
    assert row.resource_type == "sweep"
    assert row.detail == "status=ok rc=0"
    assert row.meta == {"status": "ok", "rc": 0}


async def test_audit_row_no_team_returns(monkeypatch):
    session = _FakeSession(team=None)
    _patch_session_factory(monkeypatch, session)
    await FA._audit_row("ok", 0)
    assert session.added == []
    assert session.committed is False


async def test_audit_row_db_error_swallowed(monkeypatch):
    session = _FakeSession(fail=True)
    _patch_session_factory(monkeypatch, session)
    await FA._audit_row("broken-stage", 1)  # exception path logs, does not raise
