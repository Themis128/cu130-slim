"""Fleet-brain worker: policy sanitize + orchestrate cycle tests."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.worker.tasks.fleet_brain as MB


@pytest.fixture
def status():
    return {
        "comfyui": {"state": "running", "last_active_ago_s": 5000, "active_conns": 0, "keepawake_s": 0},
        "metabase": {"state": "exited", "last_active_ago_s": 9000, "active_conns": 0, "keepawake_s": 0},
        "linkedin-browser-sidecar": {"state": "running", "last_active_ago_s": 10, "active_conns": 2, "keepawake_s": 0},
        "portainer": {"state": "running", "last_active_ago_s": 600, "active_conns": 0, "keepawake_s": 300},
    }


# ── _sanitize ──────────────────────────────────────────────────────────


class TestSanitize:
    kw = dict(now=1000.0, max_actions=3, cooldown_s=1800, max_ttl=7200)

    def test_unknown_service_rejected(self, status):
        acts, rej = MB._sanitize({"actions": [{"service": "postgres", "action": "sleep"}]}, status, {}, **self.kw)
        assert acts == [] and "not a managed service" in rej[0]

    def test_disallowed_action_rejected(self, status):
        acts, rej = MB._sanitize({"actions": [{"service": "comfyui", "action": "rm"}]}, status, {}, **self.kw)
        assert acts == [] and "not allowed" in rej[0]

    def test_sleep_busy_service_rejected(self, status):
        acts, rej = MB._sanitize({"actions": [{"service": "linkedin-browser-sidecar", "action": "sleep"}]}, status, {}, **self.kw)
        assert acts == [] and "active connections" in rej[0]

    def test_sleep_during_keepawake_rejected(self, status):
        acts, rej = MB._sanitize({"actions": [{"service": "portainer", "action": "sleep"}]}, status, {}, **self.kw)
        assert acts == [] and "keepawake" in rej[0]

    def test_wake_running_rejected(self, status):
        acts, rej = MB._sanitize({"actions": [{"service": "comfyui", "action": "wake"}]}, status, {}, **self.kw)
        assert acts == [] and "already running" in rej[0]

    def test_sleep_already_down_rejected(self, status):
        acts, rej = MB._sanitize({"actions": [{"service": "metabase", "action": "sleep"}]}, status, {}, **self.kw)
        assert acts == [] and "already down" in rej[0]

    def test_cooldown_blocks_repeat(self, status):
        acts, rej = MB._sanitize(
            {"actions": [{"service": "metabase", "action": "wake"}]},
            status,
            {"metabase": 950.0},
            **self.kw,
        )
        assert acts == [] and "cooldown" in rej[0]

    def test_budget_caps_actions(self, status):
        raw = {
            "actions": [
                {"service": "metabase", "action": "wake"},
                {"service": "comfyui", "action": "sleep"},
                {"service": "portainer", "action": "keepawake", "ttl": 99999},
                {"service": "metabase", "action": "wake"},
            ]
        }
        acts, rej = MB._sanitize(raw, status, {}, now=1000.0, max_actions=3, cooldown_s=0, max_ttl=7200)
        assert len(acts) == 3 and "budget" in rej[-1]
        # keepawake ttl clamped to max_ttl
        assert acts[2]["ttl"] == 7200

    def test_keepawake_ttl_floor(self, status):
        acts, _ = MB._sanitize(
            {"actions": [{"service": "portainer", "action": "keepawake", "ttl": 5}]},
            status,
            {},
            **self.kw,
        )
        assert acts[0]["ttl"] == 60

    def test_missing_actions_list(self, status):
        acts, rej = MB._sanitize({"note": "hi"}, status, {}, **self.kw)
        assert acts == [] and rej

    def test_valid_actions_pass_through(self, status):
        acts, rej = MB._sanitize(
            {
                "actions": [
                    {"service": "metabase", "action": "wake", "reason": "dashboard hour"},
                    {"service": "comfyui", "action": "sleep", "reason": "idle 5k s"},
                ]
            },
            status,
            {},
            **self.kw,
        )
        assert [a["service"] for a in acts] == ["metabase", "comfyui"] and rej == []


# ── _apply_action URL mapping ─────────────────────────────────────────


class TestApplyAction:
    @pytest.mark.asyncio
    async def test_verb_mapping(self):
        calls = []

        class _C:
            async def post(self, url, params=None, timeout=None):
                calls.append((url, params))
                return SimpleNamespace(status_code=200, text="ok")

        c = _C()
        assert (await MB._apply_action(c, "http://x", {"service": "s", "action": "wake", "ttl": None}))["ok"]
        assert (await MB._apply_action(c, "http://x", {"service": "s", "action": "sleep", "ttl": None}))["ok"]
        assert (await MB._apply_action(c, "http://x", {"service": "s", "action": "keepawake", "ttl": 300}))["ok"]
        assert calls[0][0] == "http://x/wake/s"
        assert calls[1][0] == "http://x/sleep/s"
        assert calls[2] == ("http://x/keepawake/s", {"ttl": 300})


# ── _orchestrate cycle ────────────────────────────────────────────────


def _settings(**kw):
    d = dict(
        FLEET_BRAIN_MODE="advise",
        FLEET_BRAIN_MODEL="",
        FLEET_BRAIN_MAX_ACTIONS=3,
        FLEET_BRAIN_COOLDOWN_S=0,
        FLEET_BRAIN_KEEPAWAKE_MAX_TTL=7200,
        STACK_OPS_URL="http://stack-ops:8787",
        REDIS_URL="redis://r/0",
    )
    d.update(kw)
    return SimpleNamespace(**d)


@pytest.fixture
def patched(monkeypatch, status):
    published = []
    applied = []
    alerts = []

    monkeypatch.setattr("app.core.config.get_settings", lambda: _settings())
    monkeypatch.setattr(MB, "_load_journal", AsyncMock(return_value=([], {})))
    monkeypatch.setattr(MB, "_publish", AsyncMock(side_effect=lambda *a, **k: published.append(a)))
    monkeypatch.setattr(MB, "_alert", AsyncMock(side_effect=lambda *a: alerts.append(a)))
    monkeypatch.setattr(MB, "_apply_action", AsyncMock(side_effect=lambda c, b, a: applied.append(a) or {"ok": True, "status": 200, "body": "ok"}))
    monkeypatch.setattr(MB, "_fetch_status", AsyncMock(return_value=status))
    return SimpleNamespace(published=published, applied=applied, alerts=alerts)


class TestSanitizeEdges:
    kw = dict(now=1000.0, max_actions=3, cooldown_s=0, max_ttl=7200)

    def test_non_object_action_dropped(self, status):
        acts, rej = MB._sanitize(
            {"actions": ["wake comfyui", {"service": "metabase", "action": "wake"}]},
            status,
            {},
            **self.kw,
        )
        assert [a["service"] for a in acts] == ["metabase"]
        assert "non-object action dropped" in rej[0]

    def test_bad_ttl_defaults_to_1800(self, status):
        acts, _ = MB._sanitize(
            {"actions": [{"service": "portainer", "action": "keepawake", "ttl": "abc"}]},
            status,
            {},
            **self.kw,
        )
        assert acts[0]["ttl"] == 1800


def test_run_async_inside_running_loop():
    async def _inner():
        return MB._run_async(_coro())

    async def _coro():
        return "done"

    import asyncio

    assert asyncio.run(_inner()) == "done"


class TestOrchestrate:
    @pytest.mark.asyncio
    async def test_off_mode_noop(self, monkeypatch, patched):
        monkeypatch.setattr("app.core.config.get_settings", lambda: _settings(FLEET_BRAIN_MODE="off"))
        out = await MB._orchestrate()
        assert out == {"mode": "off", "actions": []}
        assert not patched.published

    @pytest.mark.asyncio
    async def test_advise_applies_nothing(self, monkeypatch, patched):
        import app.services.dmr as dmr

        monkeypatch.setattr(
            dmr,
            "call_dmr_chat",
            AsyncMock(return_value={"json": {"actions": [{"service": "metabase", "action": "wake", "reason": "r"}], "note": "n"}}),
        )
        out = await MB._orchestrate()
        assert out["mode"] == "advise" and len(out["actions"]) == 1 and out["applied"] == []
        assert not patched.applied  # advise never touches stack-ops
        assert patched.published  # journaled
        assert patched.alerts and patched.alerts[0][0] == "intel"

    @pytest.mark.asyncio
    async def test_act_applies_whitelisted(self, monkeypatch, patched):
        import app.services.dmr as dmr

        monkeypatch.setattr("app.core.config.get_settings", lambda: _settings(FLEET_BRAIN_MODE="act"))
        monkeypatch.setattr(
            dmr,
            "call_dmr_chat",
            AsyncMock(
                return_value={
                    "json": {
                        "actions": [
                            {"service": "metabase", "action": "wake"},
                            {"service": "postgres", "action": "sleep"},  # not managed → rejected
                        ]
                    }
                }
            ),
        )
        out = await MB._orchestrate()
        assert [a["service"] for a in patched.applied] == ["metabase"]
        assert any("not a managed" in r for r in out["rejected"])
        # cooldown timestamp recorded for the applied service
        assert patched.published[-1][2] == {"metabase": out["ts"]}
        assert patched.alerts and patched.alerts[0][0] == "ops"

    @pytest.mark.asyncio
    async def test_dmr_failure_no_actions(self, monkeypatch, patched):
        import app.services.dmr as dmr

        monkeypatch.setattr(dmr, "call_dmr_chat", AsyncMock(side_effect=ConnectionError("dmr down")))
        out = await MB._orchestrate()
        assert "DMR policy call failed" in out["error"] and out["actions"] == []

    @pytest.mark.asyncio
    async def test_malformed_policy_no_actions(self, monkeypatch, patched):
        import app.services.dmr as dmr

        monkeypatch.setattr(dmr, "call_dmr_chat", AsyncMock(return_value={"text": "not json"}))
        out = await MB._orchestrate()
        assert "not valid JSON" in out["error"] and not patched.applied

    @pytest.mark.asyncio
    async def test_stack_ops_unreachable(self, monkeypatch, patched):
        monkeypatch.setattr(MB, "_fetch_status", AsyncMock(side_effect=Exception("conn refused")))
        out = await MB._orchestrate()
        assert "stack-ops status unreachable" in out["error"]
        assert not patched.applied

    @pytest.mark.asyncio
    async def test_act_apply_exception_marks_failed(self, monkeypatch, patched):
        import app.services.dmr as dmr

        monkeypatch.setattr("app.core.config.get_settings", lambda: _settings(FLEET_BRAIN_MODE="act"))
        monkeypatch.setattr(MB, "_apply_action", AsyncMock(side_effect=RuntimeError("stack-ops 500")))
        monkeypatch.setattr(
            dmr,
            "call_dmr_chat",
            AsyncMock(return_value={"json": {"actions": [{"service": "metabase", "action": "wake"}]}}),
        )
        out = await MB._orchestrate()
        assert out["applied"][0]["ok"] is False
        assert "stack-ops 500" in out["applied"][0]["body"]

    @pytest.mark.asyncio
    async def test_model_override_forwarded(self, monkeypatch, patched):
        import app.services.dmr as dmr

        spy = AsyncMock(return_value={"json": {"actions": []}})
        monkeypatch.setattr(dmr, "call_dmr_chat", spy)
        monkeypatch.setattr(
            "app.core.config.get_settings",
            lambda: _settings(FLEET_BRAIN_MODEL="ai/qwen3:8b"),
        )
        await MB._orchestrate()
        assert spy.await_args.kwargs.get("model_override") == "ai/qwen3:8b"


# ── prompt builder ────────────────────────────────────────────────────


def test_build_prompt_lists_fleet(status):
    p = MB._build_prompt(status, [{"ts": 1, "actions": []}])
    assert "comfyui" in p and "metabase" in p and "keepawake_s" in p
    assert "Recent fleet-brain decisions" in p


# ── infra helpers ─────────────────────────────────────────────────────


class _FakeRedis:
    """Minimal async Redis double for journal helpers."""

    def __init__(self):
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.trim_calls: list[tuple] = []

    async def lrange(self, key, start, stop):
        return self.lists.get(key, [])[start : stop + 1]

    async def hgetall(self, key):
        return self.hashes.get(key, {})

    async def lpush(self, key, val):
        self.lists.setdefault(key, []).insert(0, val)

    async def ltrim(self, key, start, stop):
        self.trim_calls.append((key, start, stop))
        self.lists[key] = self.lists.get(key, [])[start : stop + 1]

    async def setex(self, key, ttl, val):
        self.strings[key] = val

    async def hset(self, key, mapping=None, **_):
        self.hashes.setdefault(key, {}).update(mapping or {})

    async def aclose(self):
        pass


class TestJournalHelpers:
    @pytest.mark.asyncio
    async def test_load_journal_roundtrip(self, monkeypatch):
        import redis.asyncio as aioredis

        fr = _FakeRedis()
        fr.lists[MB._JOURNAL_KEY] = [json.dumps({"ts": 2}), json.dumps({"ts": 1})]
        fr.hashes[MB._LAST_ACTION_KEY] = {"metabase": "123.5"}
        monkeypatch.setattr(aioredis, "from_url", lambda *a, **k: fr)
        journal, last = await MB._load_journal("redis://x")
        assert [j["ts"] for j in journal] == [2, 1]
        assert last == {"metabase": 123.5}

    @pytest.mark.asyncio
    async def test_load_journal_fail_open(self, monkeypatch):
        import redis.asyncio as aioredis

        monkeypatch.setattr(aioredis, "from_url", Mock(side_effect=Exception("no redis")))
        journal, last = await MB._load_journal("redis://x")
        assert journal == [] and last == {}

    @pytest.mark.asyncio
    async def test_publish_writes_journal_status_and_timestamps(self, monkeypatch):
        import redis.asyncio as aioredis

        fr = _FakeRedis()
        monkeypatch.setattr(aioredis, "from_url", lambda *a, **k: fr)
        entry = {"ts": 1, "mode": "act", "actions": []}
        await MB._publish("redis://x", entry, {"metabase": 99.0})
        assert json.loads(fr.lists[MB._JOURNAL_KEY][0]) == entry
        assert json.loads(fr.strings[MB._STATUS_KEY]) == entry
        assert fr.hashes[MB._LAST_ACTION_KEY] == {"metabase": "99.0"}

    @pytest.mark.asyncio
    async def test_publish_fail_open(self, monkeypatch):
        import redis.asyncio as aioredis

        monkeypatch.setattr(aioredis, "from_url", Mock(side_effect=Exception("no redis")))
        await MB._publish("redis://x", {"ts": 1}, {})  # must not raise


class TestFetchStatus:
    @pytest.mark.asyncio
    async def test_parses_status_map(self):
        payload = {"svc": {"state": "running"}}
        client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(json=lambda: payload, raise_for_status=lambda: None)))
        assert await MB._fetch_status(client, "http://x") == payload
        client.get.assert_awaited_once_with("http://x/status", timeout=15.0)

    @pytest.mark.asyncio
    async def test_non_dict_payload_empty(self):
        client = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(json=lambda: [1], raise_for_status=lambda: None)))
        assert await MB._fetch_status(client, "http://x") == {}


class TestAlert:
    @pytest.mark.asyncio
    async def test_sends_truncated_text(self, monkeypatch):
        import app.services.slack_notifications as sn

        send = AsyncMock()
        monkeypatch.setattr(sn, "send_telegram_alert", send)
        await MB._alert("intel", "x" * 4000)
        send.assert_awaited_once()
        assert len(send.await_args.args[1]) == 3500

    @pytest.mark.asyncio
    async def test_alert_failure_fail_open(self, monkeypatch):
        import app.services.slack_notifications as sn

        monkeypatch.setattr(sn, "send_telegram_alert", AsyncMock(side_effect=Exception("tg down")))
        await MB._alert("intel", "boom")  # must not raise


def test_task_wrapper(monkeypatch):
    monkeypatch.setattr(MB, "_orchestrate", AsyncMock(return_value={"mode": "off"}))
    monkeypatch.setattr(MB, "run_async", lambda c: (c.close(), "ran")[1])
    assert MB.run_fleet_brain_orchestrate() == "ran"
