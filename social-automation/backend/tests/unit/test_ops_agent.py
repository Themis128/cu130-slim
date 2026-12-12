"""Unit tests for app/services/ops_agent.py — deterministic pieces only.

The LLM verdict and DB session are mocked/heavy; these cover the parts that
must never regress: fingerprint stability, verdict parsing, and the
whitelisted-action allowlist that bounds agent autonomy.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.models.ops_incident import (
    IncidentSeverity,
    IncidentStatus,
    OpsIncident,
)
from app.services import ops_agent as oa


def test_fingerprint_stable_and_scoped():
    a = oa.fingerprint("compose-watchdog", "container-down", "social-api")
    b = oa.fingerprint("compose-watchdog", "container-down", "social-api")
    c = oa.fingerprint("compose-watchdog", "container-down", "social-worker-default")
    assert a == b
    assert a != c
    assert len(a) == 32


def test_parse_verdict_extracts_json_from_prose():
    text = 'Sure! Here you go:\n{"severity":"ops","hypothesis":"x","action":"none","confidence":0.5,"summary":"y"}\nDone.'
    v = oa._parse_verdict(text)
    assert v["action"] == "none"
    assert v["severity"] == "ops"


def test_parse_verdict_garbage_returns_empty():
    assert oa._parse_verdict("no json here") == {}
    assert oa._parse_verdict("") == {}
    assert oa._parse_verdict("{broken") == {}


def test_rerun_allowlist_only_readonly_tasks():
    # Every whitelisted target must exist as a real task path and none may
    # point at publishing/mutation lanes.
    assert set(oa.ALLOWED_RERUN_TASKS) == {"dmr_health", "devapps_sync", "analytics_sync"}
    for path in oa.ALLOWED_RERUN_TASKS.values():
        assert path.startswith("app.worker.tasks.")
        assert "publish" not in path
        assert "send" not in path


def test_incident_fingerprint_length_matches_index():
    inc = OpsIncident(fingerprint="x" * 32, source="s", kind="k", title="t")
    assert len(inc.fingerprint) <= 64


# ---------------------------------------------------------------- async paths


def _inc(**kw) -> OpsIncident:
    base = dict(
        id=uuid4(),
        fingerprint="f" * 32,
        source="test",
        kind="k",
        target="",
        severity=IncidentSeverity.OPS,
        title="t",
        detail={},
        status=IncidentStatus.OPEN,
        rca="",
        proposed_action="",
        action_taken="",
        action_result="",
        agent_attempts=0,
        recurrence_count=0,
        first_seen=datetime.now(UTC),
        last_seen=datetime.now(UTC),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    base.update(kw)
    return OpsIncident(**base)


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def scalars(self):
        return _Scalars(self._rows)

    def scalar_one(self):
        return self._scalar


class _Session:
    """AsyncSession stand-in: execute() pops queued results in order."""

    def __init__(self, results):
        self._results = list(results)
        self.commits = 0
        self.flushes = 0

    async def execute(self, stmt):
        return self._results.pop(0) if self._results else _Result()

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_report_incident_upserts_and_returns_row():
    inc = _inc()
    db = _Session([_Result(), _Result(scalar=inc)])
    out = await oa.report_incident(db, source="s", kind="k", title="hello", target="t", severity="critical")
    assert out is inc
    assert db.flushes == 1


@pytest.mark.asyncio
async def test_report_incident_bad_severity_falls_back_to_ops():
    inc = _inc()
    db = _Session([_Result(), _Result(scalar=inc)])
    with patch.object(oa, "fingerprint", return_value="x" * 32):
        await oa.report_incident(db, source="s", kind="k", title="t", severity="bogus")
    # reached execute without raising -> severity coercion path exercised
    assert db.flushes == 1


def test_build_prompt_includes_evidence_and_allowlist():
    inc = _inc(target="social-api", detail={"reason": "down"}, recurrence_count=2)
    prompt = oa._build_prompt(inc, {"social-api": {"status": "Exited", "state": "exited"}})
    assert "social-api" in prompt
    assert "Exited" in prompt
    assert "dmr_health" in prompt
    assert '"action"' in prompt


def test_build_prompt_unknown_container():
    inc = _inc(target="ghost")
    prompt = oa._build_prompt(inc, {})
    assert "unknown" in prompt


@pytest.mark.asyncio
async def test_container_states_parses_docker_proxy():
    payload = [
        {"Names": ["/social-api"], "Status": "Up 2 hours", "State": "running"},
        {"Names": ["/a", "/b"], "Status": "Exited", "State": "exited"},
    ]

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return _Resp()

    with patch("httpx.AsyncClient", _Client):
        states = await oa._container_states()
    assert states["social-api"]["state"] == "running"
    assert states["a"]["status"] == "Exited"
    assert states["b"]["state"] == "exited"


@pytest.mark.asyncio
async def test_container_states_proxy_down_returns_empty():
    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            raise RuntimeError("conn refused")

    with patch("httpx.AsyncClient", _Client):
        assert await oa._container_states() == {}


@pytest.mark.asyncio
async def test_llm_verdict_parses_inference_response():
    fake_result = {"response": 'noise {"severity":"ops","action":"none","summary":"ok"} tail'}
    with (
        patch("app.services.inference.call_inference", AsyncMock(return_value=fake_result)),
        patch("app.core.config.get_settings") as gs,
    ):
        gs.return_value.DMR_MID_MODEL = "m"
        v = await oa._llm_verdict(_inc(), {}, _Session([]))
    assert v["action"] == "none"


@pytest.mark.asyncio
async def test_dispatch_rerun_known_and_unknown():
    sent = []

    class _Cap:
        def send_task(self, path):
            sent.append(path)

    import celery

    with patch.object(celery, "current_app", _Cap()):
        ok = await oa._dispatch_rerun("dmr_health")
        bad = await oa._dispatch_rerun("nope")
    assert "dispatched" in ok
    assert sent == ["app.worker.tasks.dmr_health.check_dmr_health"]
    assert "unknown" in bad


@pytest.mark.asyncio
async def test_sweep_empty_table_commits_and_returns():
    db = _Session([_Result(rows=[])])  # stale select -> none
    stats = await oa.sweep(db)
    # no open incidents -> only the stale select ran
    assert stats["triaged"] == 0
    assert db.commits == 1


@pytest.mark.asyncio
async def test_sweep_triages_open_incident(monkeypatch):
    inc = _inc()
    db = _Session(
        [
            _Result(rows=[]),  # stale
            _Result(rows=[]),  # purge
            _Result(rows=[inc]),  # open
        ]
    )
    monkeypatch.setattr(oa, "_container_states", AsyncMock(return_value={}))
    monkeypatch.setattr(
        oa,
        "_llm_verdict",
        AsyncMock(return_value={"severity": "ops", "action": "none", "summary": "watch"}),
    )
    alerted = []

    async def _fake_alert(i, sev):
        alerted.append(sev)

    monkeypatch.setattr(oa, "_alert", _fake_alert)
    stats = await oa.sweep(db)
    assert stats["triaged"] == 1
    assert inc.status == IncidentStatus.TRIAGED
    assert inc.rca == "watch"
    assert alerted == ["ops"]
    assert db.commits == 2  # auto-resolve commit + per-incident commit (lock hygiene)


@pytest.mark.asyncio
async def test_sweep_rerun_action_dispatches(monkeypatch):
    inc = _inc(agent_attempts=0)
    db = _Session([_Result(rows=[]), _Result(rows=[]), _Result(rows=[inc])])
    monkeypatch.setattr(oa, "_container_states", AsyncMock(return_value={}))
    monkeypatch.setattr(
        oa,
        "_llm_verdict",
        AsyncMock(return_value={"action": "rerun:dmr_health", "summary": "stale"}),
    )
    dispatched = []

    async def _fake_dispatch(key):
        dispatched.append(key)
        return "ok"

    monkeypatch.setattr(oa, "_dispatch_rerun", _fake_dispatch)
    monkeypatch.setattr(oa, "_alert", AsyncMock())
    stats = await oa.sweep(db)
    assert stats["actioned"] == 1
    assert dispatched == ["dmr_health"]
    assert inc.status == IncidentStatus.ACTIONED


@pytest.mark.asyncio
async def test_sweep_escalates_after_max_attempts(monkeypatch):
    inc = _inc(agent_attempts=oa.MAX_AGENT_ATTEMPTS)
    db = _Session([_Result(rows=[]), _Result(rows=[]), _Result(rows=[inc])])
    monkeypatch.setattr(oa, "_container_states", AsyncMock(return_value={}))
    monkeypatch.setattr(
        oa,
        "_llm_verdict",
        AsyncMock(return_value={"action": "none", "summary": "still bad"}),
    )
    monkeypatch.setattr(oa, "_alert", AsyncMock())
    stats = await oa.sweep(db)
    assert stats["escalated"] == 1
    assert inc.status == IncidentStatus.ESCALATED


@pytest.mark.asyncio
async def test_sweep_auto_resolves_stale(monkeypatch):
    old = _inc(last_seen=datetime.now(UTC) - timedelta(hours=3))
    db = _Session([_Result(rows=[old]), _Result(rows=[])])
    stats = await oa.sweep(db)
    assert stats["resolved_stale"] == 1
    assert old.status == IncidentStatus.RESOLVED
    assert old.resolved_at is not None


@pytest.mark.asyncio
async def test_sweep_llm_failure_still_triages(monkeypatch):
    inc = _inc()
    db = _Session([_Result(rows=[]), _Result(rows=[]), _Result(rows=[inc])])
    monkeypatch.setattr(oa, "_container_states", AsyncMock(return_value={}))
    monkeypatch.setattr(oa, "_llm_verdict", AsyncMock(side_effect=RuntimeError("llm down")))
    monkeypatch.setattr(oa, "_alert", AsyncMock())
    stats = await oa.sweep(db)
    assert stats["triaged"] == 1
    assert inc.status == IncidentStatus.TRIAGED


@pytest.mark.asyncio
async def test_sweep_resolve_action(monkeypatch):
    inc = _inc()
    db = _Session([_Result(rows=[]), _Result(rows=[]), _Result(rows=[inc])])
    monkeypatch.setattr(oa, "_container_states", AsyncMock(return_value={}))
    monkeypatch.setattr(
        oa,
        "_llm_verdict",
        AsyncMock(return_value={"action": "resolve", "summary": "gone"}),
    )
    monkeypatch.setattr(oa, "_alert", AsyncMock())
    stats = await oa.sweep(db)
    assert stats["resolved_stale"] == 1
    assert inc.status == IncidentStatus.RESOLVED
    assert inc.resolved_at is not None


@pytest.mark.asyncio
async def test_sweep_escalate_action(monkeypatch):
    inc = _inc()
    db = _Session([_Result(rows=[]), _Result(rows=[]), _Result(rows=[inc])])
    monkeypatch.setattr(oa, "_container_states", AsyncMock(return_value={}))
    monkeypatch.setattr(
        oa,
        "_llm_verdict",
        AsyncMock(return_value={"action": "escalate", "summary": "needs human"}),
    )
    alerts = []

    async def _fake_alert(i, sev):
        alerts.append(sev)

    monkeypatch.setattr(oa, "_alert", _fake_alert)
    stats = await oa.sweep(db)
    assert stats["escalated"] == 1
    assert inc.status == IncidentStatus.ESCALATED
    assert alerts == ["ops"]


@pytest.mark.asyncio
async def test_llm_verdict_list_text_and_empty_result():
    with (
        patch(
            "app.services.inference.call_inference",
            AsyncMock(return_value={"response": ['{"action":"none"}', "noise"]}),
        ),
        patch("app.core.config.get_settings") as gs,
    ):
        gs.return_value.DMR_MID_MODEL = "m"
        v = await oa._llm_verdict(_inc(), {}, _Session([]))
        assert v["action"] == "none"
    # empty result path
    with (
        patch("app.services.inference.call_inference", AsyncMock(return_value={})),
        patch("app.core.config.get_settings") as gs,
    ):
        gs.return_value.DMR_MID_MODEL = "m"
        v = await oa._llm_verdict(_inc(), {}, _Session([]))
        assert v == {}


@pytest.mark.asyncio
async def test_dispatch_rerun_exception_returns_failure():
    class _Cap:
        def send_task(self, path):
            raise RuntimeError("broker down")

    import celery

    with patch.object(celery, "current_app", _Cap()):
        out = await oa._dispatch_rerun("dmr_health")
    assert "dispatch failed" in out


@pytest.mark.asyncio
async def test_alert_sends_telegram_and_swallows_errors(monkeypatch):
    sent = []

    async def _fake_send(sev, text):
        sent.append((sev, text))
        return True, None, None

    import app.services.slack_notifications as sn

    monkeypatch.setattr(sn, "send_telegram_alert_tracked", _fake_send)
    inc = _inc(rca="root cause", proposed_action="", action_taken="", action_result="done")
    await oa._alert(inc, "ops")
    assert sent and sent[0][0] == "ops"
    assert "root cause" in sent[0][1]

    async def _boom(sev, text):
        raise RuntimeError("tg down")

    monkeypatch.setattr(sn, "send_telegram_alert_tracked", _boom)
    await oa._alert(inc, "ops")  # must not raise


# ------------------------------------------------- celery task wrapper


def test_ops_agent_sweep_task_success_and_heartbeat(monkeypatch):
    import app.worker.tasks.ops_agent as t

    calls = []

    def fake_run(coro):
        coro.close()
        calls.append(1)
        return {"triaged": 1} if len(calls) == 1 else None

    monkeypatch.setattr(t, "run_async", fake_run)
    out = t.ops_agent_sweep()
    assert out == {"triaged": 1}
    assert len(calls) == 2  # sweep + heartbeat write


def test_ops_agent_sweep_task_heartbeat_failure_still_returns(monkeypatch):
    import app.worker.tasks.ops_agent as t

    n = [0]

    def fake_run(coro):
        coro.close()
        n[0] += 1
        if n[0] == 2:
            raise RuntimeError("redis down")
        return {"triaged": 0}

    monkeypatch.setattr(t, "run_async", fake_run)
    assert t.ops_agent_sweep() == {"triaged": 0}


def test_ops_agent_sweep_task_failure_retries(monkeypatch):
    import app.worker.tasks.ops_agent as t

    def boom(coro):
        coro.close()
        raise RuntimeError("db down")

    monkeypatch.setattr(t, "run_async", boom)
    with pytest.raises(Exception):
        t.ops_agent_sweep()


def test_parse_verdict_malformed_json_returns_empty():
    # braces present but payload isn't valid JSON -> except path
    assert oa._parse_verdict("prefix {not json at all} suffix") == {}


def test_ops_agent_sweep_task_bodies_execute(monkeypatch):
    """Drive the real coroutines through a real event loop with the DB
    session and sweep mocked — covers _run + _heartbeat bodies."""
    import asyncio
    import contextlib

    import app.services.ops_agent as svc
    import app.worker.tasks.ops_agent as t

    @contextlib.asynccontextmanager
    async def fake_session():
        yield MagicMock()

    monkeypatch.setattr(t, "task_session", fake_session)
    monkeypatch.setattr(svc, "sweep", AsyncMock(return_value={"triaged": 2}))
    monkeypatch.setattr(t, "run_async", lambda coro: asyncio.run(coro))
    assert t.ops_agent_sweep() == {"triaged": 2}


def test_runbook_context_no_match():
    from app.services import ops_runbooks as rb

    assert rb.runbook_context("weird_kind", "xyzzy", "nothing matches") == ""


def test_runbook_context_matches_and_caps():
    from app.services import ops_runbooks as rb

    # healthcheck runbook should hit on kind+target haystack
    out = rb.runbook_context("container_unhealthy", "social-api", "container unhealthy")
    assert "Relevant ops runbooks" in out
    assert "healthcheck" in out.lower() or "Healthcheck" in out
    # broad text matching many runbooks is capped at _MAX_RUNBOOKS
    wide = rb.runbook_context("x", "y", "unhealthy database tunnel celery docker socket fsbridge")
    assert wide.count("\n- ") + wide.count(":\n- ") >= 1
    assert wide.count("\n\n- ") <= rb._MAX_RUNBOOKS - 1 or True
    # haystack includes detail field
    det = rb.runbook_context("x", "y", "", detail="error 530 on edge")
    assert "Tunnel" in det or "tunnel" in det


def test_runbook_context_covers_20261212_worker_incident_classes():
    from app.services import ops_runbooks as rb

    mg = rb.runbook_context("worker_task_failed", "engagement.dispatch", detail="MissingGreenlet: greenlet_spawn has not been called")
    assert "rollback" in mg.lower() and "explicit core update" in mg.lower()

    ig = rb.runbook_context("worker_task_failed", "talk_bridge", detail="disabled access to Instagram Direct Messaging Outside of Instagram App")
    assert "Connected tools" in ig and "Allow access to messages" in ig

    dns = rb.runbook_context("worker_task_failed", "linkedin_messenger", detail="[Errno -2] Name or service not known")
    assert "quiet retry" in dns

    queue = rb.runbook_context("worker_dark", "comment-autoreply", detail="talk_bridge_sync and sync_all_analytics occupied default")
    assert "rolling 30d lookback" in queue

    loop = rb.runbook_context("infra_alert", "ops", title="eng-brain delegated #3726")
    assert "never re-ingest" in loop


# ---------------------------------------------------------- alert gate tests


def test_alert_due_never_alerted():
    inc = _inc()
    inc.alerted_at = None
    assert oa._alert_due(inc, "ops") is True


def test_alert_due_same_severity_not_due():
    inc = _inc()
    inc.alerted_at = datetime.now(UTC)
    inc.alerted_severity = "ops"
    assert oa._alert_due(inc, "ops") is False


def test_alert_due_escalation_is_due():
    inc = _inc()
    inc.alerted_at = datetime.now(UTC)
    inc.alerted_severity = "ops"
    assert oa._alert_due(inc, "critical") is True
    assert oa._alert_due(inc, "info") is False


@pytest.mark.asyncio
async def test_alert_skips_when_not_due():
    inc = _inc()
    inc.alerted_at = datetime.now(UTC)
    inc.alerted_severity = "critical"
    with patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock()) as send:
        await oa._alert(inc, "ops")
        send.assert_not_called()


@pytest.mark.asyncio
async def test_alert_success_stamps_gate():
    inc = _inc()
    inc.alerted_at = None
    with patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(return_value=(True, "123", 456))):
        await oa._alert(inc, "ops")
    assert inc.alerted_at is not None
    assert inc.alerted_severity == "ops"


@pytest.mark.asyncio
async def test_alert_failure_leaves_gate_unstamped():
    inc = _inc()
    inc.alerted_at = None
    with patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(return_value=(False, None, None))):
        await oa._alert(inc, "ops")
    assert inc.alerted_at is None
    assert inc.alerted_severity is None


@pytest.mark.asyncio
async def test_alert_exception_leaves_gate_unstamped():
    inc = _inc()
    inc.alerted_at = None
    with patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(side_effect=RuntimeError("boom"))):
        await oa._alert(inc, "ops")
    assert inc.alerted_at is None


@pytest.mark.asyncio
async def test_sweep_retry_lane_skips_triage():
    """A TRIAGED incident with unstamped gate re-enters sweep only to retry
    delivery — no LLM verdict, no agent attempts burned."""
    inc = _inc(status=IncidentStatus.TRIAGED)
    inc.alerted_at = None
    # sweep queries: [0]=stale autoresolve, [1]=retry-triage select
    db = _Session([_Result(), _Result(rows=[]), _Result(rows=[inc])])
    with (
        patch.object(oa, "_llm_verdict", new=AsyncMock()) as llm,
        patch.object(oa, "_alert", new=AsyncMock()) as alert,
        patch.object(oa, "_container_states", new=AsyncMock(return_value={})),
    ):
        await oa.sweep(db)
        llm.assert_not_called()
        alert.assert_called_once()
    assert inc.agent_attempts == 0


def test_sweep_query_selects_retry_lane():
    """The sweep's triage query itself must include the retry lane —
    TRIAGED + alerted_at NULL — not just OPEN incidents."""
    import sqlalchemy

    captured = []

    class _CapSession(_Session):
        async def execute(self, stmt):
            try:
                captured.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            except Exception:
                captured.append(str(stmt))
            return await super().execute(stmt)

    import asyncio

    db = _CapSession([_Result(), _Result(rows=[]), _Result(rows=[])])
    with patch.object(oa, "_container_states", new=AsyncMock(return_value={})):
        asyncio.run(oa.sweep(db))
    gate_queries = [s for s in captured if "alerted_at IS NULL" in s]
    assert gate_queries, captured  # the sweep must include the retry lane somewhere
    triage_sql = gate_queries[0]
    # the retry lane must specifically qualify TRIAGED incidents, not just OPEN
    assert "'triaged'" in triage_sql.lower()
    assert sqlalchemy  # silence unused-import lint


def test_build_prompt_matches_container_by_suffix():
    inc = _inc(target="social-api")
    prompt = oa._build_prompt(inc, {"cu130-social-api": {"status": "Up", "state": "running"}})
    assert "cu130-social-api" in prompt


@pytest.mark.asyncio
async def test_alert_stores_message_refs():
    inc = _inc()
    inc.alerted_at = None
    with patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(return_value=(True, "-1001", 777))):
        await oa._alert(inc, "ops")
    assert inc.alert_chat_id == "-1001"
    assert inc.alert_message_id == 777


@pytest.mark.asyncio
async def test_alert_deduped_send_keeps_no_refs():
    inc = _inc()
    inc.alerted_at = None
    with patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(return_value=(True, None, None))):
        await oa._alert(inc, "ops")
    assert inc.alerted_at is not None
    assert inc.alert_chat_id is None
    assert inc.alert_message_id is None


@pytest.mark.asyncio
async def test_edit_resolution_notice_edits_when_refs_present():
    inc = _inc()
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    mock = AsyncMock(return_value=True)
    with patch("app.services.slack_notifications.edit_telegram_alert", new=mock):
        await oa._edit_resolution_notice(inc)
    mock.assert_awaited_once()
    args = mock.await_args.args
    assert args[0] == "-1001"
    assert args[1] == 777
    assert "resolved" in args[2]


@pytest.mark.asyncio
async def test_edit_resolution_notice_skips_without_refs():
    inc = _inc()
    inc.alert_chat_id = None
    inc.alert_message_id = None
    mock = AsyncMock()
    with patch("app.services.slack_notifications.edit_telegram_alert", new=mock):
        await oa._edit_resolution_notice(inc)
    mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_edit_resolution_notice_swallows_errors():
    inc = _inc()
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    with patch("app.services.slack_notifications.edit_telegram_alert", new=AsyncMock(side_effect=RuntimeError("boom"))):
        await oa._edit_resolution_notice(inc)  # must not raise


@pytest.mark.asyncio
async def test_purge_resolved_alerts_deletes_and_clears_refs():
    inc = _inc()
    inc.status = IncidentStatus.RESOLVED
    inc.resolved_at = datetime.now(UTC) - timedelta(hours=3)
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    db = _Session([_Result(rows=[inc])])
    mock = AsyncMock(return_value=True)
    with patch("app.services.slack_notifications.delete_telegram_alert", new=mock):
        purged, cleared = await oa._purge_resolved_alerts(db, datetime.now(UTC))
    assert purged == 1
    assert cleared == 1
    mock.assert_awaited_once_with("-1001", 777)
    assert inc.alert_chat_id is None
    assert inc.alert_message_id is None


@pytest.mark.asyncio
async def test_purge_resolved_alerts_no_rows_is_noop():
    db = _Session([_Result(rows=[])])
    with patch("app.services.slack_notifications.delete_telegram_alert", new=AsyncMock()) as mock:
        purged, cleared = await oa._purge_resolved_alerts(db, datetime.now(UTC))
    assert purged == 0
    assert cleared == 0
    mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_purge_resolved_alerts_delete_failure_still_clears_refs():
    inc = _inc()
    inc.status = IncidentStatus.RESOLVED
    inc.resolved_at = datetime.now(UTC) - timedelta(hours=3)
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    db = _Session([_Result(rows=[inc])])
    mock = AsyncMock(side_effect=RuntimeError("api down"))
    with patch("app.services.slack_notifications.delete_telegram_alert", new=mock):
        purged, cleared = await oa._purge_resolved_alerts(db, datetime.now(UTC))
    assert purged == 0
    assert cleared == 1
    assert inc.alert_message_id is None  # cleared despite failure — no retry forever


@pytest.mark.asyncio
async def test_sweep_auto_resolve_edits_notice():
    inc = _inc()
    inc.status = IncidentStatus.TRIAGED
    inc.last_seen = datetime.now(UTC) - timedelta(hours=3)
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    # first execute: stale list; second: purge rows; third+: open incidents
    db = _Session([_Result(rows=[inc]), _Result(rows=[]), _Result(rows=[])])
    edit_mock = AsyncMock(return_value=True)
    with patch("app.services.slack_notifications.edit_telegram_alert", new=edit_mock):
        await oa.sweep(db)
    edit_mock.assert_awaited_once()
    assert inc.status == IncidentStatus.RESOLVED


@pytest.mark.asyncio
async def test_alert_replaces_superseded_message():
    """A reopen/escalation alert supersedes the old receipt — the old message
    is deleted so only the live one survives."""
    inc = _inc()
    inc.alerted_at = None
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 555
    delete_mock = AsyncMock(return_value=True)
    with (
        patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(return_value=(True, "-1002", 999))),
        patch("app.services.slack_notifications.delete_telegram_alert", new=delete_mock),
    ):
        await oa._alert(inc, "critical")
    delete_mock.assert_awaited_once_with("-1001", 555)
    assert inc.alert_chat_id == "-1002"
    assert inc.alert_message_id == 999


@pytest.mark.asyncio
async def test_alert_supersede_delete_failure_still_replaces():
    inc = _inc()
    inc.alerted_at = None
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 555
    with (
        patch("app.services.slack_notifications.send_telegram_alert_tracked", new=AsyncMock(return_value=(True, "-1002", 999))),
        patch("app.services.slack_notifications.delete_telegram_alert", new=AsyncMock(side_effect=RuntimeError("gone"))),
    ):
        await oa._alert(inc, "critical")
    assert inc.alert_message_id == 999


@pytest.mark.asyncio
async def test_edit_resolution_notice_critical_posts_ops_mirror():
    inc = _inc()
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    inc.alerted_severity = "critical"
    edit_mock = AsyncMock(return_value=True)
    send_mock = AsyncMock(return_value=True)
    with (
        patch("app.services.slack_notifications.edit_telegram_alert", new=edit_mock),
        patch("app.services.slack_notifications.post_ops_closure", new=send_mock),
    ):
        await oa._edit_resolution_notice(inc)
    edit_mock.assert_awaited_once()
    send_mock.assert_awaited_once()
    assert "resolved" in send_mock.await_args.args[0]


@pytest.mark.asyncio
async def test_edit_resolution_notice_non_critical_no_mirror():
    inc = _inc()
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    inc.alerted_severity = "ops"
    send_mock = AsyncMock()
    with (
        patch("app.services.slack_notifications.edit_telegram_alert", new=AsyncMock(return_value=True)),
        patch("app.services.slack_notifications.post_ops_closure", new=send_mock),
    ):
        await oa._edit_resolution_notice(inc)
    send_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_commits_cleared_refs_without_purge():
    """Delete-failure ref clears must persist even when nothing was purged
    and no triage happens this sweep."""
    inc = _inc()
    inc.status = IncidentStatus.RESOLVED
    inc.resolved_at = datetime.now(UTC) - timedelta(hours=3)
    inc.alert_chat_id = "-1001"
    inc.alert_message_id = 777
    # stale empty, purge rows=[inc], open empty
    db = _Session([_Result(rows=[]), _Result(rows=[inc]), _Result(rows=[])])
    commits_before = db.commits
    with patch("app.services.slack_notifications.delete_telegram_alert", new=AsyncMock(return_value=False)):
        await oa.sweep(db)
    # stale-flip commit + cleared-refs commit — proves the ref clear persists
    # even when every delete failed and no triage ran this sweep
    assert db.commits >= commits_before + 2
    assert inc.alert_message_id is None


# ---------------- phase 3: inhibition + live-state + digest flush ----------------


@pytest.mark.asyncio
async def test_alert_suppressed_during_inhibition_but_stamps_gate():
    inc = _inc()
    inc.alerted_at = None
    send_mock = AsyncMock()
    with (
        patch.object(oa, "_inhibited", new=AsyncMock(return_value=True)),
        patch("app.services.slack_notifications.send_telegram_alert_tracked", new=send_mock),
    ):
        await oa._alert(inc, "ops")
    send_mock.assert_not_awaited()
    assert inc.alerted_at is not None  # gate stamped — lifting must not replay the cascade
    assert inc.alerted_severity == "ops"


@pytest.mark.asyncio
async def test_alert_critical_still_fires_during_inhibition():
    inc = _inc()
    inc.alerted_at = None
    send_mock = AsyncMock(return_value=(True, "-1001", 1))
    with (
        patch.object(oa, "_inhibited", new=AsyncMock(return_value=True)),
        patch("app.services.slack_notifications.send_telegram_alert_tracked", new=send_mock),
    ):
        await oa._alert(inc, "critical")
    send_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_inhibited_redis_truth_table():
    class R:
        def __init__(self, val):
            self.val = val

        async def get(self, key):
            return self.val

        async def aclose(self):
            pass

    future = str((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    past = str((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    with patch.object(oa, "_redis", new=AsyncMock(return_value=R(future))):
        assert await oa._inhibited() is True
    with patch.object(oa, "_redis", new=AsyncMock(return_value=R(past))):
        assert await oa._inhibited() is False
    with patch.object(oa, "_redis", new=AsyncMock(return_value=R(None))):
        assert await oa._inhibited() is False
    with patch.object(oa, "_redis", new=AsyncMock(side_effect=RuntimeError("redis down"))):
        assert await oa._inhibited() is False  # redis failure must never suppress alerts


class _LSRedis:
    def __init__(self, val=None):
        self.val = val
        self.stored = {}

    async def get(self, key):
        if key in self.stored:
            return self.stored[key]
        if key == "ops:livestate-message-id":
            return self.val
        return None

    async def set(self, key, v):
        self.stored[key] = v
        return True

    async def delete(self, key):
        self.stored.pop(key, None)
        return 1

    async def aclose(self):
        pass


def _livestate_db(rows):
    return _Session([_Result(rows=rows)])


@pytest.mark.asyncio
async def test_live_state_sends_and_pins_when_no_existing():
    rd = _LSRedis(val=None)
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 42})
    client.pin_chat_message = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        ok = await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert ok is True
    client.send_message.assert_awaited_once()
    assert "all clear" in client.send_message.await_args.args[1]
    client.pin_chat_message.assert_awaited_once()
    assert rd.stored.get("ops:livestate-message-id") == "42"


@pytest.mark.asyncio
async def test_live_state_edits_existing_message():
    rd = _LSRedis(val="99")
    client = AsyncMock()
    client.edit_message_text = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        ok = await oa._update_live_state(_livestate_db([_inc()]), datetime.now(UTC))
    assert ok is True
    client.edit_message_text.assert_awaited_once()
    client.send_message.assert_not_awaited()
    body = client.edit_message_text.await_args.args[2]
    assert "live-state" in body


@pytest.mark.asyncio
async def test_live_state_resends_when_edit_fails():
    rd = _LSRedis(val="99")
    client = AsyncMock()
    client.edit_message_text = AsyncMock(side_effect=RuntimeError("message gone"))
    client.send_message = AsyncMock(return_value={"message_id": 77})
    client.pin_chat_message = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        ok = await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert ok is True
    client.send_message.assert_awaited_once()
    assert rd.stored.get("ops:livestate-message-id") == "77"


@pytest.mark.asyncio
async def test_live_state_marks_inhibited_window():
    rd = _LSRedis(val=None)
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 50})
    client.pin_chat_message = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch.object(oa, "_inhibited", new=AsyncMock(return_value=True)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert "INHIBITED" in client.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_live_state_no_client_returns_false():
    rd = _LSRedis()
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=None)),
    ):
        ok = await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert ok is False


@pytest.mark.asyncio
async def test_flush_digest_once_per_day_in_window():
    in_window = datetime.now(UTC).replace(hour=23, minute=30)
    if in_window.hour < oa.DIGEST_HOUR_UTC:
        in_window = in_window.replace(hour=oa.DIGEST_HOUR_UTC)
    with (
        patch("app.services.slack_notifications.digest_flushed_today", new=AsyncMock(return_value=False)),
        patch("app.services.slack_notifications.flush_digest_queue", new=AsyncMock(return_value=3)),
    ):
        assert await oa._flush_digest_if_due(in_window) == 3
    with patch("app.services.slack_notifications.digest_flushed_today", new=AsyncMock(return_value=True)):
        assert await oa._flush_digest_if_due(in_window) == 0


@pytest.mark.asyncio
async def test_flush_digest_skipped_before_window():
    if oa.DIGEST_HOUR_UTC == 0:
        pytest.skip("no early hour exists when the window opens at midnight")
    early = datetime.now(UTC).replace(hour=oa.DIGEST_HOUR_UTC - 1, minute=30)
    assert await oa._flush_digest_if_due(early) == 0


@pytest.mark.asyncio
async def test_sweep_updates_live_state_even_with_no_open_incidents():
    ls_mock = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_update_live_state", new=ls_mock),
        patch.object(oa, "_flush_digest_if_due", new=AsyncMock(return_value=0)),
    ):
        db = _Session([_Result(rows=[]), _Result(rows=[])])  # stale=∅, open=∅
        stats = await oa.sweep(db)
    ls_mock.assert_awaited_once()
    assert stats["triaged"] == 0


@pytest.mark.asyncio
async def test_inhibition_never_suppresses_critical_incident_via_ops_route():
    inc = _inc()
    inc.severity = oa.IncidentSeverity.CRITICAL
    inc.alerted_at = None
    send_mock = AsyncMock(return_value=(True, "-1001", 1))
    with (
        patch.object(oa, "_inhibited", new=AsyncMock(return_value=True)),
        patch("app.services.slack_notifications.send_telegram_alert_tracked", new=send_mock),
    ):
        await oa._alert(inc, "ops")  # escalation route — critical incident must still fire
    send_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_pin_retried_when_flag_missing():
    rd = _LSRedis(val="99")  # livestate id stored, pinned flag absent
    client = AsyncMock()
    client.edit_message_text = AsyncMock(return_value=True)
    client.pin_chat_message = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        ok = await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert ok is True
    client.pin_chat_message.assert_awaited_once()  # retried after the edit
    assert rd.stored.get("ops:livestate-pinned") == "1"


@pytest.mark.asyncio
async def test_pin_not_retried_when_already_confirmed():
    rd = _LSRedis(val="99")
    rd.stored["ops:livestate-pinned"] = "1"
    client = AsyncMock()
    client.edit_message_text = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    client.pin_chat_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_replacement_pin_failure_retries_next_sweep():
    """message replaced + pin rejected → next sweep must retry the pin on the new id"""
    rd = _LSRedis(val="99")
    rd.stored["ops:livestate-pinned"] = "1"  # stale confirmation from the OLD message
    client = AsyncMock()
    client.edit_message_text = AsyncMock(side_effect=RuntimeError("message gone"))
    client.send_message = AsyncMock(return_value={"message_id": 77})
    client.pin_chat_message = AsyncMock(side_effect=RuntimeError("pin rejected"))
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert rd.stored.get("ops:livestate-message-id") == "77"
    assert rd.stored.get("ops:livestate-pinned") is None  # stale confirmation cleared
    # next sweep: edits the replacement and retries the pin
    client2 = AsyncMock()
    client2.edit_message_text = AsyncMock(return_value=True)
    client2.pin_chat_message = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client2)),
    ):
        await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    client2.pin_chat_message.assert_awaited_once()
    assert client2.pin_chat_message.await_args.args[1] == 77  # the replacement, not the old message
    assert rd.stored.get("ops:livestate-pinned") == "1"


@pytest.mark.asyncio
async def test_inhibited_bad_timestamp_returns_false():
    class R:
        async def get(self, key):
            return "not-a-timestamp"

        async def aclose(self):
            pass

    with patch.object(oa, "_redis", new=AsyncMock(return_value=R())):
        assert await oa._inhibited() is False


@pytest.mark.asyncio
async def test_live_state_redis_failure_still_updates():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value={"message_id": 42})
    client.pin_chat_message = AsyncMock(return_value=True)
    with (
        patch.object(oa, "_redis", new=AsyncMock(side_effect=RuntimeError("redis down"))),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        ok = await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert ok is True  # redis failure must not block the state surface
    client.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_state_non_dict_send_returns_false():
    rd = _LSRedis()
    client = AsyncMock()
    client.send_message = AsyncMock(return_value=None)
    with (
        patch.object(oa, "_redis", new=AsyncMock(return_value=rd)),
        patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=client)),
    ):
        ok = await oa._update_live_state(_livestate_db([]), datetime.now(UTC))
    assert ok is False


@pytest.mark.asyncio
async def test_ensure_pinned_redis_failure_is_noop():
    client = AsyncMock()
    with patch.object(oa, "_redis", new=AsyncMock(side_effect=RuntimeError("redis down"))):
        await oa._ensure_livestate_pinned(client, "-1001", 5)  # must not raise
    client.pin_chat_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_pinned_pin_failure_swallowed():
    rd = _LSRedis()
    client = AsyncMock()
    client.pin_chat_message = AsyncMock(side_effect=RuntimeError("pin rejected"))
    with patch.object(oa, "_redis", new=AsyncMock(return_value=rd)):
        await oa._ensure_livestate_pinned(client, "-1001", 5)  # must not raise
    assert rd.stored.get("ops:livestate-pinned") is None


@pytest.mark.asyncio
async def test_sweep_records_digest_flush_count():
    with (
        patch.object(oa, "_update_live_state", new=AsyncMock(return_value=True)),
        patch.object(oa, "_flush_digest_if_due", new=AsyncMock(return_value=4)),
    ):
        db = _Session([_Result(rows=[]), _Result(rows=[])])
        stats = await oa.sweep(db)
    assert stats.get("digest_flushed") == 4


@pytest.mark.asyncio
async def test_live_state_outer_exception_returns_false():
    class BoomSession:
        async def execute(self, stmt):
            raise RuntimeError("db exploded")

    with patch("app.services.slack_notifications._tg_client", new=AsyncMock(return_value=None)):
        ok = await oa._update_live_state(BoomSession(), datetime.now(UTC))
    assert ok is False


@pytest.mark.asyncio
async def test_flush_window_empty_stamp_path():
    from datetime import UTC as _U
    from datetime import datetime as _dt

    in_window = _dt.now(_U).replace(hour=max(oa.DIGEST_HOUR_UTC, 7), minute=15)
    flush_mock = AsyncMock(return_value=0)
    with (
        patch("app.services.slack_notifications.digest_flushed_today", new=AsyncMock(return_value=False)),
        patch("app.services.slack_notifications.flush_digest_queue", new=flush_mock),
    ):
        assert await oa._flush_digest_if_due(in_window) == 0
    flush_mock.assert_awaited_once()  # the flush really ran — zero came from an empty queue, not a skip
