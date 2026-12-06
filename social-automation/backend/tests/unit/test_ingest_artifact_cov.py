"""Coverage for ingest-artifact audit writers (_ingest_artifact + newsletter_subs)."""

import uuid
from types import SimpleNamespace

import pytest

import app.worker.tasks._ingest_artifact as IA
import app.worker.tasks.newsletter_subs as NL_SUBS

pytestmark = pytest.mark.asyncio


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


async def test_ingest_artifact_writes_audit_row(monkeypatch):
    team = SimpleNamespace(id=uuid.uuid4())
    session = _FakeSession(team=team)
    _patch_session_factory(monkeypatch, session)
    await IA.record_ingest_artifact("ingest-tt-tags", {"new_candidates": 3, "nested": {"a": 1}, "lst": [1]})
    assert session.committed is True
    assert len(session.added) == 1
    row = session.added[0]
    assert row.action == "ingest-tt-tags"
    assert row.resource_type == "sweep"
    assert "new_candidates=3" in row.detail
    assert "nested" not in row.detail  # dict/list values are skipped in detail
    assert row.meta["new_candidates"] == 3
    assert row.meta["nested"] == {"a": 1}


async def test_ingest_artifact_no_team_returns(monkeypatch):
    session = _FakeSession(team=None)
    _patch_session_factory(monkeypatch, session)
    await IA.record_ingest_artifact("ingest-tt-tags", {"new_candidates": 0})
    assert session.added == []
    assert session.committed is False


async def test_ingest_artifact_db_error_swallowed(monkeypatch):
    session = _FakeSession(fail=True)
    _patch_session_factory(monkeypatch, session)
    await IA.record_ingest_artifact("ingest-x-feed", {})  # exception swallowed


async def test_newsletter_audit_row_writes_log(monkeypatch):
    team = SimpleNamespace(id=uuid.uuid4())
    session = _FakeSession(team=team)
    _patch_session_factory(monkeypatch, session)
    await NL_SUBS._audit_row({"synced": 2, "skipped": 1})
    assert session.committed is True
    assert len(session.added) == 1
    row = session.added[0]
    assert row.action == "newsletter-subs-sync"
    assert row.resource_type == "sweep"
    assert "synced=2" in row.detail
    assert row.meta == {"synced": 2, "skipped": 1}


async def test_newsletter_audit_row_no_team_returns(monkeypatch):
    session = _FakeSession(team=None)
    _patch_session_factory(monkeypatch, session)
    await NL_SUBS._audit_row(None)
    assert session.added == []
    assert session.committed is False


async def test_newsletter_audit_row_db_error_swallowed(monkeypatch):
    session = _FakeSession(fail=True)
    _patch_session_factory(monkeypatch, session)
    await NL_SUBS._audit_row({})  # exception swallowed
