"""Coverage tests for funnel_brain's DB shell — collect(), dispatchers,
run_for_team(), and the plain-language text builders.

test_funnel_brain.py pins the pure decide() rules and the Phase 4 approval
lane; this file exercises the sense/dispatch/journal IO paths against fakes.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.models.funnel_state import FunnelDecision, FunnelDecisionStatus
from app.services import funnel_brain as fb
from app.services.funnel_brain import (
    BrainDecision,
    FunnelCohort,
    FunnelSnapshot,
    _approval_text,
    _days_old_text,
    _plan_text,
    _summary_text,
)


class _Res:
    def __init__(self, v):
        self._v = v

    def all(self):
        return self._v if isinstance(self._v, list) else []

    def scalars(self):
        return self

    def scalar(self):
        v = self._v
        if isinstance(v, list):
            return v[0] if v else None
        return v

    def first(self):
        return self.scalar()


class _SeqDB:
    def __init__(self, results=()):
        self._q = list(results)
        self.added = []
        self.flushed = 0
        self.statements = []

    async def execute(self, stmt, *a, **k):
        self.statements.append(stmt)
        return _Res(self._q.pop(0) if self._q else None)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed += 1


_NOW = datetime.now(UTC)


def _person(**kw):
    base = dict(
        id=uuid.uuid4(),
        first_seen_at=_NOW - timedelta(days=10),
        has_email=True,
        linkedin_reachable=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _collect_results(**over):
    """Ordered canned results for collect()'s db.execute calls.

    Sequence: stage_counts, latest snapshot day, conv rows (only when a
    snapshot day exists), then per cohort (total, reachable, rows), then
    the operational scalars.
    """
    r = {
        "stage_counts": [("lead_new", 5), ("lead_nurtured", 3)],
        "latest_day": date(2026, 12, 1),
        "conv_rows": [("lead_new", 0.5), ("won", None)],
        # 6 cohorts × (total, reachable, rows)
        "cohort_counts": [4, 2, 3, 1, 0, 2],
        "cohort_reachable": [3, 2, 3, 1, 0, 2],
        "cohort_rows": [[_person()], [], [], [_person(has_email=False, linkedin_reachable=True)], [], [_person()]],
        "pending_stale": 2,
        "stuck_proposals": 1,
        "stuck_audits": 0,
        "last_send": _NOW - timedelta(days=3),
        "pending_any": 5,
        "bounced": 2,
        "posts_7d": 3,
        "persons_new": 7,
        "survey_responses": 4,
        "li_lane_stamps": 2,
    }
    r.update(over)
    results = [r["stage_counts"], r["latest_day"]]
    if r["latest_day"]:
        results.append(r["conv_rows"])
    for i in range(6):
        results += [r["cohort_counts"][i], r["cohort_reachable"][i], r["cohort_rows"][i]]
    results += [
        r["li_lane_stamps"],
        r["pending_stale"],
        r["stuck_proposals"],
        r["stuck_audits"],
        r["last_send"],
        r["pending_any"],
        r["bounced"],
        r["posts_7d"],
        r["persons_new"],
        r["survey_responses"],
    ]
    return results


class TestCollect:
    @pytest.mark.asyncio
    async def test_snapshot_assembles_queues_and_events(self):
        db = _SeqDB(_collect_results())
        snap = await fb.collect(db, uuid.uuid4())
        assert snap.stage_counts == {"lead_new": 5, "lead_nurtured": 3}
        assert snap.stage_conv == {"lead_new": 0.5}
        for key in ("nurture_due", "nurture_unenrolled", "drip_due", "linkedin_only", "booking_silent", "won_lifecycle"):
            assert key in snap.queues
        assert snap.queues["nurture_due"].persons == 4
        assert snap.queues["nurture_due"].est_reachable == 3  # full-cohort count, not the sample
        assert snap.queues["linkedin_only"].sample_ids  # rows → ids
        # operational queues
        assert snap.queues["survey_pending"].persons == 2
        assert snap.queues["proposal_stuck"].persons == 1
        assert "audit_stuck" not in snap.queues  # zero → skipped
        assert snap.queues["send_silence"].persons == 5
        assert snap.queues["unsub_bounce_spike"].persons == 2
        assert snap.funnel_events_7d == {"persons_new": 7, "survey_responses": 4}

    @pytest.mark.asyncio
    async def test_linkedin_only_excludes_worked_stamped_persons(self):
        """The connect lane stamps meta_data.linkedin_invite_at /
        linkedin_url_missing — the cohort query must filter both out or
        the human_gate re-flags already-worked leads every sweep."""
        db = _SeqDB(_collect_results())
        await fb.collect(db, uuid.uuid4())
        hits = [s for s in db.statements if "linkedin_invite_at" in str(s.compile().params) and "linkedin_url_missing" in str(s.compile().params)]
        assert hits, "linkedin_only cohort must exclude worked-stamped persons"

    @pytest.mark.asyncio
    async def test_empty_everything(self):
        db = _SeqDB(
            _collect_results(
                stage_counts=[],
                latest_day=None,
                cohort_counts=[0] * 6,
                cohort_reachable=[0] * 6,
                cohort_rows=[[]] * 6,
                pending_stale=0,
                stuck_proposals=0,
                stuck_audits=0,
                last_send=None,
                pending_any=0,
                bounced=0,
                persons_new=0,
                survey_responses=0,
            )
        )
        snap = await fb.collect(db, uuid.uuid4())
        # person cohorts are always present (possibly empty); operational
        # queues only appear when their count is non-zero
        assert set(snap.queues) == {
            "nurture_due",
            "nurture_unenrolled",
            "drip_due",
            "linkedin_only",
            "booking_silent",
            "won_lifecycle",
        }
        assert all(c.persons == 0 for c in snap.queues.values())
        assert snap.funnel_events_7d == {"persons_new": 0, "survey_responses": 0}

    @pytest.mark.asyncio
    async def test_score_counts_and_decision_stats(self):
        results = _collect_results()
        results += [
            [("hot", 2), ("warm", 1)],
            [
                ("nurture_wave", "nurture_due", FunnelDecisionStatus.done, {"mode": "dispatch", "result": {"sent": 0}}),
                ("nurture_wave", "nurture_due", FunnelDecisionStatus.done, {"mode": "dispatch", "result": {"sent": 2}}),
                ("human_gate", "proposal_stuck", FunnelDecisionStatus.proposed, {"mode": "awaiting_approval"}),
            ],
        ]
        snap = await fb.collect(_SeqDB(results), uuid.uuid4())
        assert snap.score_counts == {"hot": 2, "warm": 1}
        stats = snap.decision_stats["nurture_wave:nurture_due"]
        assert stats == {"decisions": 2, "dispatches": 2, "effective": 1, "failed": 0, "awaiting": 0}
        assert snap.decision_stats["human_gate:proposal_stuck"]["awaiting"] == 1

    @pytest.mark.asyncio
    async def test_content_gap_queue_when_zero_posts(self):
        db = _SeqDB(_collect_results(posts_7d=0))
        snap = await fb.collect(db, uuid.uuid4())
        # lead_new=5 from the default stage_counts fixture
        assert snap.queues["content_gap"].persons == 5

    @pytest.mark.asyncio
    async def test_no_content_gap_when_posts_or_no_leads(self):
        db = _SeqDB(_collect_results(posts_7d=3))
        snap = await fb.collect(db, uuid.uuid4())
        assert "content_gap" not in snap.queues
        db2 = _SeqDB(_collect_results(posts_7d=0, stage_counts=[("lead_nurtured", 3)]))
        snap2 = await fb.collect(db2, uuid.uuid4())
        assert "content_gap" not in snap2.queues


class TestDispatchers:
    @pytest.mark.asyncio
    async def test_nurture_delegates_to_nurture_sweep(self, monkeypatch):
        import app.services.nurture_sequence as ns

        fake = AsyncMock(return_value={"sent": 2, "scanned": 9})
        monkeypatch.setattr(ns, "nurture_sweep", fake)
        db = _SeqDB()
        out = await fb._dispatch_nurture(db, uuid.uuid4())
        assert out == {"sent": 2, "scanned": 9}
        fake.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_suppressions_empty(self):
        db = _SeqDB([[]])
        assert await fb._dispatch_suppressions(db, uuid.uuid4()) == {"added": 0, "candidates": 0}

    @pytest.mark.asyncio
    async def test_suppressions_adds_only_new(self):
        db = _SeqDB([["B@X.com ", "a@x.com"], ["a@x.com"]])
        tid = uuid.uuid4()
        out = await fb._dispatch_suppressions(db, tid)
        assert out == {"added": 1, "candidates": 2}
        assert len(db.added) == 1
        sup = db.added[0]
        assert sup.email == "b@x.com" and sup.team_id == tid and sup.reason == "bounce"
        assert db.flushed == 1

    @pytest.mark.asyncio
    async def test_nurture_enroll_links_and_skips(self, monkeypatch):
        import app.services.leads as leads_mod

        p_ok = _person(email="Enroll@X.com", display_name=None, local_lead_id=None)
        p_bad = _person(email="", display_name=None, local_lead_id=None)
        p_err = _person(email="err@x.com", display_name="Err", local_lead_id=None)
        p_done = _person(email="done@x.com", display_name="Done", local_lead_id=uuid.uuid4())
        db = _SeqDB([[p_ok, p_bad, p_err, p_done]])

        async def fake_create_lead(_db, **kw):
            if kw["email"] == "err@x.com":
                raise RuntimeError("dup")
            return SimpleNamespace(id=uuid.uuid4())

        monkeypatch.setattr(leads_mod, "create_lead", fake_create_lead)
        out = await fb._dispatch_nurture_enroll(db, uuid.uuid4())
        assert out["candidates"] == 4
        assert out["linked"] == 2  # p_ok + p_done (fake returns it despite the SQL filter)
        assert out["skipped"] == 2  # empty email + create_lead error
        assert p_ok.local_lead_id is not None
        assert db.flushed == 1

    @pytest.mark.asyncio
    async def test_segment_sync_runs_subprocess(self, monkeypatch):
        class _Proc:
            returncode = 0

            async def communicate(self):
                return (b"sync tail output", None)

        async def fake_exec(*a, **k):
            return _Proc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        out = await fb._dispatch_segment_sync(_SeqDB(), uuid.uuid4())
        assert out == {"rc": 0, "tail": "sync tail output"}

    @pytest.mark.asyncio
    async def test_content_seed_writes_brief(self, monkeypatch):
        import app.services.company_brain as cb

        remember = AsyncMock()
        monkeypatch.setattr(cb, "remember", remember)
        db = _SeqDB(
            [
                [("lead_new", 5), ("lead_nurtured", 3)],  # stage_rows .all()
                date(2026, 12, 1),  # latest snapshot day .scalar()
                [("lead_new", 0.4), ("won", 0.9), ("audit_done", None)],  # conv rows .all()
            ]
        )
        out = await fb._dispatch_content_seed(db, uuid.uuid4())
        assert out["seeded"] is True and out["persons"] == 8
        remember.assert_awaited_once()
        brief = remember.await_args.args[2]
        assert "zero posts" in brief
        assert "Weakest measured link: lead_new" in brief
        assert "lead_new: 5" in brief


class _Team:
    def __init__(self):
        self.id = uuid.uuid4()


def _run_snap() -> FunnelSnapshot:
    return FunnelSnapshot(
        team_id=uuid.uuid4(),
        generated_at=_NOW,
        stage_counts={"lead_new": 2},
        stage_conv={},
        queues={
            "nurture_due": FunnelCohort(key="nurture_due", persons=3, sample_ids=["p1"], est_reachable=2, oldest_waiting_days=1.0),
            "proposal_stuck": FunnelCohort(key="proposal_stuck", persons=1),
        },
        funnel_events_7d={},
    )


@pytest.fixture
def _patched_io(monkeypatch):
    """Stub collect + company_brain + telegram alert; return alert mock."""
    alert = AsyncMock()
    import app.services.company_brain as cb
    import app.services.slack_notifications as sn

    monkeypatch.setattr(cb, "remember", AsyncMock())
    monkeypatch.setattr(sn, "send_telegram_alert", alert)
    # LLM prose polish is covered in test_funnel_brain.py — keep the
    # DB-shell tests on the deterministic path (call_inference would
    # otherwise consume the fake DB's canned execute queue).
    monkeypatch.setattr(settings, "FUNNEL_BRAIN_LLM_ENABLED", False)
    return alert


class TestRunForTeam:
    @pytest.mark.asyncio
    async def test_empty_team_short_circuits(self, monkeypatch):
        empty = FunnelSnapshot(team_id=uuid.uuid4(), generated_at=_NOW, stage_counts={}, stage_conv={}, queues={}, funnel_events_7d={})
        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=empty))
        out = await fb.run_for_team(_SeqDB(), _Team())
        assert out["status"] == "empty" and out["mode"] == "observe"

    @pytest.mark.asyncio
    async def test_dispatch_mode_writes_rows_and_alerts(self, monkeypatch, _patched_io):
        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=_run_snap()))
        fake_dispatch = AsyncMock(return_value={"sent": 2})
        monkeypatch.setitem(fb._DISPATCHERS, "nurture_wave", fake_dispatch)

        stale = FunnelDecision(
            id=uuid.uuid4(),
            team_id=uuid.uuid4(),
            sweep_day=_NOW.date() - timedelta(days=1),
            kind="human_gate",
            target_ref="old_cohort",
            status=FunnelDecisionStatus.proposed,
            outcome={"mode": "awaiting_approval"},
        )
        db = _SeqDB([[], [stale]])  # existing-today → none; stale proposed → [stale]
        out = await fb.run_for_team(db, _Team())

        assert out["status"] == "ok" and out["mode"] == "dispatch"
        assert out["written"] == 2 and out["proposed"] == 1
        assert out["dispatched"] == ["nurture_wave"]
        kinds = {r.kind: r for r in db.added}
        assert kinds["nurture_wave"].status == FunnelDecisionStatus.done
        assert kinds["nurture_wave"].outcome["result"] == {"sent": 2}
        assert kinds["human_gate"].status == FunnelDecisionStatus.proposed
        assert stale.status == FunnelDecisionStatus.expired
        # approval alert carries markup + ntfy actions; summary alert follows
        approval_calls = [c for c in _patched_io.await_args_list if "need your call" in str(c)]
        assert approval_calls, "expected an approval-request alert"
        assert any(c.kwargs.get("reply_markup") for c in _patched_io.await_args_list)

    @pytest.mark.asyncio
    async def test_observe_mode_and_journal_failure_isolated(self, monkeypatch, _patched_io):
        monkeypatch.setattr(settings, "FUNNEL_BRAIN_DISPATCH_ENABLED", False)
        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=_run_snap()))
        import app.services.company_brain as cb

        cb.remember.side_effect = RuntimeError("chroma down")
        db = _SeqDB([[], []])
        out = await fb.run_for_team(db, _Team())
        assert out["mode"] == "observe" and out["dispatched"] == []
        wave = next(r for r in db.added if r.kind == "nurture_wave")
        assert wave.outcome["mode"] == "observe"
        assert wave.status == FunnelDecisionStatus.done

    @pytest.mark.asyncio
    async def test_dispatch_error_marks_failed_and_alerts(self, monkeypatch, _patched_io):
        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=_run_snap()))

        async def boom(_db, _tid):
            raise RuntimeError("sweep exploded")

        monkeypatch.setitem(fb._DISPATCHERS, "nurture_wave", boom)
        db = _SeqDB([[], []])
        out = await fb.run_for_team(db, _Team())
        assert out["dispatch_errors"] == ["nurture_wave"]
        wave = next(r for r in db.added if r.kind == "nurture_wave")
        assert wave.status == FunnelDecisionStatus.failed
        assert "sweep exploded" in wave.outcome["error"]
        assert any("something failed" in str(c) for c in _patched_io.await_args_list)

    @pytest.mark.asyncio
    async def test_dedupe_skips_already_logged(self, monkeypatch, _patched_io):
        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=_run_snap()))
        monkeypatch.setattr(settings, "FUNNEL_BRAIN_DISPATCH_ENABLED", False)
        db = _SeqDB(
            [
                [("nurture_wave", "nurture_due"), ("human_gate", "proposal_stuck")],  # existing today
                [],
            ]
        )
        out = await fb.run_for_team(db, _Team())
        assert out["written"] == 0 and db.added == []

    @pytest.mark.asyncio
    async def test_escalate_decision_files_ops_incident(self, monkeypatch, _patched_io):
        monkeypatch.setattr(fb, "collect", AsyncMock(return_value=_run_snap()))
        monkeypatch.setattr(
            fb,
            "decide",
            lambda _snap: [
                BrainDecision(
                    kind="escalate",
                    cohort="send_silence",
                    instruction="Investigate silent sends",
                    reason="no sends in 3d",
                    priority=95,
                )
            ],
        )
        import app.services.ops_agent as oa

        inc = SimpleNamespace(fingerprint="funnel_send_silence", id=uuid.uuid4())
        report = AsyncMock(return_value=inc)
        monkeypatch.setattr(oa, "report_incident", report)
        db = _SeqDB([[], []])
        out = await fb.run_for_team(db, _Team())
        row = next(r for r in db.added if r.kind == "escalate")
        assert row.status == FunnelDecisionStatus.done
        assert row.outcome["mode"] == "incident"
        assert row.outcome["incident"] == "funnel_send_silence"
        assert row.outcome["incident_id"] == str(inc.id)
        assert report.await_args.kwargs["kind"] == "funnel_send_silence"
        assert out["status"] == "ok"


class TestTextBuilders:
    def test_days_old_text(self):
        assert _days_old_text(FunnelCohort(key="x", persons=1)) == "unknown"
        assert _days_old_text(FunnelCohort(key="x", persons=1, oldest_waiting_days=2.5)) == "2.5d"

    def test_plan_text_modes(self):
        snap = _run_snap()
        decisions = [BrainDecision(kind="nurture_wave", cohort="nurture_due", reason="r", est_sends=3)]
        assert "Mode: dispatch" in _plan_text(snap, decisions, True)
        assert "FUNNEL_BRAIN_DISPATCH_ENABLED=false" in _plan_text(snap, decisions, False)

    def test_summary_text_receipts(self):
        snap = _run_snap()
        decisions = [BrainDecision(kind="nurture_wave", cohort="nurture_due")]
        outcomes = {
            "nurture_wave": {"ok": True, "result": {"sent": 3, "scanned": 10}},
            "suppression_add": {"ok": True, "result": {"added": 2}},
            "segment_sync": {"ok": True, "result": {"rc": 1}},
            "nurture_enroll": {"ok": False, "error": "nope"},
            "content_seed": {"ok": True, "result": {"seeded": True, "persons": 8}},
        }
        text = _summary_text(snap, decisions, outcomes, written=3, today=_NOW.date())
        assert "Nurture sweep: checked 10, sent 3" in text
        assert "added 2 bounced" in text
        assert "finished with issues" in text
        assert "Content seed: funnel-aware brief journaled" in text
        assert "Funnel check" in text

    def test_summary_text_empty_outcomes(self):
        text = _summary_text(_run_snap(), [], {}, written=0, today=_NOW.date())
        assert "all decisions already logged today" in text

    def test_approval_text(self):
        decisions = [BrainDecision(kind="human_gate", cohort="proposal_stuck", reason="2 stuck")]
        text = _approval_text(decisions, _NOW.date())
        assert "need your call" in text and "proposals stuck in draft" in text


class TestOutcomeEffective:
    def test_non_dict_outcome_is_never_effective(self):
        assert fb._outcome_effective("nurture_wave", None) is False  # noqa: SLF001
        assert fb._outcome_effective("nurture_wave", "sent") is False  # noqa: SLF001

    def test_nurture_enroll_requires_a_linked_lead(self):
        assert fb._outcome_effective("nurture_enroll", {"mode": "dispatch", "result": {"linked": 2}}) is True  # noqa: SLF001
        assert fb._outcome_effective("nurture_enroll", {"mode": "dispatch", "result": {"linked": 0}}) is False  # noqa: SLF001

    def test_unknown_dispatch_kind_falls_back_to_result_truthiness(self):
        assert fb._outcome_effective("future_kind", {"mode": "dispatch", "result": {"x": 1}}) is True  # noqa: SLF001
        assert fb._outcome_effective("future_kind", {"mode": "dispatch", "result": {}}) is False  # noqa: SLF001


class TestDecisionStatsExtras:
    @pytest.mark.asyncio
    async def test_failed_and_awaiting_rows_are_counted(self):
        results = _collect_results()
        results += [
            [("hot", 1)],
            [
                ("nurture_wave", "nurture_due", FunnelDecisionStatus.failed, None),
                ("segment_sync", "-", FunnelDecisionStatus.done, {"mode": "dispatch", "error": "rc=1"}),
                ("human_gate", "proposal_stuck", FunnelDecisionStatus.proposed, None),
            ],
        ]
        snap = await fb.collect(_SeqDB(results), uuid.uuid4())
        assert snap.decision_stats["nurture_wave:nurture_due"]["failed"] == 1
        assert snap.decision_stats["segment_sync:-"]["failed"] == 1
        assert snap.decision_stats["human_gate:proposal_stuck"]["awaiting"] == 1

    def test_decision_stats_kind_aggregates_only_matching_prefix(self):
        snap = _run_snap()
        snap.decision_stats = {
            "nurture_wave:nurture_due": {"decisions": 2, "dispatches": 2, "effective": 1, "failed": 0, "awaiting": 0},
            "nurture_wave:drip_due": {"decisions": 1, "dispatches": 1, "effective": 0, "failed": 1, "awaiting": 0},
            "human_gate:proposal_stuck": {"decisions": 3, "dispatches": 0, "effective": 0, "failed": 0, "awaiting": 3},
        }
        total = fb._decision_stats_kind(snap, "nurture_wave")  # noqa: SLF001
        assert total == {"decisions": 3, "dispatches": 3, "effective": 1, "failed": 1, "awaiting": 0}

    def test_plan_text_renders_score_tiers_and_prior_dispatches(self):
        snap = _run_snap()
        snap.score_counts = {"hot": 2, "warm": 3}
        snap.decision_stats = {"nurture_wave:nurture_due": {"dispatches": 4, "effective": 1}}
        text = _plan_text(snap, [], True)
        assert "Score tiers: hot=2, warm=3" in text
        assert "Prior decisions (14d): 1/4 dispatches effective" in text
