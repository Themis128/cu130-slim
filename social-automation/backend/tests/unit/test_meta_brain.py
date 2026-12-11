"""Unit tests for meta_brain — the supervisor brain.

analyze() and decide() are pure and pinned exhaustively here; collect()
and run_for_team() are covered with mocked async SQLAlchemy sessions.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services import meta_brain as mb
from app.services.meta_brain import (
    DomainState,
    MetaDecision,
    MetaSnapshot,
    analyze,
    decide,
    run_for_team,
)


def _snap(**kw) -> MetaSnapshot:
    base = dict(
        projection_age_min=30.0,
        persons_total=100,
        lead_new=10,
        lead_new_no_email=8,
        nurture_backlog=5,
        invites_7d=3,
        decisions_today=1,
        watchers_failing=[],
        publish_pending=2,
        publish_oldest_age_h=1.0,
        accounts_unhealthy=0,
        suppressed_targets_7d=0,
        suppression_classes={},
        trend_latest_age_h=2.0,
        trend_hot_7d=4,
        recent_meta={},
    )
    base.update(kw)
    return MetaSnapshot(**base)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_hours_old_none(self):
        assert mb._hours_old(None) is None

    def test_hours_old_naive(self):
        ts = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
        assert 1.9 < mb._hours_old(ts) < 2.1

    def test_hours_old_aware(self):
        ts = datetime.now(UTC) - timedelta(hours=4)
        assert 3.9 < mb._hours_old(ts) < 4.1

    def test_hours_old_future_clamps_zero(self):
        ts = datetime.now(UTC) + timedelta(hours=1)
        assert mb._hours_old(ts) == 0.0

    def test_classify_suppression_duplicate_media(self):
        reason = "Skipped: identical media already published to this account within the last 30d"
        assert mb.classify_suppression(reason) == "duplicate-media-30d"

    def test_classify_suppression_duplicate_copy(self):
        assert mb.classify_suppression("Duplicate content: matches published post abc from the last 30 days") == "duplicate-30d"

    def test_cooling_absent(self):
        assert mb._cooling(_snap(), "meta_requeue_sync", 3.0) is False

    def test_cooling_inside_window(self):
        snap = _snap(recent_meta={"meta_requeue_sync": datetime.now(UTC) - timedelta(minutes=30)})
        assert mb._cooling(snap, "meta_requeue_sync", 3.0) is True

    def test_cooling_outside_window(self):
        snap = _snap(recent_meta={"meta_requeue_sync": datetime.now(UTC) - timedelta(hours=5)})
        assert mb._cooling(snap, "meta_requeue_sync", 3.0) is False

    def test_cooling_naive_ts(self):
        snap = _snap(recent_meta={"meta_requeue_sync": datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=30)})
        assert mb._cooling(snap, "meta_requeue_sync", 3.0) is True


# ---------------------------------------------------------------------------
# analyze — pure classification
# ---------------------------------------------------------------------------


class TestAnalyze:
    def test_no_projection_rows_is_starved(self):
        domains = analyze(_snap(projection_age_min=None))
        assert {d.domain: d.status for d in domains}["funnel_projection"] == "starved"

    def test_starved_projection(self):
        domains = analyze(_snap(projection_age_min=200.0))
        d = next(x for x in domains if x.domain == "funnel_projection")
        assert d.status == "starved" and "200min" in d.reason

    def test_degraded_projection(self):
        domains = analyze(_snap(projection_age_min=100.0))
        d = next(x for x in domains if x.domain == "funnel_projection")
        assert d.status == "degraded"

    def test_ok_projection(self):
        domains = analyze(_snap(projection_age_min=10.0))
        d = next(x for x in domains if x.domain == "funnel_projection")
        assert d.status == "ok"

    def test_lane_stalled(self):
        domains = analyze(_snap(lead_new=500, invites_7d=0))
        d = next(x for x in domains if x.domain == "linkedin_lane")
        assert d.status == "stalled" and "500" in d.reason

    def test_lane_ok_when_mass_small(self):
        domains = analyze(_snap(lead_new=10, invites_7d=0))
        d = next(x for x in domains if x.domain == "linkedin_lane")
        assert d.status == "ok"

    def test_lane_ok_when_stamps_present(self):
        domains = analyze(_snap(lead_new=500, invites_7d=5))
        d = next(x for x in domains if x.domain == "linkedin_lane")
        assert d.status == "ok"

    def test_watchers_error(self):
        domains = analyze(_snap(watchers_failing=["a", "b"]))
        d = next(x for x in domains if x.domain == "watchers")
        assert d.status == "error" and "a, b" in d.reason

    def test_watchers_ok(self):
        domains = analyze(_snap())
        d = next(x for x in domains if x.domain == "watchers")
        assert d.status == "ok"

    def test_publish_stalled(self):
        domains = analyze(_snap(publish_pending=5, publish_oldest_age_h=8.0))
        d = next(x for x in domains if x.domain == "publish_pipeline")
        assert d.status == "stalled"

    def test_publish_ok_when_empty(self):
        domains = analyze(_snap(publish_pending=0, publish_oldest_age_h=None))
        d = next(x for x in domains if x.domain == "publish_pipeline")
        assert d.status == "ok"

    def test_publish_ok_when_young(self):
        domains = analyze(_snap(publish_pending=5, publish_oldest_age_h=2.0))
        d = next(x for x in domains if x.domain == "publish_pipeline")
        assert d.status == "ok"

    def test_accounts_degraded(self):
        domains = analyze(_snap(accounts_unhealthy=3))
        d = next(x for x in domains if x.domain == "accounts")
        assert d.status == "degraded"

    def test_accounts_ok(self):
        domains = analyze(_snap(accounts_unhealthy=0))
        d = next(x for x in domains if x.domain == "accounts")
        assert d.status == "ok"

    def test_publish_age_none_with_pending(self):
        # defensive: pending rows but unknown age never stalls
        domains = analyze(_snap(publish_pending=3, publish_oldest_age_h=None))
        d = next(x for x in domains if x.domain == "publish_pipeline")
        assert d.status == "ok"

    def test_publish_suppression_degraded(self):
        domains = analyze(_snap(suppressed_targets_7d=4, suppression_classes={"unverified-percent": 3, "duplicate-30d": 1}))
        d = next(x for x in domains if x.domain == "publish_suppression")
        assert d.status == "degraded"
        assert "unverified-percent=3" in d.reason

    def test_publish_suppression_ok_below_threshold(self):
        domains = analyze(_snap(suppressed_targets_7d=2, suppression_classes={"duplicate-30d": 2}))
        d = next(x for x in domains if x.domain == "publish_suppression")
        assert d.status == "ok"

    def test_trend_none_is_starved(self):
        domains = analyze(_snap(trend_latest_age_h=None, trend_hot_7d=0))
        d = next(x for x in domains if x.domain == "trend_freshness")
        assert d.status == "starved" and "no trend signals" in d.reason

    def test_trend_stale_is_starved(self):
        domains = analyze(_snap(trend_latest_age_h=40.0, trend_hot_7d=2))
        d = next(x for x in domains if x.domain == "trend_freshness")
        assert d.status == "starved" and "40.0h" in d.reason

    def test_trend_fresh_but_cold_is_degraded(self):
        domains = analyze(_snap(trend_latest_age_h=2.0, trend_hot_7d=0))
        d = next(x for x in domains if x.domain == "trend_freshness")
        assert d.status == "degraded" and "zero opportunity" in d.reason

    def test_nurture_backlog_stalled(self):
        domains = analyze(_snap(nurture_backlog=mb.NURTURE_BACKLOG_THRESHOLD))
        d = next(x for x in domains if x.domain == "nurture_lane")
        assert d.status == "stalled"


# ---------------------------------------------------------------------------
# decide — pure decision rules
# ---------------------------------------------------------------------------


def _domains(snap: MetaSnapshot) -> list[DomainState]:
    return analyze(snap)


class TestDecide:
    def test_healthy_system_no_decisions(self):
        snap = _snap()
        assert decide(snap, _domains(snap)) == []

    def test_starved_first_time_auto_requeue(self):
        snap = _snap(projection_age_min=200.0)
        out = decide(snap, _domains(snap))
        assert len(out) == 1
        assert out[0].kind == "meta_requeue_sync" and out[0].auto is True
        assert out[0].priority >= 90

    def test_starved_inside_requeue_cooldown_escalates(self):
        snap = _snap(
            projection_age_min=200.0,
            recent_meta={"meta_requeue_sync": datetime.now(UTC) - timedelta(hours=1)},
        )
        out = decide(snap, _domains(snap))
        assert len(out) == 1
        assert out[0].kind == "meta_starvation" and out[0].auto is False
        assert "infrastructure" in out[0].instruction

    def test_starved_both_cooling_no_decision(self):
        snap = _snap(
            projection_age_min=200.0,
            recent_meta={
                "meta_requeue_sync": datetime.now(UTC) - timedelta(hours=1),
                "meta_starvation": datetime.now(UTC) - timedelta(hours=2),
            },
        )
        assert decide(snap, _domains(snap)) == []

    def test_degraded_projection_no_decision(self):
        snap = _snap(projection_age_min=100.0)
        assert decide(snap, _domains(snap)) == []

    def test_lane_stalled_escalates(self):
        snap = _snap(lead_new=500, invites_7d=0)
        out = decide(snap, _domains(snap))
        kinds = [d.kind for d in out]
        assert "meta_lane_stalled" in kinds
        lane = next(d for d in out if d.kind == "meta_lane_stalled")
        assert lane.auto is False and "lane" in lane.instruction.lower()

    def test_lane_stalled_cooling(self):
        snap = _snap(
            lead_new=500,
            invites_7d=0,
            recent_meta={"meta_lane_stalled": datetime.now(UTC) - timedelta(hours=1)},
        )
        assert not [d for d in decide(snap, _domains(snap)) if d.kind == "meta_lane_stalled"]

    def test_watcher_fail_escalates(self):
        snap = _snap(watchers_failing=["w1", "w2"])
        out = decide(snap, _domains(snap))
        w = next(d for d in out if d.kind == "meta_watcher_fail")
        assert "w1, w2" in w.instruction and w.auto is False

    def test_watcher_fail_cooling(self):
        snap = _snap(
            watchers_failing=["w1"],
            recent_meta={"meta_watcher_fail": datetime.now(UTC) - timedelta(hours=1)},
        )
        assert not [d for d in decide(snap, _domains(snap)) if d.kind == "meta_watcher_fail"]

    def test_publish_stuck_escalates(self):
        snap = _snap(publish_pending=9, publish_oldest_age_h=10.0)
        out = decide(snap, _domains(snap))
        p = next(d for d in out if d.kind == "meta_publish_stuck")
        assert p.auto is False

    def test_publish_stuck_cooling(self):
        snap = _snap(
            publish_pending=9,
            publish_oldest_age_h=10.0,
            recent_meta={"meta_publish_stuck": datetime.now(UTC) - timedelta(hours=1)},
        )
        assert not [d for d in decide(snap, _domains(snap)) if d.kind == "meta_publish_stuck"]

    def test_multiple_domains_multiple_decisions(self):
        snap = _snap(projection_age_min=200.0, lead_new=500, invites_7d=0, watchers_failing=["x"])
        out = decide(snap, _domains(snap))
        kinds = {d.kind for d in out}
        assert {"meta_requeue_sync", "meta_lane_stalled", "meta_watcher_fail"} <= kinds

    def test_suppression_feedback_is_internal_auto_memory(self):
        snap = _snap(suppressed_targets_7d=4, suppression_classes={"unverified-percent": 4})
        out = decide(snap, _domains(snap))
        d = next(x for x in out if x.kind == "meta_suppression_feedback")
        assert d.auto is True and "company_brain" in d.instruction

    def test_suppression_feedback_cooling(self):
        snap = _snap(
            suppressed_targets_7d=4,
            suppression_classes={"unverified-percent": 4},
            recent_meta={"meta_suppression_feedback": datetime.now(UTC) - timedelta(hours=1)},
        )
        assert not [d for d in decide(snap, _domains(snap)) if d.kind == "meta_suppression_feedback"]

    def test_trend_starved_requeues_ingest(self):
        snap = _snap(trend_latest_age_h=None, trend_hot_7d=0)
        out = decide(snap, _domains(snap))
        d = next(x for x in out if x.kind == "meta_requeue_trends")
        assert d.auto is True

    def test_trend_starved_after_requeue_escalates(self):
        snap = _snap(
            trend_latest_age_h=40.0,
            trend_hot_7d=0,
            recent_meta={"meta_requeue_trends": datetime.now(UTC) - timedelta(hours=1)},
        )
        out = decide(snap, _domains(snap))
        d = next(x for x in out if x.kind == "meta_trend_starvation")
        assert d.auto is False

    def test_trend_cold_escalates_without_requeue(self):
        snap = _snap(trend_latest_age_h=2.0, trend_hot_7d=0)
        out = decide(snap, _domains(snap))
        assert "meta_trend_cold" in {d.kind for d in out}
        assert "meta_requeue_trends" not in {d.kind for d in out}

    def test_nurture_stalled_requeues_idempotent_sweep(self):
        snap = _snap(nurture_backlog=mb.NURTURE_BACKLOG_THRESHOLD)
        out = decide(snap, _domains(snap))
        d = next(x for x in out if x.kind == "meta_requeue_nurture")
        assert d.auto is True

    def test_nurture_stalled_after_requeue_escalates(self):
        snap = _snap(
            nurture_backlog=mb.NURTURE_BACKLOG_THRESHOLD,
            recent_meta={"meta_requeue_nurture": datetime.now(UTC) - timedelta(hours=1)},
        )
        out = decide(snap, _domains(snap))
        d = next(x for x in out if x.kind == "meta_nurture_stalled")
        assert d.auto is False


# ---------------------------------------------------------------------------
# execute helpers
# ---------------------------------------------------------------------------


class TestExecute:
    @pytest.mark.asyncio
    async def test_requeue_sync_success(self):
        with patch("app.worker.celery_app.celery_app") as mock_app:
            out = await mb._execute_requeue_sync()
        assert out["mode"] == "dispatch"
        assert set(out["queued"]) == {"run_funnel_sync", "run_funnel_score"}
        assert "error" not in out
        assert mock_app.send_task.call_count == 2

    @pytest.mark.asyncio
    async def test_requeue_sync_broker_down(self):
        with patch("app.worker.celery_app.celery_app") as mock_app:
            mock_app.send_task.side_effect = RuntimeError("broker down")
            out = await mb._execute_requeue_sync()
        assert out.get("error") and out["queued"] == []

    @pytest.mark.asyncio
    async def test_requeue_trends_success(self):
        with patch("app.worker.celery_app.celery_app") as mock_app:
            out = await mb._execute_requeue_trends()
        assert out == {"mode": "dispatch", "queued": ["ingest_trends"]}
        mock_app.send_task.assert_called_once_with("app.worker.tasks.trend_ingest.ingest_trends")

    @pytest.mark.asyncio
    async def test_requeue_nurture_success(self):
        with patch("app.worker.celery_app.celery_app") as mock_app:
            out = await mb._execute_requeue_nurture()
        assert out == {"mode": "dispatch", "queued": ["run_nurture_sweep"]}
        mock_app.send_task.assert_called_once_with("app.worker.tasks.nurture.run_nurture_sweep")

    @pytest.mark.asyncio
    async def test_suppression_feedback_writes_generation_memory(self):
        team_id = uuid.uuid4()
        snap = _snap(suppressed_targets_7d=5, suppression_classes={"unverified-percent": 3, "duplicate-30d": 2})
        with patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)) as remember:
            out = await mb._execute_suppression_feedback(team_id, snap)
        assert out["mode"] == "memory" and out["memory_written"] is True
        assert out["classes"] == {"unverified-percent": 3, "duplicate-30d": 2}
        args = remember.await_args.args
        assert args[0] == team_id and args[1].startswith("meta-suppression-feedback-")
        assert "never invent numeric or money claims" in args[2]
        assert "unverified-percent: 3" in args[2]

    @pytest.mark.asyncio
    async def test_escalation_sends_telegram(self):
        dec = MetaDecision(kind="meta_starvation", instruction="check infra", reason="x", auto=False)
        domains = [DomainState("funnel_projection", "starved", "stale"), DomainState("watchers", "ok", "fine")]
        with patch("app.services.slack_notifications.send_telegram_alert", new=AsyncMock(return_value=True)) as tg:
            out = await mb._execute_escalation(dec, domains)
        assert out == {"mode": "escalated", "telegram_sent": True}
        text = tg.await_args.args[1]
        assert "meta_starvation" in text and "funnel_projection=starved" in text

    @pytest.mark.asyncio
    async def test_escalation_telegram_failure(self):
        dec = MetaDecision(kind="meta_lane_stalled", instruction="x", reason="y", auto=False)
        with patch("app.services.slack_notifications.send_telegram_alert", new=AsyncMock(return_value=False)):
            out = await mb._execute_escalation(dec, [])
        assert out["telegram_sent"] is False


# ---------------------------------------------------------------------------
# summary text
# ---------------------------------------------------------------------------


class TestSummary:
    def test_summary_with_decisions(self):
        snap = _snap(projection_age_min=200.0)
        domains = analyze(snap)
        decs = decide(snap, domains)
        text = mb._summary_text(snap, domains, decs)
        assert "meta-brain sweep" in text
        assert "meta_requeue_sync" in text
        assert "lead_new" in text

    def test_summary_no_decisions(self):
        snap = _snap()
        text = mb._summary_text(snap, analyze(snap), [])
        assert "within tolerance" in text


# ---------------------------------------------------------------------------
# collect — mocked db
# ---------------------------------------------------------------------------


def _execute_result(*, one=None, scalar=None, scalars=None, all_=None):
    res = MagicMock()
    res.one.return_value = one
    res.scalar.return_value = scalar
    if scalars is not None:
        res.scalars.return_value.all.return_value = scalars
    res.all.return_value = all_ or []
    return res


class TestCollect:
    @pytest.mark.asyncio
    async def test_collect_happy_path(self):
        now = datetime.now(UTC)
        db = AsyncMock()
        db.execute.side_effect = [
            # persons aggregate
            _execute_result(one=(789, now - timedelta(minutes=30), 755, 699, 40, 15)),
            # invites 7d scalar
            _execute_result(scalar=15),
            # decisions today scalar
            _execute_result(scalar=2),
            # watcher names
            _execute_result(scalars=["w1"]),
            # publish queue aggregate
            _execute_result(one=(4, now - timedelta(hours=1))),
            # accounts unhealthy
            _execute_result(scalar=2),
            # recent meta rows
            _execute_result(all_=[("meta_requeue_sync", now - timedelta(hours=1))]),
            # suppressed target reasons, grouped
            _execute_result(
                all_=[
                    ("Refusing to publish — unverified numeric claim(s): unverified-percent", 2),
                    ("Duplicate content: matches published post abc123 from the last 30 days", 1),
                ]
            ),
            # latest trend capture + hot classifications
            _execute_result(one=(now - timedelta(hours=3), 5)),
        ]
        snap = await mb.collect(db, uuid.uuid4())
        assert snap.persons_total == 789
        assert snap.lead_new == 755
        assert 29 < snap.projection_age_min < 31
        assert snap.invites_7d == 15
        assert snap.decisions_today == 2
        assert snap.watchers_failing == ["w1"]
        assert snap.publish_pending == 4
        assert 0.9 < snap.publish_oldest_age_h < 1.1
        assert snap.accounts_unhealthy == 2
        assert snap.suppressed_targets_7d == 3
        assert snap.suppression_classes == {"unverified-percent": 2, "duplicate-30d": 1}
        assert 2.9 < snap.trend_latest_age_h < 3.1
        assert snap.trend_hot_7d == 5
        assert "meta_requeue_sync" in snap.recent_meta

    @pytest.mark.asyncio
    async def test_collect_empty_projection(self):
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(0, None, 0, 0, 0, 0)),
            _execute_result(scalar=0),
            _execute_result(scalar=0),
            _execute_result(scalars=[]),
            _execute_result(one=(0, None)),
            _execute_result(scalar=0),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        snap = await mb.collect(db, uuid.uuid4())
        assert snap.projection_age_min is None
        assert snap.publish_oldest_age_h is None
        assert snap.recent_meta == {}

    @pytest.mark.asyncio
    async def test_collect_naive_timestamp(self):
        now = datetime.now(UTC).replace(tzinfo=None)
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(10, now - timedelta(minutes=45), 5, 4, 1, 1)),
            _execute_result(scalar=0),
            _execute_result(scalar=0),
            _execute_result(scalars=[]),
            _execute_result(one=(0, None)),
            _execute_result(scalar=0),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        snap = await mb.collect(db, uuid.uuid4())
        assert 44 < snap.projection_age_min < 46

    @pytest.mark.asyncio
    async def test_collect_none_scalars(self):
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(None, None, None, None, None, None)),
            _execute_result(scalar=None),
            _execute_result(scalar=None),
            _execute_result(scalars=[]),
            _execute_result(one=(None, None)),
            _execute_result(scalar=None),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        snap = await mb.collect(db, uuid.uuid4())
        assert snap.persons_total == 0
        assert snap.lead_new == 0
        assert snap.invites_7d == 0
        assert snap.accounts_unhealthy == 0


# ---------------------------------------------------------------------------
# run_for_team — orchestration
# ---------------------------------------------------------------------------


class TestRunForTeam:
    def _mock_db(self, *, starved: bool):
        now = datetime.now(UTC)
        age = now - timedelta(minutes=200 if starved else 10)
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(100, age, 90, 80, 5, 1)),
            _execute_result(scalar=3),
            _execute_result(scalar=1),
            _execute_result(scalars=[]),
            _execute_result(one=(0, None)),
            _execute_result(scalar=0),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        db.flush = AsyncMock()
        db.add = MagicMock()
        return db

    @pytest.mark.asyncio
    async def test_sweep_healthy_no_decisions(self):
        db = self._mock_db(starved=False)
        team = SimpleNamespace(id=uuid.uuid4())
        with patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)):
            out = await run_for_team(db, team)
        assert out["worst"] == "ok"
        assert out["decisions"] == []
        assert db.add.call_count == 0

    @pytest.mark.asyncio
    async def test_sweep_starved_auto_requeue_done(self):
        db = self._mock_db(starved=True)
        team = SimpleNamespace(id=uuid.uuid4())
        with (
            patch("app.worker.celery_app.celery_app") as mock_app,
            patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)),
        ):
            out = await run_for_team(db, team)
        assert out["worst"] == "starved"
        kinds = [d["kind"] for d in out["decisions"]]
        assert "meta_requeue_sync" in kinds
        status = next(d["status"] for d in out["decisions"] if d["kind"] == "meta_requeue_sync")
        assert status == "done"
        assert mock_app.send_task.call_count == 2
        assert db.add.call_count == len(out["decisions"])

    @pytest.mark.asyncio
    async def test_sweep_starved_requeue_fails(self):
        db = self._mock_db(starved=True)
        team = SimpleNamespace(id=uuid.uuid4())
        with (
            patch("app.worker.celery_app.celery_app") as mock_app,
            patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)),
        ):
            mock_app.send_task.side_effect = RuntimeError("broker down")
            out = await run_for_team(db, team)
        status = next(d["status"] for d in out["decisions"] if d["kind"] == "meta_requeue_sync")
        assert status == "failed"

    @pytest.mark.asyncio
    async def test_sweep_escalation_path(self):
        # lane stalled + watchers failing — two escalations
        now = datetime.now(UTC)
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(500, now - timedelta(minutes=5), 480, 470, 5, 1)),
            _execute_result(scalar=0),  # zero invites — lane stalled
            _execute_result(scalar=1),
            _execute_result(scalars=["w1", "w2"]),
            _execute_result(one=(0, None)),
            _execute_result(scalar=0),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        db.flush = AsyncMock()
        db.add = MagicMock()
        team = SimpleNamespace(id=uuid.uuid4())
        with (
            patch("app.services.slack_notifications.send_telegram_alert", new=AsyncMock(return_value=True)) as tg,
            patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)),
        ):
            out = await run_for_team(db, team)
        kinds = {d["kind"] for d in out["decisions"]}
        assert "meta_lane_stalled" in kinds and "meta_watcher_fail" in kinds
        assert tg.await_count == 2
        assert all(d["status"] == "done" for d in out["decisions"])

    @pytest.mark.asyncio
    async def test_journal_failure_never_breaks_sweep(self):
        db = self._mock_db(starved=False)
        team = SimpleNamespace(id=uuid.uuid4())
        with patch("app.services.company_brain.remember", new=AsyncMock(side_effect=RuntimeError("chroma down"))):
            out = await run_for_team(db, team)
        assert out["worst"] == "ok"

    @pytest.mark.asyncio
    async def test_worst_rank_order(self):
        db = self._mock_db(starved=True)
        team = SimpleNamespace(id=uuid.uuid4())
        with (
            patch("app.worker.celery_app.celery_app"),
            patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)),
        ):
            out = await run_for_team(db, team)
        assert out["domains"]["funnel_projection"] == "starved"
        assert out["worst"] == "starved"


# ---------------------------------------------------------------------------
# worker task wrapper
# ---------------------------------------------------------------------------


class TestWorkerTask:
    def test_run_meta_brain_iterates_teams(self):
        from app.worker.tasks.meta_brain import _run

        team = SimpleNamespace(id=uuid.uuid4())
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [team]
        db.execute = AsyncMock(return_value=result)
        db.add = MagicMock()
        db.commit = AsyncMock()

        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("app.worker.tasks.meta_brain.task_session", return_value=cm),
            patch("app.worker.tasks.meta_brain.run_for_team", new=AsyncMock(return_value={"worst": "ok"})) as rft,
        ):
            import asyncio

            out = asyncio.run(_run())
        assert out["teams"] == 1
        assert out["results"][0]["worst"] == "ok"
        rft.assert_awaited_once()
        artifact = db.add.call_args.args[0]
        assert artifact.action == "meta-brain-sweep"
        assert artifact.resource_type == "sweep"
        assert artifact.meta["worst"] == "ok"
        assert artifact.meta["teams"] == 1

    def test_run_meta_brain_team_failure_isolated(self):
        from app.worker.tasks.meta_brain import _run

        team = SimpleNamespace(id=uuid.uuid4())
        db = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = [team]
        db.execute = AsyncMock(return_value=result)
        db.add = MagicMock()
        db.commit = AsyncMock()

        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=db)
        cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("app.worker.tasks.meta_brain.task_session", return_value=cm),
            patch("app.worker.tasks.meta_brain.run_for_team", new=AsyncMock(side_effect=RuntimeError("boom"))),
        ):
            import asyncio

            out = asyncio.run(_run())
        assert out["results"][0]["status"] == "failed"
        assert "boom" in out["results"][0]["reason"]


class TestAutoBudget:
    @pytest.mark.asyncio
    async def test_auto_budget_exhaustion_marks_proposed(self):
        """Lines 486-487 — when more auto decisions fire than the per-sweep
        budget allows, the overflow is parked proposed/skipped, never acted on."""
        now = datetime.now(UTC)
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(100, now - timedelta(minutes=200), 90, 80, 5, 1)),
            _execute_result(scalar=0),
            _execute_result(scalar=0),
            _execute_result(scalars=[]),
            _execute_result(one=(0, None)),
            _execute_result(scalar=0),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        db.flush = AsyncMock()
        db.add = MagicMock()
        team = SimpleNamespace(id=uuid.uuid4())
        three_autos = [
            MetaDecision(kind="meta_requeue_sync", instruction="x", reason="r", auto=True),
            MetaDecision(kind="meta_requeue_sync", instruction="x", reason="r", auto=True),
            MetaDecision(kind="meta_requeue_sync", instruction="x", reason="r", auto=True),
        ]
        with (
            patch.object(mb, "decide", return_value=three_autos),
            patch("app.worker.celery_app.celery_app"),
            patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)),
        ):
            out = await run_for_team(db, team)
        statuses = [d["status"] for d in out["decisions"]]
        assert statuses == ["done", "done", "proposed"]

    @pytest.mark.asyncio
    async def test_suppression_memory_does_not_consume_requeue_budget(self):
        """Internal company_brain feedback is bounded by its own cooldown, not
        by the anti-flap broker-dispatch budget reserved for task requeues."""
        now = datetime.now(UTC)
        db = AsyncMock()
        db.execute.side_effect = [
            _execute_result(one=(100, now - timedelta(minutes=200), 90, 80, 5, 1)),
            _execute_result(scalar=0),
            _execute_result(scalar=0),
            _execute_result(scalars=[]),
            _execute_result(one=(0, None)),
            _execute_result(scalar=0),
            _execute_result(all_=[]),
            _execute_result(all_=[]),
            _execute_result(one=(datetime.now(UTC) - timedelta(hours=2), 4)),
        ]
        db.flush = AsyncMock()
        db.add = MagicMock()
        team = SimpleNamespace(id=uuid.uuid4())
        decisions = [
            MetaDecision(kind="meta_suppression_feedback", instruction="memory", reason="r", auto=True),
            MetaDecision(kind="meta_requeue_sync", instruction="x", reason="r", auto=True),
            MetaDecision(kind="meta_requeue_sync", instruction="x", reason="r", auto=True),
            MetaDecision(kind="meta_requeue_sync", instruction="x", reason="r", auto=True),
        ]
        with (
            patch.object(mb, "decide", return_value=decisions),
            patch("app.worker.celery_app.celery_app") as mock_app,
            patch("app.services.company_brain.remember", new=AsyncMock(return_value=True)),
        ):
            out = await run_for_team(db, team)
        statuses = [d["status"] for d in out["decisions"]]
        assert statuses == ["done", "done", "done", "proposed"]
        assert mock_app.send_task.call_count == 4
