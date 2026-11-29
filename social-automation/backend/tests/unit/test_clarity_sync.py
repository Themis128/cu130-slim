"""Clarity sync lane — token resolution, fetch, event upsert, task wrapper."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import app.worker._async as WA
from app.core.config import settings
from app.services import clarity_sync as CS
from app.worker.tasks import clarity_sync as TASK

_RealClient = httpx.AsyncClient

_TEAM = uuid.uuid4()


class _Res:
    def __init__(self, rows=None):
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _DB:
    def __init__(self, results=()):
        self.results = list(results)
        self.added = []
        self.commits = 0

    async def execute(self, stmt):
        r = self.results.pop(0) if self.results else []
        return r if isinstance(r, _Res) else _Res(r)

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.commits += 1


class _ACM:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


@pytest.fixture(autouse=True)
def _clarity_settings(monkeypatch):
    monkeypatch.setattr(settings, "CLARITY_API_TOKEN", "tok-1", raising=False)
    monkeypatch.setattr(settings, "CLARITY_TEAM_ID", str(_TEAM), raising=False)
    monkeypatch.setattr(settings, "CLARITY_PROJECT_ID", "proj-1", raising=False)
    monkeypatch.setattr(settings, "CLARITY_NUM_DAYS", 3, raising=False)


def _mock_fetch(monkeypatch, payload):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/project-live-insights")
        assert request.headers["Authorization"] == "Bearer tok-1"
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *a, **kw: _RealClient(transport=httpx.MockTransport(handler))
    )


# _token ------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_env_short_circuits_secret_store(monkeypatch):
    out = await CS._token()
    assert out == "tok-1"


@pytest.mark.asyncio
async def test_token_falls_back_to_secret_store(monkeypatch):
    monkeypatch.setattr(settings, "CLARITY_API_TOKEN", "", raising=False)

    class _Store:
        async def get(self, key):
            assert key == "CLARITY_API_TOKEN"
            return "stored-tok"

    import app.services.secret_store as SS

    monkeypatch.setattr(SS, "SecretStore", lambda: _Store())
    assert await CS._token() == "stored-tok"


@pytest.mark.asyncio
async def test_token_store_outage_returns_none(monkeypatch):
    monkeypatch.setattr(settings, "CLARITY_API_TOKEN", "", raising=False)
    import app.services.secret_store as SS

    monkeypatch.setattr(SS, "SecretStore", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert await CS._token() is None


# _fetch ------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_returns_rows(monkeypatch):
    _mock_fetch(monkeypatch, [{"PageURL": "/", "Device": "Desktop", "Source": "Direct"}])
    rows = await CS._fetch("tok-1", 3)
    assert rows[0]["PageURL"] == "/"


@pytest.mark.asyncio
async def test_fetch_non_list_payload_returns_empty(monkeypatch):
    _mock_fetch(monkeypatch, {"error": "nope"})
    assert await CS._fetch("tok-1", 3) == []


@pytest.mark.asyncio
async def test_fetch_http_error_raises(monkeypatch):
    def handler(request):
        return httpx.Response(429, json={})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *a, **kw: _RealClient(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(httpx.HTTPStatusError):
        await CS._fetch("tok-1", 3)


# sync_clarity ------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_no_token(monkeypatch):
    monkeypatch.setattr(settings, "CLARITY_API_TOKEN", "", raising=False)
    monkeypatch.setattr(CS, "_token", AsyncMock(return_value=None))
    out = await CS.sync_clarity(_DB())
    assert out["ok"] is False and "CLARITY_API_TOKEN" in out["error"]


@pytest.mark.asyncio
async def test_sync_invalid_team_id(monkeypatch):
    monkeypatch.setattr(settings, "CLARITY_TEAM_ID", "not-a-uuid", raising=False)
    out = await CS.sync_clarity(_DB())
    assert out["ok"] is False and "CLARITY_TEAM_ID" in out["error"]


@pytest.mark.asyncio
async def test_sync_fetch_failure_swallowed(monkeypatch):
    monkeypatch.setattr(CS, "_fetch", AsyncMock(side_effect=RuntimeError("boom")))
    out = await CS.sync_clarity(_DB())
    assert out["ok"] is False and "boom" in out["error"]


@pytest.mark.asyncio
async def test_sync_inserts_new_event(monkeypatch):
    monkeypatch.setattr(CS, "_fetch", AsyncMock(return_value=[{"a": 1}, {"b": 2}]))
    db = _DB(results=[[]])
    out = await CS.sync_clarity(db)
    assert out["ok"] is True and out["rows"] == 2
    assert len(db.added) == 1
    ev = db.added[0]
    assert ev.platform == "clarity" and ev.event_type == "clarity_insights"
    assert ev.team_id == _TEAM
    assert ev.meta_data["project_id"] == "proj-1"
    assert ev.meta_data["num_of_days"] == 3
    assert db.commits == 1


@pytest.mark.asyncio
async def test_sync_updates_existing_event(monkeypatch):
    existing = SimpleNamespace(meta_data={"old": True}, platform_event_id="clarity:live:x")
    monkeypatch.setattr(CS, "_fetch", AsyncMock(return_value=[{"a": 1}]))
    db = _DB(results=[[existing]])
    out = await CS.sync_clarity(db, days=1)
    assert out["ok"] is True and out["rows"] == 1
    assert db.added == [] and db.commits == 1
    assert existing.meta_data["num_of_days"] == 1
    assert existing.meta_data["rows"] == [{"a": 1}]


# task wrapper ------------------------------------------------------


def test_task_runs_service(monkeypatch):
    db = _DB()
    monkeypatch.setattr(TASK, "task_session", lambda: _ACM(db))
    called = {}

    async def fake_sync(db_arg):
        called["db"] = db_arg
        return {"ok": True, "rows": 0}

    monkeypatch.setattr(CS, "sync_clarity", fake_sync)
    monkeypatch.setattr(TASK.clarity_sync, "sync_clarity", fake_sync)
    out = TASK.sync_clarity()
    assert out == {"ok": True, "rows": 0}
    assert called["db"] is db
