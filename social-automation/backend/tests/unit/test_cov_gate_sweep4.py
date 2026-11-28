"""Coverage for guards touched by the serena sweep 4/final batch + agency
triage budget (#2805, #2809, #2807) — keeps the 99.0% line gate green.

Pure unit tests: fake Redis / fake DB / no network.
"""

import time
import uuid

import pytest

import app.services.agency_pipeline as P
from app.services import telegram_group_watch as gw
from app.services import x_web
from app.worker.tasks import linkedin_lead_boost as LB

# ── linkedin_lead_boost: Redis-backed self-check bookkeeping ─────────────────


class _FakeRedis:
    def __init__(self, *, incr=1, set_result=True, boom=False):
        self.calls: list[tuple] = []
        self._incr = incr
        self._set = set_result
        self._boom = boom
        self.closed = False

    async def delete(self, key):
        self.calls.append(("delete", key))

    async def incr(self, key):
        if self._boom:
            raise ConnectionError("redis down")
        self.calls.append(("incr", key))
        return self._incr

    async def expire(self, key, ttl):
        self.calls.append(("expire", key, ttl))

    async def set(self, key, value, nx=False, ex=None):
        if self._boom:
            raise ConnectionError("redis down")
        self.calls.append(("set", key, nx, ex))
        return self._set

    async def aclose(self):
        self.closed = True


def _wire_redis(monkeypatch, fake):
    import redis.asyncio as aioredis

    monkeypatch.setattr(aioredis, "from_url", lambda *a, **k: fake)


@pytest.mark.asyncio
async def test_selfcheck_streak_success_resets_keys(monkeypatch):
    fake = _FakeRedis()
    _wire_redis(monkeypatch, fake)
    assert await LB._selfcheck_streak(True) == 0
    assert ("delete", LB._SELFCHECK_FAILS_KEY) in fake.calls
    assert ("delete", LB._SELFCHECK_ALERT_KEY) in fake.calls
    assert fake.closed


@pytest.mark.asyncio
async def test_selfcheck_streak_failure_increments_with_ttl(monkeypatch):
    fake = _FakeRedis(incr=2)
    _wire_redis(monkeypatch, fake)
    assert await LB._selfcheck_streak(False) == 2
    assert ("expire", LB._SELFCHECK_FAILS_KEY, LB._SELFCHECK_STREAK_TTL_S) in fake.calls
    assert fake.closed


@pytest.mark.asyncio
async def test_selfcheck_streak_redis_error_fails_open(monkeypatch):
    fake = _FakeRedis(boom=True)
    _wire_redis(monkeypatch, fake)
    assert await LB._selfcheck_streak(False) == LB._SELFCHECK_ALERT_AFTER
    assert fake.closed


@pytest.mark.asyncio
async def test_selfcheck_page_fresh_cooldown(monkeypatch):
    fake = _FakeRedis(set_result=None)
    _wire_redis(monkeypatch, fake)
    assert await LB._selfcheck_page_fresh() is False
    assert ("set", LB._SELFCHECK_ALERT_KEY, True, LB._SELFCHECK_ALERT_COOLDOWN_S) in fake.calls
    assert fake.closed

    _wire_redis(monkeypatch, _FakeRedis(set_result=True))
    assert await LB._selfcheck_page_fresh() is True


@pytest.mark.asyncio
async def test_selfcheck_page_fresh_redis_error_fails_open(monkeypatch):
    _wire_redis(monkeypatch, _FakeRedis(boom=True))
    assert await LB._selfcheck_page_fresh() is True


@pytest.mark.asyncio
async def test_webhook_selfcheck_no_base_is_noop(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_BASE", "", raising=False)
    called = []

    async def _streak(ok):
        called.append(ok)
        return 0

    monkeypatch.setattr(LB, "_selfcheck_streak", _streak)
    assert await LB._webhook_selfcheck() is None
    assert called == []


@pytest.mark.asyncio
async def test_webhook_selfcheck_transport_error_counts_failure(monkeypatch):
    import httpx

    from app.core.config import settings

    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_BASE", "https://api.example.com/api/v1/", raising=False)

    class _Boom:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Boom())
    seen = []

    async def _streak(ok):
        seen.append(ok)
        return 1  # below the alert threshold → log only

    monkeypatch.setattr(LB, "_selfcheck_streak", _streak)
    await LB._webhook_selfcheck()
    assert seen == [False]


