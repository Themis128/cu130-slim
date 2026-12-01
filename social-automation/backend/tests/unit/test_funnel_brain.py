"""Unit tests for funnel_brain.decide — the pure rule engine.

Cohort collection hits the DB and is covered by the live observe-mode
sweep; here we pin decision ordering, caps, and approval flags — the
contract Phase 3 dispatch will rely on.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.services.funnel_brain import (
    MAX_DISPATCHES,
    MAX_EST_SENDS,
    BrainDecision,
    FunnelCohort,
    FunnelSnapshot,
    decide,
)


def _snap(queues: dict[str, FunnelCohort] | None = None, stage_counts=None) -> FunnelSnapshot:
    return FunnelSnapshot(
        team_id="t",
        generated_at=datetime.now(UTC),
        stage_counts=stage_counts or {"lead_new": 10},
        stage_conv={},
        queues=queues or {},
        funnel_events_7d={},
    )


def _cohort(key: str, persons: int = 5, **kw) -> FunnelCohort:
    return FunnelCohort(key=key, persons=persons, **kw)


class TestOrdering:
    def test_guardrails_beat_growth(self):
        snap = _snap({"send_silence": _cohort("send_silence", 3), "drip_due": _cohort("drip_due", 50)})
        out = decide(snap)
        assert out[0].kind == "escalate" and out[0].cohort == "send_silence"
        assert out[0].priority > out[-1].priority

    def test_human_gates_require_approval(self):
        snap = _snap({"proposal_stuck": _cohort("proposal_stuck", 2)})
        out = decide(snap)
        gate = next(d for d in out if d.cohort == "proposal_stuck")
        assert gate.kind == "human_gate" and gate.requires_approval is True

    def test_linkedin_only_is_human_gate(self):
        snap = _snap({"linkedin_only": _cohort("linkedin_only", 40)})
        out = decide(snap)
        li = next(d for d in out if d.cohort == "linkedin_only")
        assert li.kind == "human_gate" and li.requires_approval is True

    def test_nurture_wave_is_reversible_no_approval(self):
        snap = _snap({"nurture_due": _cohort("nurture_due", 20, est_reachable=15)})
        out = decide(snap)
        wave = next(d for d in out if d.kind == "nurture_wave")
        assert wave.reversible is True and wave.requires_approval is False
        assert wave.est_sends == 20


class TestCaps:
    def test_max_est_sends_enforced(self):
        snap = _snap(
            {
                "nurture_due": _cohort("nurture_due", 60),
                "drip_due": _cohort("drip_due", 60),
                "booking_silent": _cohort("booking_silent", 60),
            }
        )
        out = decide(snap)
        waves = [d for d in out if d.kind == "nurture_wave"]
        assert sum(d.est_sends for d in waves) <= MAX_EST_SENDS
        # 60 + 20 fits the 80 budget; the third cohort gets nothing
        assert [d.est_sends for d in waves] == [60, 20]

    def test_max_dispatches_enforced(self):
        snap = _snap(
            {
                "send_silence": _cohort("send_silence", 1),
                "survey_pending": _cohort("survey_pending", 1),
                "unsub_bounce_spike": _cohort("unsub_bounce_spike", 1),
                "proposal_stuck": _cohort("proposal_stuck", 1),
                "audit_stuck": _cohort("audit_stuck", 1),
                "nurture_due": _cohort("nurture_due", 1),
                "drip_due": _cohort("drip_due", 1),
                "booking_silent": _cohort("booking_silent", 1),
                "won_lifecycle": _cohort("won_lifecycle", 1),
                "linkedin_only": _cohort("linkedin_only", 1),
                "extra": _cohort("extra", 1),
            }
        )
        out = decide(snap)
        assert len(out) <= MAX_DISPATCHES


class TestNoOp:
    def test_empty_queues_yield_no_op(self):
        out = decide(_snap())
        assert len(out) == 1 and out[0].kind == "no_op"

    def test_empty_cohort_skipped(self):
        snap = _snap({"nurture_due": _cohort("nurture_due", 0)})
        out = decide(snap)
        assert all(d.cohort != "nurture_due" for d in out)


class TestSuppression:
    def test_bounce_spike_is_reversible_suppression(self):
        snap = _snap({"unsub_bounce_spike": _cohort("unsub_bounce_spike", 7)})
        out = decide(snap)
        sup = next(d for d in out if d.kind == "suppression_add")
        assert sup.reversible is True and sup.requires_approval is False


class TestDecisionShape:
    def test_sample_ids_capped_upstream(self):
        # SAMPLE_CAP enforcement lives in collect(); decide must carry ids through
        snap = _snap({"linkedin_only": _cohort("linkedin_only", 3, sample_ids=["a", "b", "c"])})
        out = decide(snap)
        li = next(d for d in out if d.cohort == "linkedin_only")
        assert li.target_ids == ["a", "b", "c"]

    def test_brain_decision_defaults(self):
        d = BrainDecision(kind="no_op")
        assert d.priority == 50 and d.reversible is True and d.est_sends == 0
