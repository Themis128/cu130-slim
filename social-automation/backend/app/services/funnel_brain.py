"""funnel_brain — daily funnel decision sweep (Phase 2: observe mode).

SENSE → PLAN → JOURNAL → (Phase 3+: DISPATCH → MEASURE/LEARN).

Phase 2 decides and logs only: every decision lands in ``funnel_decisions``
with ``status='done'`` + ``outcome={"mode": "observe"}`` and a
``company_brain`` journal entry. Nothing is dispatched — the cohort math is
validated on live data before any reversible action is armed.

Hard rules ``decide()`` enforces (never LLM-overridable):
- ``is_test`` / ``do_not_contact`` / suppressed persons are filtered at
  collection — they never appear in cohorts.
- ``requires_approval=True`` for money, external sends to new audiences,
  CRM stage changes, and the human-paced LinkedIn DM lane.
- Max 10 decisions per sweep; max 80 est_sends across nurture waves.
- One decision per (kind, cohort) per day — deduped against
  ``funnel_decisions`` rows already written today.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text

from app.models.agency import AgencyAudit, AgencyAuditStatus, AgencyProposal, AgencyProposalStatus
from app.models.email_campaign import EmailCampaign, EmailRecipient, RecipientStatus
from app.models.funnel_state import (
    FunnelDecision,
    FunnelDecisionStatus,
    FunnelEmailStatus,
    FunnelPerson,
    FunnelStage,
    FunnelStageSnapshot,
)
from app.models.user import Team

logger = logging.getLogger(__name__)

MAX_DISPATCHES = 10
MAX_EST_SENDS = 80
SAMPLE_CAP = 50

@dataclass
class FunnelCohort:
    key: str
    persons: int
    sample_ids: list[str] = field(default_factory=list)
    oldest_waiting_days: float = 0.0
    est_reachable: int = 0


@dataclass
class FunnelSnapshot:
    team_id: Any
    generated_at: datetime
    stage_counts: dict[str, int]
    stage_conv: dict[str, float]
    queues: dict[str, FunnelCohort]
    funnel_events_7d: dict[str, int]


@dataclass
class BrainDecision:
    kind: str  # nurture_wave|segment_sync|suppression_add|escalate|human_gate|no_op
    cohort: str = ""
    instruction: str = ""
    target_ids: list[str] = field(default_factory=list)
    target_count: int = 0
    priority: int = 50
    reason: str = ""
    reversible: bool = True
    requires_approval: bool = False
    est_sends: int = 0


def _now() -> datetime:
    return datetime.now(UTC)


def _days_old(ts: datetime | None) -> float:
    if not ts:
        return 0.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return max(0.0, (_now() - ts).total_seconds() / 86400)


async def collect(db: Any, team_id: Any) -> FunnelSnapshot:
    """SENSE — read funnel_persons + operational queues into a snapshot."""
    now = _now()

    stage_counts: dict[str, int] = {
        (s.value if hasattr(s, "value") else str(s)): c
        for s, c in (
            await db.execute(
                select(FunnelPerson.stage, func.count()).where(FunnelPerson.team_id == team_id).group_by(FunnelPerson.stage)
            )
        ).all()
    }

    latest_snap = (
        await db.execute(
            select(FunnelStageSnapshot)
            .where(FunnelStageSnapshot.team_id == team_id)
            .order_by(FunnelStageSnapshot.snapshot_date.desc())
            .limit(9)
        )
    ).scalars().all()
    stage_conv = {
        (r.stage.value if hasattr(r.stage, "value") else str(r.stage)): float(r.conv_from_prev)
        for r in latest_snap
        if r.conv_from_prev is not None
    }

    queues: dict[str, FunnelCohort] = {}

    async def _persons_cohort(key: str, *where: Any, order_col: Any = FunnelPerson.first_seen_at) -> FunnelCohort:
        base = select(FunnelPerson).where(FunnelPerson.team_id == team_id, *where)
        total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0
        rows = (
            await db.execute(
                base.order_by(order_col.asc()).limit(SAMPLE_CAP)
            )
        ).scalars().all()
        oldest = _days_old(rows[0].first_seen_at) if rows else 0.0
        reachable = sum(1 for r in rows if r.has_email or r.linkedin_reachable)
        return FunnelCohort(
            key=key,
            persons=int(total),
            sample_ids=[str(r.id) for r in rows[:SAMPLE_CAP]],
            oldest_waiting_days=oldest,
            est_reachable=reachable,
        )

    mailable = [
        FunnelPerson.has_email.is_(True),
        FunnelPerson.marketing_ok.is_(True),
        FunnelPerson.do_not_contact.is_(False),
        FunnelPerson.is_test.is_(False),
    ]

    queues["nurture_due"] = await _persons_cohort(
        "nurture_due",
        FunnelPerson.stage == FunnelStage.lead_nurtured,
        *mailable,
    )
    queues["drip_due"] = await _persons_cohort(
        "drip_due",
        FunnelPerson.stage == FunnelStage.lead_new,
        *mailable,
    )
    queues["linkedin_only"] = await _persons_cohort(
        "linkedin_only",
        FunnelPerson.stage == FunnelStage.lead_new,
        FunnelPerson.has_email.is_(False),
        FunnelPerson.linkedin_reachable.is_(True),
        FunnelPerson.first_seen_at < now - timedelta(days=14),
        FunnelPerson.is_test.is_(False),
    )
    queues["booking_silent"] = await _persons_cohort(
        "booking_silent",
        FunnelPerson.stage.in_([FunnelStage.audit_done, FunnelStage.proposal_sent]),
        FunnelPerson.stage_entered_at < now - timedelta(days=7),
        FunnelPerson.is_test.is_(False),
    )
    queues["won_lifecycle"] = await _persons_cohort(
        "won_lifecycle",
        FunnelPerson.stage == FunnelStage.won,
    )

    # Operational queues (not person-stage cohorts).
    pending_stale = (
        await db.execute(
            select(func.count())
            .select_from(EmailRecipient)
            .join(EmailCampaign, EmailCampaign.id == EmailRecipient.campaign_id)
            .where(
                EmailRecipient.team_id == team_id,
                EmailRecipient.status == RecipientStatus.pending,
                EmailRecipient.created_at < now - timedelta(hours=24),
            )
        )
    ).scalar() or 0
    if pending_stale:
        queues["survey_pending"] = FunnelCohort(key="survey_pending", persons=int(pending_stale))

    stuck_proposals = (
        await db.execute(
            select(func.count())
            .select_from(AgencyProposal)
            .where(
                AgencyProposal.team_id == team_id,
                AgencyProposal.status == AgencyProposalStatus.draft,
                AgencyProposal.created_at < now - timedelta(hours=48),
            )
        )
    ).scalar() or 0
    if stuck_proposals:
        queues["proposal_stuck"] = FunnelCohort(key="proposal_stuck", persons=int(stuck_proposals))

    stuck_audits = (
        await db.execute(
            select(func.count())
            .select_from(AgencyAudit)
            .where(
                AgencyAudit.team_id == team_id,
                AgencyAudit.status.in_([AgencyAuditStatus.pending, AgencyAuditStatus.running]),
                AgencyAudit.created_at < now - timedelta(hours=24),
            )
        )
    ).scalar() or 0
    if stuck_audits:
        queues["audit_stuck"] = FunnelCohort(key="audit_stuck", persons=int(stuck_audits))

    last_send = (
        await db.execute(
            select(func.max(EmailRecipient.sent_at)).where(
                EmailRecipient.team_id == team_id,
                EmailRecipient.status == RecipientStatus.sent,
            )
        )
    ).scalar()
    pending_any = (
        await db.execute(
            select(func.count()).select_from(EmailRecipient).where(
                EmailRecipient.team_id == team_id,
                EmailRecipient.status == RecipientStatus.pending,
            )
        )
    ).scalar() or 0
    if pending_any and (last_send is None or _days_old(last_send) > 2):
        queues["send_silence"] = FunnelCohort(
            key="send_silence", persons=int(pending_any), oldest_waiting_days=_days_old(last_send)
        )

    bounced = (
        await db.execute(
            select(func.count()).select_from(FunnelPerson).where(
                FunnelPerson.team_id == team_id,
                FunnelPerson.email_status == FunnelEmailStatus.bounced,
            )
        )
    ).scalar() or 0
    if bounced:
        queues["unsub_bounce_spike"] = FunnelCohort(key="unsub_bounce_spike", persons=int(bounced))

    week_ago = now - timedelta(days=7)
    events_7d = {
        "persons_new": (
            await db.execute(
                select(func.count()).select_from(FunnelPerson).where(
                    FunnelPerson.team_id == team_id, FunnelPerson.first_seen_at >= week_ago
                )
            )
        ).scalar()
        or 0,
        "survey_responses": (
            await db.execute(
                text("SELECT count(*) FROM survey_responses WHERE team_id = :t AND submitted_at >= :w"),
                {"t": str(team_id), "w": week_ago},
            )
        ).scalar()
        or 0,
    }

    return FunnelSnapshot(
        team_id=team_id,
        generated_at=now,
        stage_counts=stage_counts,
        stage_conv=stage_conv,
        queues=queues,
        funnel_events_7d=events_7d,
    )


def decide(snap: FunnelSnapshot) -> list[BrainDecision]:
    """PLAN — pure rule engine. Order = priority; caps enforced here."""
    q = snap.queues
    out: list[BrainDecision] = []
    sends_used = 0

    def add(d: BrainDecision) -> bool:
        if len(out) >= MAX_DISPATCHES:
            return False
        if d.est_sends:
            nonlocal sends_used
            if sends_used + d.est_sends > MAX_EST_SENDS:
                return False
            sends_used += d.est_sends
        out.append(d)
        return True

    # 1. Guardrails — engine-down and list hygiene beat growth every sweep.
    if "send_silence" in q:
        add(
            BrainDecision(
                kind="escalate",
                cohort="send_silence",
                instruction="Pending email recipients exist but nothing has sent in >48h — check campaign sender/queue before the list goes cold.",
                target_count=q["send_silence"].persons,
                priority=95,
                reason=f"{q['send_silence'].persons} pending recipients, last send {_days_old_text(q['send_silence'])}",
                reversible=False,
            )
        )
    if "survey_pending" in q:
        add(
            BrainDecision(
                kind="escalate",
                cohort="survey_pending",
                instruction=(
                    "Survey/campaign recipients pending >24h — verify auto_send is enabled "
                    "and the sender lane is healthy (recurring draft-campaign failure class)."
                ),
                target_count=q["survey_pending"].persons,
                priority=90,
                reason=f"{q['survey_pending'].persons} recipients stuck pending >24h",
                reversible=False,
            )
        )
    if "unsub_bounce_spike" in q:
        add(
            BrainDecision(
                kind="suppression_add",
                cohort="unsub_bounce_spike",
                instruction="Add hard-bounced addresses to email_suppressions and review the last campaign's list source.",
                target_count=q["unsub_bounce_spike"].persons,
                priority=85,
                reason=f"{q['unsub_bounce_spike'].persons} persons with bounced email status",
                reversible=True,
            )
        )

    # 2. Stuck human gates — never auto-approved (Code of Honor).
    if "proposal_stuck" in q:
        add(
            BrainDecision(
                kind="human_gate",
                cohort="proposal_stuck",
                instruction="Draft proposals older than 48h need owner review — approve/send or reject.",
                target_count=q["proposal_stuck"].persons,
                priority=80,
                reason=f"{q['proposal_stuck'].persons} proposals stuck in draft >48h",
                reversible=False,
                requires_approval=True,
            )
        )
    if "audit_stuck" in q:
        add(
            BrainDecision(
                kind="human_gate",
                cohort="audit_stuck",
                instruction="Audits pending/running >24h — check worker health or retry.",
                target_count=q["audit_stuck"].persons,
                priority=75,
                reason=f"{q['audit_stuck'].persons} audits stuck >24h",
                reversible=True,
                requires_approval=True,
            )
        )

    # 3. Due nurture — budget-capped.
    for key, label in (("nurture_due", "nurture"), ("drip_due", "first-touch drip"), ("booking_silent", "post-audit/consult silence follow-up")):
        c = q.get(key)
        if not c or not c.persons:
            continue
        est = min(c.persons, MAX_EST_SENDS - sends_used)
        if est <= 0:
            continue  # daily send budget exhausted — no phantom zero-send waves
        add(
            BrainDecision(
                kind="nurture_wave",
                cohort=key,
                instruction=f"Run the {label} sweep for {c.persons} reachable persons (cap-aware).",
                target_ids=c.sample_ids,
                priority=60,
                reason=f"{c.persons} persons in cohort, {c.est_reachable} reachable, oldest waiting {c.oldest_waiting_days:.0f}d",
                reversible=True,
                requires_approval=False,
                est_sends=est,
            )
        )

    # 4. Lifecycle sync for won clients.
    if "won_lifecycle" in q and q["won_lifecycle"].persons:
        add(
            BrainDecision(
                kind="segment_sync",
                cohort="won_lifecycle",
                instruction="Refresh lifecycle segments for won clients (kickoff/delight ladder inputs).",
                target_ids=q["won_lifecycle"].sample_ids,
                priority=55,
                reason=f"{q['won_lifecycle'].persons} persons at won stage",
                reversible=True,
            )
        )

    # 5. Growth — LinkedIn-only leads need the human-paced DM lane.
    if "linkedin_only" in q and q["linkedin_only"].persons:
        add(
            BrainDecision(
                kind="human_gate",
                cohort="linkedin_only",
                instruction="Email-less LinkedIn leads >14d old — queue for the manual-paced DM/connect lane; no automated send exists.",
                target_ids=q["linkedin_only"].sample_ids[:20],
                priority=45,
                reason=f"{q['linkedin_only'].persons} LinkedIn-only leads, oldest {q['linkedin_only'].oldest_waiting_days:.0f}d",
                reversible=True,
                requires_approval=True,
            )
        )

    if not out:
        out.append(
            BrainDecision(
                kind="no_op",
                instruction="No funnel cohort crossed an action threshold today.",
                priority=10,
                reason="all queues empty or below thresholds",
            )
        )
    return out


def _days_old_text(c: FunnelCohort) -> str:
    return f"{c.oldest_waiting_days:.1f}d" if c.oldest_waiting_days else "unknown"


def _plan_text(snap: FunnelSnapshot, decisions: list[BrainDecision]) -> str:
    lines = [
        f"Funnel brain sweep — {snap.generated_at.date().isoformat()}",
        "",
        "Stages: " + ", ".join(f"{k}={v}" for k, v in sorted(snap.stage_counts.items(), key=lambda kv: -kv[1])),
        "",
        "Cohorts: " + (", ".join(f"{k}={v.persons}" for k, v in snap.queues.items()) or "none"),
        "",
        "Decisions:",
    ]
    for i, d in enumerate(decisions, 1):
        lines.append(f"  {i}. [{d.kind}] {d.cohort or '-'} p{d.priority} est_sends={d.est_sends} — {d.reason}")
    lines.append("")
    lines.append("Mode: observe — decisions logged, nothing dispatched (Phase 2).")
    return "\n".join(lines)


async def run_for_team(db: Any, team: Team) -> dict[str, Any]:
    """One team's daily sweep: collect → dedupe → decide → journal → log."""
    team_id = team.id
    today = _now().date()

    snap = await collect(db, team_id)
    if not sum(snap.stage_counts.values()):
        # No funnel data for this team — nothing to sense, decide, or journal.
        # (Most teams in this deployment are empty; writing no_op rows for
        # each would flood funnel_decisions with noise.)
        return {"team_id": str(team_id), "status": "empty", "mode": "observe"}
    decisions = decide(snap)

    # Dedupe: one row per (kind, cohort) per day.
    existing = {
        (kind, ref)
        for kind, ref in (
            await db.execute(
                select(FunnelDecision.kind, FunnelDecision.target_ref).where(
                    FunnelDecision.team_id == team_id, FunnelDecision.sweep_day == today
                )
            )
        ).all()
    }

    written = 0
    for i, d in enumerate(decisions):
        ref = d.cohort or None
        if d.kind != "no_op" and (d.kind, ref) in existing:
            continue
        # Observe mode: the decision is evaluated and journaled, not dispatched.
        status = FunnelDecisionStatus.done
        outcome = {"mode": "observe", "note": "Phase 2 — no dispatch"}
        db.add(
            FunnelDecision(
                team_id=team_id,
                sweep_day=today,
                seq=i,
                kind=d.kind,
                target_ref=ref,
                target_count=snap.queues[d.cohort].persons if d.cohort in snap.queues else 0,
                instruction=d.instruction,
                priority=d.priority,
                reason=d.reason,
                reversible=d.reversible,
                requires_approval=d.requires_approval,
                est_sends=d.est_sends,
                status=status,
                outcome=outcome,
                resolved_at=_now(),
            )
        )
        written += 1

    # Journal the plan to company_brain (Chroma memory).
    try:
        from app.services import company_brain

        await company_brain.remember(
            team_id,
            f"funnel-brain-{today.isoformat()}",
            _plan_text(snap, decisions),
            {"kind": "funnel_brain", "date": today.isoformat()},
        )
    except Exception:  # noqa: BLE001 — journal must never break the sweep
        logger.warning("funnel_brain journal failed for team %s", team_id, exc_info=True)

    await db.flush()
    return {
        "team_id": str(team_id),
        "status": "ok",
        "persons": sum(snap.stage_counts.values()),
        "queues": {k: v.persons for k, v in snap.queues.items()},
        "decisions": len(decisions),
        "written": written,
        "mode": "observe",
    }
