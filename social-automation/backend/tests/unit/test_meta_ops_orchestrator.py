"""Unit tests for app/services/meta_ops_orchestrator.py + its Celery task.

Covers the safety contract: whitelisted dispatch only, payload placeholder
substitution, dead-lettering, journal/alert best-effort paths, and the
task wrapper's retry/heartbeat behaviour.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.services import meta_ops_orchestrator as svc


class _FakeRedis:
    def __init__(self, items=()):
        self.inbox = list(items)
        self.dead = []
        self.kv = {}
        self.closed = False

    async def lrange(self, key, start, end):
        src = self.dead if key == svc.DEAD_KEY else self.inbox
        if end < 0:
            return src[max(0, len(src) + end) :]
        return src[start : end + 1]

    async def rpush(self, key, val):
        (self.dead if key == svc.DEAD_KEY else self.inbox).append(val)
        return 1

    async def lrem(self, key, count, val):
        if val in self.inbox:
            self.inbox.remove(val)
            return 1
        return 0

    async def set(self, k, v):
        self.kv[k] = v

    async def get(self, k):
        return self.kv.get(k)

    async def aclose(self):
        self.closed = True


class _ScalarResult:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


class _ExecRes:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return _ScalarResult(self._items)


class _DB:
    def __init__(self, teams=()):
        self._teams = list(teams)

    async def execute(self, stmt):
        return _ExecRes(self._teams)


def _task(kind="infra_probe", **kw):
    t = {
        "id": kw.pop("id", "t1"),
        "kind": kind,
        "payload": kw.pop("payload", {}),
        "note": "",
        "ts": "2026-12-11T00:00:00+00:00",
    }
    t.update(kw)
    return json.dumps(t)


@pytest.fixture
def fake_redis(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(svc, "_redis", AsyncMock(return_value=r))
    return r


# ── enqueue / pending ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_enqueue_pushes_and_returns_id(fake_redis):
    tid = await svc.enqueue("infra_probe", {"x": 1}, "note", client=fake_redis)
    assert len(fake_redis.inbox) == 1
    task = json.loads(fake_redis.inbox[0])
    assert task["id"] == tid and task["kind"] == "infra_probe"


@pytest.mark.asyncio
async def test_enqueue_own_client(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(svc, "_redis", AsyncMock(return_value=r))
    tid = await svc.enqueue("meta_accounts")
    assert tid and len(r.inbox) == 1 and r.closed


@pytest.mark.asyncio
async def test_pending_reads_inbox(fake_redis):
    fake_redis.inbox = ["a", "b"]
    assert await svc.pending(5) == ["a", "b"]
    assert await svc.pending(1, client=fake_redis) == ["a"]


# ── _run_script ──────────────────────────────────────────────────────


class _Proc:
    def __init__(self, out=b"done", rc=0, sleep=0):
        self._out = out
        self.returncode = rc
        self._sleep = sleep

    async def communicate(self):
        if self._sleep:
            await asyncio.sleep(self._sleep)
        return self._out, None


@pytest.mark.asyncio
async def test_run_script_success(monkeypatch):
    monkeypatch.setattr(
        svc.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=_Proc(out=b"hello\nworld", rc=0)),
    )
    res = await svc._run_script("meta_tool.py", ["accounts"])
    assert res == {"ok": True, "rc": 0, "tail": "hello\nworld"}


@pytest.mark.asyncio
async def test_run_script_nonzero_rc(monkeypatch):
    monkeypatch.setattr(
        svc.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=_Proc(out=b"boom", rc=3)),
    )
    res = await svc._run_script("x.py", [])
    assert res["ok"] is False and res["rc"] == 3


@pytest.mark.asyncio
async def test_run_script_timeout(monkeypatch):
    monkeypatch.setattr(svc, "SCRIPT_TIMEOUT", 0.01)
    monkeypatch.setattr(
        svc.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=_Proc(out=b"slow", sleep=0.2)),
    )
    res = await svc._run_script("x.py", [])
    assert res["ok"] is False and "timeout" in res["tail"]


@pytest.mark.asyncio
async def test_run_script_spawn_failure(monkeypatch):
    monkeypatch.setattr(
        svc.asyncio,
        "create_subprocess_exec",
        AsyncMock(side_effect=OSError("no exec")),
    )
    res = await svc._run_script("x.py", [])
    assert res["ok"] is False and "spawn failed" in res["tail"]


# ── _dispatch ────────────────────────────────────────────────────────


def test_build_args_substitutes_account():
    assert svc._build_args(["debug-token", "--account", "{account}"], {"account": "u1"}) == [
        "debug-token",
        "--account",
        "u1",
    ]
    assert svc._build_args(["probe"], {}) == ["probe"]


@pytest.mark.asyncio
async def test_dispatch_missing_account_payload():
    res = await svc._dispatch("token_debug", {})
    assert res["ok"] is False and "payload.account" in res["tail"]


@pytest.mark.asyncio
async def test_dispatch_runs_script(monkeypatch):
    run = AsyncMock(return_value={"ok": True, "rc": 0, "tail": "t"})
    monkeypatch.setattr(svc, "_run_script", run)
    res = await svc._dispatch("token_debug", {"account": "uuid-1"})
    run.assert_awaited_once_with("meta_tool.py", ["debug-token", "--account", "uuid-1"])
    assert res["script"] == "meta_tool.py"


# ── drain ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_drain_empty(fake_redis):
    out = await svc.drain(_DB())
    assert out == {"seen": 0, "done": 0, "failed": 0, "dead": 0}


@pytest.mark.asyncio
async def test_drain_unparseable_dead_letters(fake_redis):
    fake_redis.inbox = ["{not json"]
    out = await svc.drain(_DB())
    assert out["dead"] == 1 and fake_redis.inbox == [] and len(fake_redis.dead) == 1


@pytest.mark.asyncio
async def test_drain_unknown_kind_dead_letters(fake_redis):
    fake_redis.inbox = [_task("rm_rf_everything")]
    out = await svc.drain(_DB())
    assert out["dead"] == 1 and fake_redis.inbox == []
    assert "unknown kind" in json.loads(fake_redis.dead[0])["reason"]


@pytest.mark.asyncio
async def test_drain_success_journals_and_clears(fake_redis, monkeypatch):
    team = SimpleNamespace(id=uuid4(), name="t")
    fake_redis.inbox = [_task("infra_probe")]
    monkeypatch.setattr(svc, "_dispatch", AsyncMock(return_value={"ok": True, "rc": 0, "tail": "WABA ok"}))
    remember = AsyncMock(return_value=True)
    monkeypatch.setattr("app.services.company_brain.remember", remember)
    alert = AsyncMock()
    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert", alert)

    out = await svc.drain(_DB([team]))
    assert out == {"seen": 1, "done": 1, "failed": 0, "dead": 0}
    assert fake_redis.inbox == []
    remember.assert_awaited_once()
    _, kwargs = remember.await_args
    assert kwargs["metadata"]["kind"] == "meta-ops-task" and kwargs["metadata"]["ok"] is True
    alert.assert_not_awaited()
    assert fake_redis.kv[svc.LAST_DRAIN_KEY]


@pytest.mark.asyncio
async def test_drain_failure_alerts(fake_redis, monkeypatch):
    fake_redis.inbox = [_task("infra_chain")]
    monkeypatch.setattr(
        svc,
        "_dispatch",
        AsyncMock(return_value={"ok": False, "rc": 1, "tail": "line1\nline2 boom"}),
    )
    monkeypatch.setattr("app.services.company_brain.remember", AsyncMock(return_value=True))
    alert = AsyncMock()
    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert", alert)

    out = await svc.drain(_DB([]))
    assert out["failed"] == 1
    alert.assert_awaited_once()
    sev, text = alert.await_args.args
    assert sev == "ops" and "infra_chain" in text and "boom" in text


@pytest.mark.asyncio
async def test_drain_journal_and_alert_failures_swallowed(fake_redis, monkeypatch):
    fake_redis.inbox = [_task("meta_accounts")]
    monkeypatch.setattr(svc, "_dispatch", AsyncMock(return_value={"ok": False, "rc": 2, "tail": "x"}))
    monkeypatch.setattr(
        "app.services.company_brain.remember",
        AsyncMock(side_effect=RuntimeError("chroma down")),
    )
    monkeypatch.setattr(
        "app.services.slack_notifications.send_telegram_alert",
        AsyncMock(side_effect=RuntimeError("tg down")),
    )
    out = await svc.drain(_DB([SimpleNamespace(id=uuid4())]))
    assert out["failed"] == 1 and fake_redis.inbox == []


@pytest.mark.asyncio
async def test_journal_no_teams(fake_redis, monkeypatch):
    remember = AsyncMock()
    monkeypatch.setattr("app.services.company_brain.remember", remember)
    await svc._journal([], {"id": "x", "kind": "k"}, {"ok": True, "tail": ""})
    remember.assert_not_awaited()


@pytest.mark.asyncio
async def test_redis_factory_returns_lazy_client():
    # from_url is lazy — no connection is opened until a command runs.
    client = await svc._redis()
    assert client is not None
    await client.aclose()


@pytest.mark.asyncio
async def test_touch_heartbeat_failure_swallowed():
    r = _FakeRedis()
    r.set = AsyncMock(side_effect=RuntimeError("redis gone"))
    await svc._touch_heartbeat(r)  # must not raise


@pytest.mark.asyncio
async def test_dead_letter_redis_failure_swallowed(fake_redis, monkeypatch):
    bad = _FakeRedis()
    bad.rpush = AsyncMock(side_effect=RuntimeError("redis gone"))
    await svc._dead_letter(bad, "raw", "why")  # must not raise


# ── celery task wrapper ──────────────────────────────────────────────


def test_drain_task_success_and_heartbeat(monkeypatch):
    import app.worker.tasks.meta_ops_orchestrator as t

    calls = []

    def fake_run(coro):
        coro.close()
        calls.append(1)
        return {"seen": 0} if len(calls) == 1 else None

    monkeypatch.setattr(t, "run_async", fake_run)
    out = t.drain_meta_ops_inbox()
    assert out == {"seen": 0}
    assert len(calls) == 2  # drain + heartbeat


def test_drain_task_heartbeat_failure_still_returns(monkeypatch):
    import app.worker.tasks.meta_ops_orchestrator as t

    n = [0]

    def fake_run(coro):
        coro.close()
        n[0] += 1
        if n[0] == 2:
            raise RuntimeError("redis down")
        return {"seen": 1, "done": 1}

    monkeypatch.setattr(t, "run_async", fake_run)
    assert t.drain_meta_ops_inbox() == {"seen": 1, "done": 1}


def test_drain_task_failure_retries(monkeypatch):
    import app.worker.tasks.meta_ops_orchestrator as t

    def boom(coro):
        coro.close()
        raise RuntimeError("db down")

    monkeypatch.setattr(t, "run_async", boom)
    with pytest.raises(Exception):
        t.drain_meta_ops_inbox()


def test_drain_task_bodies_execute(monkeypatch):
    """Drive the real coroutines — covers _run + _heartbeat bodies."""
    import contextlib

    import app.services.meta_ops_orchestrator as svc_mod
    import app.worker.tasks.meta_ops_orchestrator as t

    @contextlib.asynccontextmanager
    async def fake_session():
        yield MagicMock()

    r = _FakeRedis()
    monkeypatch.setattr(t, "task_session", fake_session)
    monkeypatch.setattr(svc_mod, "drain", AsyncMock(return_value={"seen": 2, "done": 2}))
    monkeypatch.setattr(svc_mod, "_redis", AsyncMock(return_value=r))
    monkeypatch.setattr(t, "run_async", lambda coro: asyncio.run(coro))
    assert t.drain_meta_ops_inbox() == {"seen": 2, "done": 2}
    assert r.kv[svc.LAST_DRAIN_KEY]
