"""Unit tests for the Phase 4 funnel decision API endpoints.

The endpoints are called directly (dependencies are FastAPI-injected), so a
small fake session is enough — no app/client bootstrapping needed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import funnel as funnel_api
from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus
from app.services.funnel_brain import make_decision_action_token


class _ExecResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    """Minimal AsyncSession stand-in for the decision endpoints."""

    def __init__(self, *, team_id=None, row=None, rows=None):
        self.team_id = team_id or uuid.uuid4()
        self.row = row
        self.rows = rows or []
        self.commits = 0
        self.flushed = 0

    async def scalar(self, _stmt):
        return self.team_id

    async def execute(self, _stmt):
        return _ExecResult(self.rows)

    async def get(self, _model, _id):
        return self.row

    async def flush(self):
        self.flushed += 1

    async def commit(self):
        self.commits += 1


def _proposed(**overrides) -> FunnelDecision:
    base = dict(
        id=uuid.uuid4(),
        team_id=uuid.uuid4(),
        sweep_day=date(2026, 12, 1),
        seq=0,
        kind="human_gate",
        target_ref="proposal_stuck",
        target_count=3,
        instruction="review",
        priority=80,
        reason="stuck",
        reversible=False,
        requires_approval=True,
        est_sends=0,
        status=FunnelDecisionStatus.proposed,
        outcome={"mode": "awaiting_approval"},
        created_at=datetime.now(UTC),
    )
    base.update(overrides)
    return FunnelDecision(**base)


def _admin() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4())


@pytest.mark.asyncio
async def test_list_decisions_returns_payloads():
    row = _proposed()
    db = _FakeDB(rows=[row])
    out = await funnel_api.list_decisions(status=None, limit=50, db=db, user=_admin())
    assert out["decisions"][0]["id"] == str(row.id)
    assert out["decisions"][0]["status"] == "proposed"


@pytest.mark.asyncio
async def test_list_decisions_rejects_unknown_status():
    db = _FakeDB()
    with pytest.raises(HTTPException) as exc:
        await funnel_api.list_decisions(status="bogus", limit=50, db=db, user=_admin())
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_approve_decision_runs_resolve_and_commits():
    row = _proposed(team_id=uuid.uuid4())
    db = _FakeDB(team_id=row.team_id, row=row)
    out = await funnel_api.approve_decision(row.id, body=None, db=db, user=_admin())
    assert out["status"] == "done"
    assert out["outcome"]["mode"] == "acknowledged"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_reject_decision_closes_row():
    row = _proposed(team_id=uuid.uuid4())
    db = _FakeDB(team_id=row.team_id, row=row)
    out = await funnel_api.reject_decision(row.id, body=funnel_api.DecisionActionIn(note="no"), db=db, user=_admin())
    assert out["status"] == "rejected"
    assert out["outcome"]["rejected_by"].startswith("user:")
    assert db.commits == 1


@pytest.mark.asyncio
async def test_approve_decision_wrong_team_is_404():
    row = _proposed(team_id=uuid.uuid4())
    db = _FakeDB(team_id=uuid.uuid4(), row=row)  # admin's team differs
    with pytest.raises(HTTPException) as exc:
        await funnel_api.approve_decision(row.id, body=None, db=db, user=_admin())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_decision_action_token_approves():
    row = _proposed(kind="escalate", target_ref="send_silence")
    token = make_decision_action_token(row.id, "approve")
    db = _FakeDB(row=row)
    out = await funnel_api.decision_action_token(token, db=db)
    assert out["status"] == "done"
    assert out["outcome"]["approved_by"].startswith("ntfy:")
    assert db.commits == 1


@pytest.mark.asyncio
async def test_decision_action_token_rejects_bad_token():
    db = _FakeDB()
    with pytest.raises(HTTPException) as exc:
        await funnel_api.decision_action_token("bad.token", db=db)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_decision_action_token_replay_conflicts():
    row = _proposed(status=FunnelDecisionStatus.done)
    token = make_decision_action_token(row.id, "approve")
    db = _FakeDB(row=row)
    with pytest.raises(HTTPException) as exc:
        await funnel_api.decision_action_token(token, db=db)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_list_decisions_no_team_membership_403():
    db = _FakeDB()
    db.team_id = None  # scalar() returns None → no membership
    with pytest.raises(HTTPException) as exc:
        await funnel_api.list_decisions(status=None, limit=50, db=db, user=_admin())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_resolve_missing_decision_404():
    db = _FakeDB(row=None)
    with pytest.raises(HTTPException) as exc:
        await funnel_api._resolve(uuid.uuid4(), "approve", actor="test", db=db)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_reject_decision_wrong_team_is_404():
    row = _proposed(team_id=uuid.uuid4())
    db = _FakeDB(team_id=uuid.uuid4(), row=row)
    with pytest.raises(HTTPException) as exc:
        await funnel_api.reject_decision(row.id, body=None, db=db, user=_admin())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_decision_action_token_bad_decision_id_401():
    token = make_decision_action_token("not-a-uuid", "approve")
    db = _FakeDB()
    with pytest.raises(HTTPException) as exc:
        await funnel_api.decision_action_token(token, db=db)
    assert exc.value.status_code == 401
