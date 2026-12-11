"""Unit tests for app/services/engineering_brain.py — deterministic pieces.

The github rail, LLM polish and DB session are integration surfaces; these
cover the parts that must never regress: the exhaustion gate (the handoff
contract with the ops-agent), delegation dedupe, packet structure, and the
jsonb copy-semantics of mark_delegated.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.ops_incident import IncidentSeverity, IncidentStatus
from app.services import engineering_brain as eb

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)
MIN_AGE = timedelta(minutes=60)


def _incident(**over) -> MagicMock:
    inc = MagicMock()
    inc.fingerprint = "fp" + "0" * 30
    inc.source = "compose-watchdog"
    inc.kind = "container-down"
    inc.target = "social-api"
    inc.title = "social-api exited 137"
    inc.severity = IncidentSeverity.OPS
    inc.status = IncidentStatus.OPEN
    inc.agent_attempts = 0
    inc.recurrence_count = 0
    inc.first_seen = NOW - timedelta(hours=3)
    inc.created_at = inc.first_seen
    inc.last_seen = NOW
    inc.detail = {}
    for k, v in over.items():
        setattr(inc, k, v)
    return inc


# ---------------------------------------------------------------------------
# is_exhausted — the handoff contract
# ---------------------------------------------------------------------------


def test_young_incident_never_exhausted():
    inc = _incident(agent_attempts=5, first_seen=NOW - timedelta(minutes=30))
    assert eb.is_exhausted(inc, NOW, MIN_AGE) is False


def test_ops_agent_attempts_exhaustion():
    inc = _incident(agent_attempts=eb.OPS_AGENT_MAX_ATTEMPTS)
    assert eb.is_exhausted(inc, NOW, MIN_AGE) is True


def test_below_attempt_cap_not_exhausted_for_ops_severity():
    inc = _incident(agent_attempts=eb.OPS_AGENT_MAX_ATTEMPTS - 1)
    assert eb.is_exhausted(inc, NOW, MIN_AGE) is False


def test_critical_lane_exhausts_without_attempts():
    inc = _incident(severity=IncidentSeverity.CRITICAL, agent_attempts=0)
    assert eb.is_exhausted(inc, NOW, MIN_AGE) is True


def test_naive_first_seen_treated_as_utc():
    naive = (NOW - timedelta(hours=3)).replace(tzinfo=None)
    inc = _incident(first_seen=naive, agent_attempts=3)
    assert eb.is_exhausted(inc, NOW, MIN_AGE) is True


def test_missing_timestamps_not_exhausted():
    inc = _incident(first_seen=None, created_at=None, agent_attempts=5)
    assert eb.is_exhausted(inc, NOW, MIN_AGE) is False


# ---------------------------------------------------------------------------
# already_delegated — dedupe lifecycle
# ---------------------------------------------------------------------------


def test_not_delegated_by_default():
    assert eb.already_delegated(_incident()) is None


def test_delegation_detected():
    inc = _incident(detail={"eng_delegation": {"issue_number": 42, "issue_url": "u", "at": "t"}})
    assert eb.already_delegated(inc)["issue_number"] == 42


def test_delegation_without_issue_number_ignored():
    inc = _incident(detail={"eng_delegation": {"at": "t"}})
    assert eb.already_delegated(inc) is None


def test_non_dict_detail_tolerated():
    inc = _incident(detail=None)
    assert eb.already_delegated(inc) is None


# ---------------------------------------------------------------------------
# mark_delegated — jsonb copy-then-set (SQLAlchemy mutation tracking)
# ---------------------------------------------------------------------------


def test_mark_delegated_reassigns_detail_object():
    inc = _incident(detail={"existing": 1})
    original = inc.detail
    eb.mark_delegated(inc, {"number": 7, "url": "http://x/7"})
    assert inc.detail is not original  # reassignment, not mutation
    assert inc.detail["existing"] == 1  # prior keys preserved
    deleg = inc.detail["eng_delegation"]
    assert deleg["issue_number"] == 7
    assert deleg["fingerprint"] == inc.fingerprint
    assert "at" in deleg


# ---------------------------------------------------------------------------
# build_packet — the agent-ready contract
# ---------------------------------------------------------------------------


def test_packet_carries_fingerprint_marker_and_structure():
    inc = _incident()
    title, body = eb.build_packet(inc)
    assert inc.fingerprint in body
    assert body.startswith(f"<!-- eng-brain-fp:{inc.fingerprint} -->")
    for section in ("### Incident", "### Evidence detail", "### What done looks like", "### Pointers"):
        assert section in body
    assert "container-down" in title
    assert len(title) <= 150


def test_packet_uses_rca_hypothesis_when_present():
    inc = _incident(detail={"agent_verdict": {"hypothesis": "oom-killed under media pressure", "summary": "s"}})
    _, body = eb.build_packet(inc)
    assert "oom-killed under media pressure" in body


def test_packet_tolerates_empty_detail():
    inc = _incident(detail={})
    _, body = eb.build_packet(inc)
    assert "unknown — investigate" in body


# ---------------------------------------------------------------------------
# select_candidates — cap and filtering (with a fake async db)
# ---------------------------------------------------------------------------


def test_exhaustion_mirror_constant_matches_ops_agent():
    # The handoff contract: brain's threshold must mirror the ops-agent's
    # MAX_AGENT_ATTEMPTS or incidents fall through the crack between them.
    from app.services import ops_agent

    assert eb.OPS_AGENT_MAX_ATTEMPTS == ops_agent.MAX_AGENT_ATTEMPTS


# ---------------------------------------------------------------------------
# async rails — fake db session + settings + httpx
# ---------------------------------------------------------------------------


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class _Result:
    def __init__(self, rows=None):
        self._rows = rows or []

    def scalars(self):
        return _Scalars(self._rows)


class _Session:
    """AsyncSession stand-in: execute() pops queued results in order."""

    def __init__(self, results):
        self._results = list(results)
        self.commits = 0

    async def execute(self, stmt):
        return self._results.pop(0) if self._results else _Result()

    async def commit(self):
        self.commits += 1


def _settings(**over):
    base = dict(
        ENG_BRAIN_ENABLED=True,
        ENG_BRAIN_MIN_AGE_MINUTES=60,
        ENG_BRAIN_MAX_DELEGATIONS=3,
        ENG_BRAIN_LLM_ENABLED=False,
        ENG_BRAIN_GITHUB_REPO="Themis128/cu130-slim",
        GITHUB_TOKEN="tok",
        DMR_MID_MODEL="m",
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_settings_accessor_returns_settings():
    s = eb._settings()
    assert hasattr(s, "ENG_BRAIN_ENABLED")
    assert hasattr(s, "GITHUB_TOKEN")


# ---------------------------------------------------------------------------
# select_candidates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_select_candidates_filters_and_caps(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_MAX_DELEGATIONS=1))
    exhausted = _incident(agent_attempts=3)
    young = _incident(agent_attempts=3, first_seen=NOW - timedelta(minutes=5))
    delegated = _incident(
        agent_attempts=3,
        detail={"eng_delegation": {"issue_number": 9}},
    )
    db = _Session([_Result(rows=[exhausted, young, delegated])])
    out = await eb.select_candidates(db, NOW)
    assert out == [exhausted]


@pytest.mark.asyncio
async def test_select_candidates_empty(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    db = _Session([_Result(rows=[])])
    assert await eb.select_candidates(db, NOW) == []


# ---------------------------------------------------------------------------
# github rail
# ---------------------------------------------------------------------------


class _HttpResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class _HttpClient:
    """httpx.AsyncClient stand-in recording requests; queue of responses."""

    responses = []
    calls = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, method, url, **kwargs):
        type(self).calls.append((method, url, kwargs))
        if type(self).responses:
            item = type(self).responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return _HttpResp(200, {})


@pytest.fixture(autouse=False)
def _http():
    _HttpClient.responses = []
    _HttpClient.calls = []
    with patch("httpx.AsyncClient", _HttpClient):
        yield _HttpClient


@pytest.mark.asyncio
async def test_gh_request_disabled_without_token(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(GITHUB_TOKEN=""))
    assert await eb._gh_request("GET", "/x") is None


@pytest.mark.asyncio
async def test_gh_request_success_and_http_error(_http, monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    _http.responses = [_HttpResp(201, {"number": 1}), _HttpResp(404, text="nope")]
    ok = await eb._gh_request("POST", "/repos/x/issues", json={})
    assert ok is not None and ok.json()["number"] == 1
    assert await eb._gh_request("GET", "/repos/x/issues/1") is None
    assert _http.calls[0][0] == "POST"


@pytest.mark.asyncio
async def test_gh_request_transport_error(_http, monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    _http.responses = [RuntimeError("conn refused")]
    assert await eb._gh_request("GET", "/x") is None


@pytest.mark.asyncio
async def test_create_issue_parses_number(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    resp = _HttpResp(201, {"number": 42, "html_url": "https://gh/42"})
    with patch.object(eb, "_gh_request", AsyncMock(return_value=resp)) as m:
        issue = await eb.create_issue("t", "b")
    assert issue == {"number": 42, "url": "https://gh/42"}
    assert m.call_args.args[1].endswith("/repos/Themis128/cu130-slim/issues")


@pytest.mark.asyncio
async def test_create_issue_none_on_failure(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    with patch.object(eb, "_gh_request", AsyncMock(return_value=None)):
        assert await eb.create_issue("t", "b") is None


@pytest.mark.asyncio
async def test_close_issue_both_legs_required(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    with patch.object(eb, "_gh_request", AsyncMock(side_effect=[_HttpResp(201), _HttpResp(200)])) as m:
        assert await eb.close_issue(7, "done") is True
    assert m.await_count == 2
    assert m.await_args_list[0].args[1].endswith("/issues/7/comments")
    assert m.await_args_list[1].args[1].endswith("/issues/7")


@pytest.mark.asyncio
async def test_close_issue_comment_failure_short_circuits(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    with patch.object(eb, "_gh_request", AsyncMock(return_value=None)) as m:
        assert await eb.close_issue(7, "done") is False
    assert m.await_count == 1  # never attempted the PATCH


@pytest.mark.asyncio
async def test_close_issue_patch_failure_returns_false(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    with patch.object(eb, "_gh_request", AsyncMock(side_effect=[_HttpResp(201), None])):
        assert await eb.close_issue(7, "done") is False


@pytest.mark.asyncio
async def test_ensure_labels_posts_both(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    with patch.object(eb, "_gh_request", AsyncMock(return_value=_HttpResp(201))) as m:
        await eb.ensure_labels()
    assert m.await_count == 2
    names = [c.kwargs["json"]["name"] for c in m.await_args_list]
    assert names == ["eng-brain", "agent-ready"]


# ---------------------------------------------------------------------------
# llm_polish — advisory-only contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_polish_disabled_returns_packet(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_LLM_ENABLED=False))
    assert await eb.llm_polish(_incident(), "BODY", _Session([])) == "BODY"


@pytest.mark.asyncio
async def test_llm_polish_accepts_valid_rewrite(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_LLM_ENABLED=True))
    inc = _incident()
    polished = f"<!-- eng-brain-fp:{inc.fingerprint} -->\n### Evidence detail\n" + "x" * 500
    with patch("app.services.inference.call_inference", AsyncMock(return_value={"response": polished})):
        out = await eb.llm_polish(inc, "orig", _Session([]))
    assert out == polished


@pytest.mark.asyncio
async def test_llm_polish_rejects_missing_marker(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_LLM_ENABLED=True))
    bad = "### Evidence detail\n" + "x" * 500  # no fingerprint marker
    with patch("app.services.inference.call_inference", AsyncMock(return_value={"response": bad})):
        assert await eb.llm_polish(_incident(), "orig", _Session([])) == "orig"


@pytest.mark.asyncio
async def test_llm_polish_too_short_rejected(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_LLM_ENABLED=True))
    inc = _incident()
    short = f"<!-- eng-brain-fp:{inc.fingerprint} --> ### Evidence detail"
    with patch("app.services.inference.call_inference", AsyncMock(return_value={"response": short})):
        assert await eb.llm_polish(inc, "orig", _Session([])) == "orig"


@pytest.mark.asyncio
async def test_llm_polish_inference_exception_falls_back(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_LLM_ENABLED=True))
    with patch("app.services.inference.call_inference", AsyncMock(side_effect=RuntimeError("llm down"))):
        assert await eb.llm_polish(_incident(), "orig", _Session([])) == "orig"


@pytest.mark.asyncio
async def test_llm_polish_list_response_joined(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_LLM_ENABLED=True))
    inc = _incident()
    parts = [f"<!-- eng-brain-fp:{inc.fingerprint} -->", "### Evidence detail", "y" * 500]
    with patch("app.services.inference.call_inference", AsyncMock(return_value={"response": parts})):
        out = await eb.llm_polish(inc, "orig", _Session([]))
    assert "### Evidence detail" in out


# ---------------------------------------------------------------------------
# reconcile_delegations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_closes_resolved_delegation(monkeypatch):
    inc = _incident(
        status=IncidentStatus.RESOLVED,
        detail={"eng_delegation": {"issue_number": 11, "issue_url": "u"}},
        resolved_at=NOW,
    )
    db = _Session([_Result(rows=[inc])])
    with patch.object(eb, "close_issue", AsyncMock(return_value=True)) as close:
        stats = await eb.reconcile_delegations(db)
    assert stats == {"reconciled": 1, "errors": 0}
    close.assert_awaited_once()
    assert "eng-brain-fp:" in close.await_args.args[1]
    assert inc.detail["eng_delegation"]["closed"] is True
    assert "closed_at" in inc.detail["eng_delegation"]


@pytest.mark.asyncio
async def test_reconcile_skips_already_closed_and_undelegated(monkeypatch):
    closed = _incident(
        status=IncidentStatus.RESOLVED,
        detail={"eng_delegation": {"issue_number": 1, "closed": True}},
    )
    plain = _incident(status=IncidentStatus.RESOLVED)
    db = _Session([_Result(rows=[closed, plain])])
    with patch.object(eb, "close_issue", AsyncMock()) as close:
        stats = await eb.reconcile_delegations(db)
    assert stats == {"reconciled": 0, "errors": 0}
    close.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_close_failure_counts_error(monkeypatch):
    inc = _incident(
        status=IncidentStatus.RESOLVED,
        detail={"eng_delegation": {"issue_number": 3}},
        resolved_at=None,
    )
    db = _Session([_Result(rows=[inc])])
    with patch.object(eb, "close_issue", AsyncMock(return_value=False)):
        stats = await eb.reconcile_delegations(db)
    assert stats == {"reconciled": 0, "errors": 1}
    assert "closed" not in inc.detail["eng_delegation"]


# ---------------------------------------------------------------------------
# sweep — orchestration contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweep_disabled(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(ENG_BRAIN_ENABLED=False))
    out = await eb.sweep(_Session([]))
    assert out["status"] == "disabled"
    assert out["delegated"] == 0


@pytest.mark.asyncio
async def test_sweep_no_token_is_noop(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings(GITHUB_TOKEN=""))
    out = await eb.sweep(_Session([]))
    assert out["status"] == "no-token"
    assert out["skipped_no_token"] == 1


@pytest.mark.asyncio
async def test_sweep_idle_when_no_candidates(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 2, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[]))
    db = _Session([])
    out = await eb.sweep(db)
    assert out["status"] == "idle"
    assert out["reconciled"] == 2
    assert db.commits == 1  # reconcile results committed before idle return


@pytest.mark.asyncio
async def test_sweep_delegates_and_journals(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    inc = _incident(agent_attempts=3)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[inc]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())
    monkeypatch.setattr(eb, "llm_polish", AsyncMock(side_effect=lambda i, b, db: b))
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value={"number": 5, "url": "https://gh/5"}))

    sent = []

    async def _alert(sev, text):
        sent.append((sev, text))
        return True, "", ""

    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert_tracked", _alert)
    remembered = []

    async def _remember(team_id, key, text, meta):
        remembered.append((team_id, key, text))

    monkeypatch.setattr("app.services.company_brain.remember", _remember)

    team = SimpleNamespace(id="team-1")
    db = _Session([_Result(rows=[team])])  # journal Team lookup
    out = await eb.sweep(db)
    assert out["status"] == "ok"
    assert out["delegated"] == 1
    assert out["alerts"] == 1
    assert inc.detail["eng_delegation"]["issue_number"] == 5
    assert sent[0][0] == "ops"  # non-critical severity routes to ops channel
    assert remembered and remembered[0][1].startswith("eng-brain-")
    assert db.commits >= 2  # delegation commit + journal commit


@pytest.mark.asyncio
async def test_sweep_critical_routes_critical_alert(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    inc = _incident(agent_attempts=3, severity=IncidentSeverity.CRITICAL)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[inc]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())
    monkeypatch.setattr(eb, "llm_polish", AsyncMock(side_effect=lambda i, b, db: b))
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value={"number": 6, "url": "u"}))

    sent = []

    async def _alert(sev, text):
        sent.append(sev)
        return True, "", ""

    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert_tracked", _alert)
    monkeypatch.setattr("app.services.company_brain.remember", AsyncMock())
    db = _Session([_Result(rows=[SimpleNamespace(id="t")])])
    out = await eb.sweep(db)
    assert out["delegated"] == 1
    assert sent == ["critical"]


@pytest.mark.asyncio
async def test_sweep_issue_failure_counts_error_not_raise(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    inc = _incident(agent_attempts=3)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[inc]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())
    monkeypatch.setattr(eb, "llm_polish", AsyncMock(side_effect=lambda i, b, db: b))
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value=None))
    out = await eb.sweep(_Session([]))
    assert out["delegated"] == 0
    assert out["errors"] == 1
    assert "eng_delegation" not in (inc.detail or {})


@pytest.mark.asyncio
async def test_sweep_per_incident_exception_isolated(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    bad = _incident(agent_attempts=3)
    good = _incident(agent_attempts=3)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[bad, good]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())

    async def _polish(i, b, db):
        if i is bad:
            raise RuntimeError("packet blew up")
        return b

    monkeypatch.setattr(eb, "llm_polish", _polish)
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value={"number": 8, "url": "u"}))
    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert_tracked", AsyncMock(return_value=(False, "", "")))
    monkeypatch.setattr("app.services.company_brain.remember", AsyncMock())
    db = _Session([_Result(rows=[SimpleNamespace(id="t")])])
    out = await eb.sweep(db)
    assert out["delegated"] == 1
    assert out["errors"] == 1


@pytest.mark.asyncio
async def test_sweep_reconcile_failure_does_not_block(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[]))
    out = await eb.sweep(_Session([]))
    assert out["status"] == "idle"
    assert out["errors"] == 1


@pytest.mark.asyncio
async def test_sweep_alert_failure_keeps_delegation(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    inc = _incident(agent_attempts=3)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[inc]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())
    monkeypatch.setattr(eb, "llm_polish", AsyncMock(side_effect=lambda i, b, db: b))
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value={"number": 9, "url": "u"}))

    async def _alert(sev, text):
        raise RuntimeError("telegram down")

    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert_tracked", _alert)
    out = await eb.sweep(_Session([]))
    assert out["delegated"] == 1
    assert out["alerts"] == 0
    assert inc.detail["eng_delegation"]["issue_number"] == 9


@pytest.mark.asyncio
async def test_sweep_no_team_skips_journal(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    inc = _incident(agent_attempts=3)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[inc]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())
    monkeypatch.setattr(eb, "llm_polish", AsyncMock(side_effect=lambda i, b, db: b))
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value={"number": 10, "url": "u"}))
    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert_tracked", AsyncMock(return_value=(False, "", "")))
    monkeypatch.setattr("app.services.company_brain.remember", AsyncMock())
    db = _Session([_Result(rows=[])])  # Team lookup -> None
    out = await eb.sweep(db)
    assert out["delegated"] == 1  # journal skip must not break the sweep


@pytest.mark.asyncio
async def test_sweep_journal_failure_does_not_break(monkeypatch):
    monkeypatch.setattr(eb, "_settings", lambda: _settings())
    inc = _incident(agent_attempts=3)
    monkeypatch.setattr(eb, "reconcile_delegations", AsyncMock(return_value={"reconciled": 0, "errors": 0}))
    monkeypatch.setattr(eb, "select_candidates", AsyncMock(return_value=[inc]))
    monkeypatch.setattr(eb, "ensure_labels", AsyncMock())
    monkeypatch.setattr(eb, "llm_polish", AsyncMock(side_effect=lambda i, b, db: b))
    monkeypatch.setattr(eb, "create_issue", AsyncMock(return_value={"number": 11, "url": "u"}))
    monkeypatch.setattr("app.services.slack_notifications.send_telegram_alert_tracked", AsyncMock(return_value=(False, "", "")))

    async def _remember(*a, **k):
        raise RuntimeError("chroma down")

    monkeypatch.setattr("app.services.company_brain.remember", _remember)
    db = _Session([_Result(rows=[SimpleNamespace(id="t")])])
    out = await eb.sweep(db)
    assert out["delegated"] == 1  # journal failure is advisory-only


# ---------------------------------------------------------------------------
# celery task shell — wiring proof
# ---------------------------------------------------------------------------


def test_engineering_brain_task_registered_in_celery_app():
    from app.worker import celery_app as ca

    assert "app.worker.tasks.engineering_brain" in ca.celery_app.conf.include
    assert "app.worker.tasks.engineering_brain.engineering_brain_sweep" in ca.celery_app.conf.task_routes
    beat_names = ca.celery_app.conf.beat_schedule
    assert "engineering-brain-sweep" in beat_names
    assert beat_names["engineering-brain-sweep"]["task"] == (
        "app.worker.tasks.engineering_brain.engineering_brain_sweep"
    )


def test_engineering_brain_task_runs_sweep(monkeypatch):
    from app.worker.tasks import engineering_brain as T

    class _Db:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(T, "task_session", lambda: _Db())
    monkeypatch.setattr(T, "run_async", lambda c: asyncio.run(c))

    async def _sweep(db):
        return {"status": "ok", "delegated": 0}

    monkeypatch.setattr("app.services.engineering_brain.sweep", _sweep)

    class _Redis:
        async def set(self, *a):
            return True

        async def aclose(self):
            return None

    monkeypatch.setattr("redis.asyncio.from_url", lambda *a, **k: _Redis())
    out = T.engineering_brain_sweep.run()
    assert out == {"status": "ok", "delegated": 0}


def test_engineering_brain_task_heartbeat_failure_tolerated(monkeypatch):
    from app.worker.tasks import engineering_brain as T

    class _Db:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(T, "task_session", lambda: _Db())
    monkeypatch.setattr(T, "run_async", lambda c: asyncio.run(c))

    async def _sweep(db):
        return {"status": "ok"}

    monkeypatch.setattr("app.services.engineering_brain.sweep", _sweep)

    def _redis_down(*a, **k):
        raise RuntimeError("redis down")

    monkeypatch.setattr("redis.asyncio.from_url", _redis_down)
    out = T.engineering_brain_sweep.run()
    assert out == {"status": "ok"}  # heartbeat failure must not fail the sweep


def test_engineering_brain_task_retries_on_failure(monkeypatch):
    from app.worker.tasks import engineering_brain as T

    def _boom(coro):
        coro.close()
        raise RuntimeError("sweep exploded")

    monkeypatch.setattr(T, "run_async", _boom)
    task = T.engineering_brain_sweep
    retry = MagicMock(side_effect=RuntimeError("retrying"))
    monkeypatch.setattr(task, "retry", retry)
    with pytest.raises(RuntimeError, match="retrying"):
        task.run()
    retry.assert_called_once()
    assert retry.call_args.kwargs["countdown"] == 120
