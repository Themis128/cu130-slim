"""Unit tests for app/services/engineering_brain.py — deterministic pieces.

The github rail, LLM polish and DB session are integration surfaces; these
cover the parts that must never regress: the exhaustion gate (the handoff
contract with the ops-agent), delegation dedupe, packet structure, and the
jsonb copy-semantics of mark_delegated.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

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