# ── agency_pipeline: per-run call budget ─────────────────────────────────────


def test_budget_exhausted_count_and_deadline():
    assert P._budget_exhausted({"spent": 3}, 3, None) is True
    assert P._budget_exhausted({"spent": 2}, 3, None) is False
    assert P._budget_exhausted({"spent": 0}, None, time.monotonic() - 1) is True
    assert P._budget_exhausted({"spent": 0}, None, time.monotonic() + 60) is False
    assert P._budget_exhausted({"spent": 0}, None, None) is False


class _ScalarRes:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class _Res:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def scalars(self):
        return _ScalarRes(self._rows)

    def first(self):
        return (self._rows[0],) if self._rows else None


class _DB:
    def __init__(self, *results):
        self._q = list(results)
        self.added = []

    async def execute(self, stmt, *a):
        return self._q.pop(0) if self._q else _Res()

    def add(self, o):
        if getattr(o, "id", None) is None:
            o.id = uuid.uuid4()
        self.added.append(o)

    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_triage_local_leads_defers_past_budget(monkeypatch):
    monkeypatch.setattr(P.espo, "configured", lambda: False)

    async def _note(lid, text):
        return True

    monkeypatch.setattr(P.espo, "add_lead_note", _note)
    from app.models.lead import Lead

    team = uuid.uuid4()
    leads = []
    for name in ("A", "B", "C"):
        lead = Lead(id=uuid.uuid4(), team_id=team, name=name, email="", notes="hello", meta_data={})
        leads.append(lead)
    done = Lead(id=uuid.uuid4(), team_id=team, name="D", email="", notes="x", meta_data={"agency_triaged": True})
    db = _DB(_Res(rows=[done, *leads]))
    stats = await P._triage_local_leads(db, team, budget=1)
    assert stats["spent"] == 1
    assert stats["deferred"] == 2


@pytest.mark.asyncio
async def test_triage_espo_leads_defers_when_budget_zero(monkeypatch):
    async def _list(entity, where=None, **kw):
        if entity == "Lead":
            return [{"id": ""}, {"id": "e1", "name": "X"}, {"id": "e2", "name": "Y"}]
        return []

    monkeypatch.setattr(P.espo, "list_all", _list)
    # e1: audit row already exists → skipped; e2: budget exhausted → deferred
    db = _DB(_Res(rows=[uuid.uuid4()]), _Res())
    stats = await P._triage_espo_leads(db, uuid.uuid4(), budget=0)
    assert stats["skipped"] == 1
    assert stats["deferred"] == 1
    assert stats["spent"] == 0 and stats["triaged"] == 0


# ── telegram_group_watch: missing chat_id guard ──────────────────────────────


@pytest.mark.asyncio
async def test_process_group_message_watch_no_chat_id():
    out = await gw.process_group_message_watch(
        client=None,
        account_id="a",
        cfg={"enabled": True},
        inbound={"chat_type": "group", "text": "hi"},
        bot_username=None,
    )
    assert out == {"buffered": False, "alerted": False, "reason": "no_chat_id"}


# ── x_web: GuardStore protocol stubs + FileGuardStore path validation ────────


@pytest.mark.asyncio
async def test_guard_store_protocol_stub_bodies():
    assert x_web.GuardStore.lock(None) is None
    assert await x_web.GuardStore.load(None) is None
    assert await x_web.GuardStore.save(None, {}) is None


def test_file_guard_store_relative_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = x_web.FileGuardStore("sub/state.json")
    assert store.path == str(tmp_path / "sub" / "state.json")
    with pytest.raises(ValueError, match="Invalid state file path"):
        x_web.FileGuardStore("../escape.json")
