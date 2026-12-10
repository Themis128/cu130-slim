"""Unit tests for funnel_brain.decide — the pure rule engine.

Cohort collection hits the DB and is covered by the live observe-mode
sweep; here we pin decision ordering, caps, and approval flags — the
contract Phase 3 dispatch will rely on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus
from app.services import funnel_brain as fb
from app.services.funnel_brain import (
    MAX_DISPATCHES,
    MAX_EST_SENDS,
    BrainDecision,
    FunnelCohort,
    FunnelSnapshot,
    _decision_outcome,
    _decision_status,
    _learned_noop,
    _learned_noop_kind,
    _outcome_effective,
    approval_markup,
    approval_ntfy_actions,
    decide,
    decision_action_urls,
    make_decision_action_token,
    resolve_decision,
    verify_decision_action_token,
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

    def test_linkedin_only_lane_active_is_silent(self):
        # While the automated invite lane is draining the cohort at
        # platform-safe pace there is no human action to take — the old
        # daily ceremonial human_gate was pure alert fatigue.
        snap = _snap({"linkedin_only": _cohort("linkedin_only", 40)})
        snap.lane_activity["linkedin_invites_7d"] = 3
        out = decide(snap)
        assert not [d for d in out if d.cohort == "linkedin_only"]

    def test_linkedin_only_lane_stalled_escalates(self):
        # Zero stamps in 7d while leads wait = the lane itself is broken;
        # escalate with an instruction that points at the lane, not at
        # manual follow-up the approval button can't perform.
        snap = _snap({"linkedin_only": _cohort("linkedin_only", 40)})
        out = decide(snap)
        li = next(d for d in out if d.cohort == "linkedin_only")
        # escalate, not human_gate: the incident IS the action — the
        # ops-agent RCA loop picks it up, nothing waits on the approval lane.
        assert li.kind == "escalate" and li.requires_approval is False
        assert "invite lane" in li.instruction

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


class TestMeasureLearn:
    """Phase 5: prior outcomes feed back into decide()."""

    def test_nurture_wave_zero_effect_streak_escalates(self):
        snap = _snap({"nurture_due": _cohort("nurture_due", 12)})
        snap.decision_stats = {"nurture_wave:nurture_due": {"decisions": 3, "dispatches": 3, "effective": 0}}
        out = decide(snap)
        esc = next(d for d in out if d.kind == "escalate" and d.cohort == "nurture_due")
        assert "learned" in esc.reason
        assert all(not (d.kind == "nurture_wave" and d.cohort == "nurture_due") for d in out)

    def test_nurture_wave_effective_history_keeps_dispatch(self):
        snap = _snap({"nurture_due": _cohort("nurture_due", 12)})
        snap.decision_stats = {"nurture_wave:nurture_due": {"decisions": 4, "dispatches": 3, "effective": 1}}
        out = decide(snap)
        assert any(d.kind == "nurture_wave" and d.cohort == "nurture_due" for d in out)

    def test_nurture_wave_learning_aggregates_shared_executor_cohorts(self):
        snap = _snap({"drip_due": _cohort("drip_due", 8)})
        snap.decision_stats = {
            "nurture_wave:nurture_due": {"decisions": 2, "dispatches": 2, "effective": 0},
            "nurture_wave:drip_due": {"decisions": 1, "dispatches": 1, "effective": 0},
        }
        assert _learned_noop_kind(snap, "nurture_wave") is True
        out = decide(snap)
        assert any(d.kind == "escalate" and d.cohort == "drip_due" for d in out)
        assert all(d.kind != "nurture_wave" for d in out)

    def test_suppression_zero_effect_streak_escalates(self):
        snap = _snap({"unsub_bounce_spike": _cohort("unsub_bounce_spike", 4)})
        snap.decision_stats = {"suppression_add:unsub_bounce_spike": {"decisions": 3, "dispatches": 3, "effective": 0}}
        out = decide(snap)
        assert any(d.kind == "escalate" and d.cohort == "unsub_bounce_spike" for d in out)
        assert all(d.kind != "suppression_add" for d in out)

    def test_segment_sync_zero_effect_streak_escalates(self):
        snap = _snap({"won_lifecycle": _cohort("won_lifecycle", 2)})
        snap.decision_stats = {"segment_sync:won_lifecycle": {"decisions": 3, "dispatches": 3, "effective": 0}}
        out = decide(snap)
        assert any(d.kind == "escalate" and d.cohort == "won_lifecycle" for d in out)
        assert all(d.kind != "segment_sync" for d in out)

    def test_outcome_effective_by_kind(self):
        assert _outcome_effective("nurture_wave", {"mode": "dispatch", "result": {"sent": 1}}) is True
        assert _outcome_effective("nurture_wave", {"mode": "dispatch", "result": {"sent": 0}}) is False
        assert _outcome_effective("suppression_add", {"mode": "dispatch", "result": {"added": 2}}) is True
        assert _outcome_effective("segment_sync", {"mode": "dispatch", "result": {"rc": 0}}) is True
        assert _outcome_effective("segment_sync", {"mode": "dispatch", "result": {"rc": 1}}) is False
        assert _outcome_effective("human_gate", {"mode": "acknowledged"}) is True
        assert _outcome_effective("nurture_wave", {"mode": "observe"}) is False
        assert _outcome_effective("nurture_wave", {"mode": "dispatch", "error": "boom"}) is False

    def test_learned_noop_needs_three_dispatches(self):
        snap = _snap()
        snap.decision_stats = {"nurture_wave:nurture_due": {"dispatches": 2, "effective": 0}}
        assert _learned_noop(snap, "nurture_wave", "nurture_due") is False
        snap.decision_stats["nurture_wave:nurture_due"]["dispatches"] = 3
        assert _learned_noop(snap, "nurture_wave", "nurture_due") is True


class TestDecisionShape:
    def test_sample_ids_capped_upstream(self):
        # SAMPLE_CAP enforcement lives in collect(); decide must carry ids through
        snap = _snap({"nurture_due": _cohort("nurture_due", 3, sample_ids=["a", "b", "c"])})
        out = decide(snap)
        wave = next(d for d in out if d.cohort == "nurture_due")
        assert wave.target_ids == ["a", "b", "c"]

    def test_brain_decision_defaults(self):
        d = BrainDecision(kind="no_op")
        assert d.priority == 50 and d.reversible is True and d.est_sends == 0


class TestPhase3Outcome:
    """Pin the Phase 3 outcome/status mapping run_for_team writes."""

    def test_dispatched_kind_marks_done_with_result(self):
        d = BrainDecision(kind="nurture_wave", cohort="nurture_due")
        out = {"nurture_wave": {"ok": True, "result": {"sent": 3}}}
        outcome = _decision_outcome(d, True, out)
        assert outcome["mode"] == "dispatch" and outcome["result"] == {"sent": 3}
        assert _decision_status(d, outcome) == FunnelDecisionStatus.done

    def test_dispatch_error_marks_failed(self):
        d = BrainDecision(kind="suppression_add", cohort="unsub_bounce_spike")
        out = {"suppression_add": {"ok": False, "error": "db gone"}}
        outcome = _decision_outcome(d, True, out)
        assert _decision_status(d, outcome) == FunnelDecisionStatus.failed

    def test_human_gate_stays_proposed_even_when_dispatch_on(self):
        d = BrainDecision(kind="human_gate", cohort="proposal_stuck", requires_approval=True)
        outcome = _decision_outcome(d, True, {})
        assert outcome["mode"] == "awaiting_approval"
        assert _decision_status(d, outcome) == FunnelDecisionStatus.proposed

    def test_dispatch_disabled_falls_back_to_observe(self):
        d = BrainDecision(kind="nurture_wave", cohort="nurture_due")
        outcome = _decision_outcome(d, False, {})
        assert outcome["mode"] == "observe"
        assert _decision_status(d, outcome) == FunnelDecisionStatus.done

    def test_no_op_gets_no_op_mode(self):
        d = BrainDecision(kind="no_op")
        outcome = _decision_outcome(d, True, {})
        assert outcome["mode"] == "no_op"


class TestNurtureEnroll:
    """Coverage gap: nurtured persons with no Lead row → gated enrollment."""

    def test_unenrolled_cohort_emits_approval_gated_decision(self):
        snap = _snap({"nurture_unenrolled": _cohort("nurture_unenrolled", 109)})
        out = decide(snap)
        enr = next(d for d in out if d.kind == "nurture_enroll")
        assert enr.requires_approval is True and enr.reversible is True
        assert enr.target_count == 109

    def test_enroll_stays_proposed_even_with_dispatcher_registered(self):
        d = BrainDecision(kind="nurture_enroll", cohort="nurture_unenrolled", requires_approval=True)
        outcome = _decision_outcome(d, True, {"nurture_enroll": {"ok": True, "result": {"linked": 5}}})
        assert outcome["mode"] == "awaiting_approval"
        assert _decision_status(d, outcome) == FunnelDecisionStatus.proposed

    def test_empty_unenrolled_cohort_skipped(self):
        snap = _snap({"nurture_unenrolled": _cohort("nurture_unenrolled", 0)})
        out = decide(snap)
        assert all(d.kind != "nurture_enroll" for d in out)


class TestPhase4ApprovalLane:
    """Phase 4: proposed rows resolve through resolve_decision + action tokens."""

    def test_action_token_roundtrip(self):
        did = uuid.uuid4()
        token = make_decision_action_token(did, "approve")
        payload = verify_decision_action_token(token)
        assert payload is not None
        assert payload["did"] == str(did) and payload["act"] == "approve"
        assert verify_decision_action_token(token + "x") is None
        assert verify_decision_action_token("not-a-token") is None

    def test_action_token_expired(self):
        did = uuid.uuid4()
        token = make_decision_action_token(did, "reject", ttl_s=-10)
        assert verify_decision_action_token(token) is None

    def test_decision_action_urls_are_signed(self):
        row = FunnelDecision(id=uuid.uuid4(), kind="nurture_enroll", target_ref="nurture_unenrolled")
        urls = decision_action_urls(row)
        assert urls["approve"].endswith("/funnel/decision-actions/") is False
        assert "/funnel/decision-actions/" in urls["approve"]
        assert "/funnel/decision-actions/" in urls["reject"]
        payload = verify_decision_action_token(urls["approve"].rsplit("/", 1)[-1])
        assert payload is not None and payload["act"] == "approve"

    def test_approval_markup_callback_data(self):
        row = FunnelDecision(id=uuid.uuid4(), kind="human_gate", target_ref="proposal_stuck")
        markup = approval_markup([row])
        buttons = markup["inline_keyboard"][0]
        assert buttons[0]["callback_data"] == f"fd:{row.id}:a"
        assert buttons[1]["callback_data"] == f"fd:{row.id}:r"

    def test_approval_ntfy_actions_mirror_buttons(self):
        row = FunnelDecision(id=uuid.uuid4(), kind="human_gate", target_ref="proposal_stuck")
        actions = approval_ntfy_actions([row])
        assert [a["label"].split()[0] for a in actions] == ["Approve", "Reject"]
        assert all(a["action"] == "http" and a["method"] == "POST" for a in actions)

    def test_approval_ntfy_actions_respect_three_action_cap(self):
        rows = [FunnelDecision(id=uuid.uuid4(), kind="human_gate", target_ref=f"c{i}") for i in range(3)]
        actions = approval_ntfy_actions(rows)
        assert len(actions) == 2  # one approve/reject pair — ntfy allows max 3
        assert actions[0]["label"].startswith("Approve")
        assert actions[1]["label"].startswith("Reject")

    @pytest.mark.asyncio
    async def test_reject_closes_proposed_without_dispatch(self):
        row = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=datetime.now(UTC).date(),
            kind="human_gate",
            target_ref="proposal_stuck",
            status=FunnelDecisionStatus.proposed,
            outcome={"mode": "awaiting_approval"},
        )

        class _DB:
            async def get(self, _model, _id):
                return row

            async def flush(self):
                return None

        out = await resolve_decision(_DB(), row.id, "reject", actor="test")
        assert out.status == FunnelDecisionStatus.rejected
        assert out.outcome["mode"] == "rejected" and out.outcome["rejected_by"] == "test"
        assert out.resolved_at is not None

    @pytest.mark.asyncio
    async def test_approve_human_gate_acknowledges(self):
        row = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=datetime.now(UTC).date(),
            kind="escalate",
            target_ref="send_silence",
            status=FunnelDecisionStatus.proposed,
            outcome={"mode": "awaiting_approval"},
        )

        class _DB:
            async def get(self, _model, _id):
                return row

            async def flush(self):
                return None

        out = await resolve_decision(_DB(), row.id, "approve", actor="test")
        assert out.status == FunnelDecisionStatus.done
        assert out.outcome["mode"] == "acknowledged"

    @pytest.mark.asyncio
    async def test_approve_runs_registered_dispatcher(self, monkeypatch):
        row = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=datetime.now(UTC).date(),
            kind="nurture_enroll",
            target_ref="nurture_unenrolled",
            status=FunnelDecisionStatus.proposed,
            outcome={"mode": "awaiting_approval"},
        )
        calls = []

        async def fake_dispatch(_db, team_id):
            calls.append(team_id)
            return {"linked": 7}

        monkeypatch.setitem(fb._DISPATCHERS, "nurture_enroll", fake_dispatch)

        class _DB:
            async def get(self, _model, _id):
                return row

            async def flush(self):
                return None

        out = await resolve_decision(_DB(), row.id, "approve", actor="test")
        assert calls == [row.team_id]
        assert out.status == FunnelDecisionStatus.done
        assert out.dispatch_ref == "nurture_enroll"
        assert out.outcome["result"] == {"linked": 7}

    @pytest.mark.asyncio
    async def test_approve_dispatch_error_marks_failed(self, monkeypatch):
        row = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=datetime.now(UTC).date(),
            kind="nurture_enroll",
            target_ref="nurture_unenrolled",
            status=FunnelDecisionStatus.proposed,
            outcome={"mode": "awaiting_approval"},
        )

        async def boom(_db, _team_id):
            raise RuntimeError("db gone")

        monkeypatch.setitem(fb._DISPATCHERS, "nurture_enroll", boom)

        class _DB:
            async def get(self, _model, _id):
                return row

            async def flush(self):
                return None

        out = await resolve_decision(_DB(), row.id, "approve", actor="test")
        assert out.status == FunnelDecisionStatus.failed
        assert "db gone" in out.outcome["error"]

    @pytest.mark.asyncio
    async def test_resolve_rejects_non_proposed(self):
        row = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=datetime.now(UTC).date(),
            kind="human_gate",
            status=FunnelDecisionStatus.done,
        )

        class _DB:
            async def get(self, _model, _id):
                return row

        with pytest.raises(ValueError, match="already done"):
            await resolve_decision(_DB(), row.id, "approve", actor="test")


class TestContentSeed:
    def test_content_gap_emits_reversible_seed(self):
        snap = _snap(queues={"content_gap": _cohort("content_gap", persons=12)})
        out = decide(snap)
        d = next(x for x in out if x.kind == "content_seed")
        assert d.cohort == "content_gap"
        assert d.reversible and not d.requires_approval and d.est_sends == 0

    def test_no_content_gap_no_seed(self):
        assert not any(d.kind == "content_seed" for d in decide(_snap()))

    def test_content_seed_counts_as_effective_dispatch(self):
        assert _outcome_effective("content_seed", {"mode": "dispatch", "result": {"seeded": True}})


class TestEscalateIncident:
    def test_escalate_mode_is_incident_not_approval(self):
        d = BrainDecision(kind="escalate", cohort="send_silence", instruction="x", priority=95)
        outcome = _decision_outcome(d, True, {})
        assert outcome["mode"] == "incident"
        assert _decision_status(d, outcome) == FunnelDecisionStatus.done

    @pytest.mark.asyncio
    async def test_incident_filed_with_stable_fingerprint(self, monkeypatch):
        import app.services.ops_agent as oa

        inc = SimpleNamespace(fingerprint="fp-1", id=uuid.uuid4())
        report = AsyncMock(return_value=inc)
        monkeypatch.setattr(oa, "report_incident", report)
        d = BrainDecision(
            kind="escalate",
            cohort="send_silence",
            instruction="Investigate silent sends",
            reason="no sends in 3d",
            priority=95,
        )
        outcome, status = await fb._escalate_incident(None, uuid.uuid4(), d, {"mode": "incident"})  # noqa: SLF001
        assert status == FunnelDecisionStatus.done
        assert outcome["mode"] == "incident"
        assert outcome["incident"] == "fp-1"
        assert outcome["incident_id"] == str(inc.id)
        assert report.await_args.kwargs["kind"] == "funnel_send_silence"
        assert report.await_args.kwargs["severity"] == "ops"

    @pytest.mark.asyncio
    async def test_incident_failure_marks_decision_failed(self, monkeypatch):
        import app.services.ops_agent as oa

        monkeypatch.setattr(oa, "report_incident", AsyncMock(side_effect=RuntimeError("db down")))
        d = BrainDecision(kind="escalate", cohort="send_silence", instruction="x")
        outcome, status = await fb._escalate_incident(None, uuid.uuid4(), d, {"mode": "incident"})  # noqa: SLF001
        assert status == FunnelDecisionStatus.failed
        assert outcome["mode"] == "incident"
        assert "db down" in outcome["error"]


class TestLlmAdjust:
    def test_parse_extracts_json_array(self):
        text = 'Here you go:\n[{"i":0,"instruction":"a","reason":"b"}]\nDone'
        assert fb._llm_text_parse(text, 2) == [{"i": 0, "instruction": "a", "reason": "b"}]  # noqa: SLF001

    def test_parse_rejects_malformed_and_out_of_range(self):
        assert fb._llm_text_parse("no json", 2) == []  # noqa: SLF001
        assert fb._llm_text_parse('[{"i":9,"instruction":"x"}]', 2) == []  # noqa: SLF001

    def test_parse_rejects_invalid_json_and_non_dict_items(self):
        assert fb._llm_text_parse("[not json]", 2) == []  # noqa: SLF001
        assert fb._llm_text_parse("[1, 2, null]", 2) == []  # noqa: SLF001

    @pytest.mark.asyncio
    async def test_disabled_flag_keeps_deterministic_text(self, monkeypatch):
        monkeypatch.setattr(fb.settings, "FUNNEL_BRAIN_LLM_ENABLED", False)
        d = BrainDecision(kind="human_gate", instruction="orig", reason="why")
        await fb._llm_adjust_decisions(None, uuid.uuid4(), _snap(), [d])  # noqa: SLF001
        assert d.instruction == "orig"

    @pytest.mark.asyncio
    async def test_llm_rewrites_text_only_never_rules(self, monkeypatch):
        monkeypatch.setattr(fb.settings, "FUNNEL_BRAIN_LLM_ENABLED", True)

        async def fake_inference(_prompt, **_kw):
            return {"text": '[{"i":0,"instruction":"Friendlier instruction.","reason":"Nicer reason."}]'}

        monkeypatch.setattr("app.services.inference.call_inference", fake_inference)
        d = BrainDecision(
            kind="human_gate",
            cohort="c",
            instruction="orig ins",
            reason="orig why",
            priority=80,
            requires_approval=True,
        )
        await fb._llm_adjust_decisions(None, uuid.uuid4(), _snap(), [d])  # noqa: SLF001
        assert d.instruction == "Friendlier instruction."
        assert d.reason == "Nicer reason."
        assert d.priority == 80 and d.requires_approval is True and d.kind == "human_gate"
