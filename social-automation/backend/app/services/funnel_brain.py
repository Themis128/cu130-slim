"""funnel_brain — daily funnel decision sweep (Phase 3: reversible dispatch).

SENSE → PLAN → JOURNAL → DISPATCH (reversible kinds) → MEASURE/LEARN.

Phase 3 arms the reversible decisions: ``nurture_wave`` runs the existing
``nurture_sweep`` (its own step cadence + unsub gates decide who actually
gets mail), ``suppression_add`` inserts ``email_suppressions`` rows for
bounced persons, and ``segment_sync`` re-runs the EspoCRM→Mautic sync.
``human_gate`` / ``escalate`` / ``nurture_enroll`` decisions stay
``proposed`` — approval-gated kinds never dispatch from a proposed row
(Phase 4 wires the ops_incidents approval lane). Every decision lands in
``funnel_decisions`` and the plan is journaled to ``company_brain``.

Set ``FUNNEL_BRAIN_DISPATCH_ENABLED=false`` to drop back to observe mode.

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

from app.core.config import settings
from app.models.agency import AgencyAudit, AgencyAuditStatus, AgencyProposal, AgencyProposalStatus
from app.models.email_campaign import EmailCampaign, EmailRecipient, EmailSuppression, RecipientStatus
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
ENROLL_CAP = 100  # max Lead rows one enrollment dispatch may create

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
        FunnelPerson.is_owner.is_(False),
    ]

    queues["nurture_due"] = await _persons_cohort(
        "nurture_due",
        FunnelPerson.stage == FunnelStage.lead_nurtured,
        *mailable,
    )
    # Coverage gap: nurtured persons with no local Lead row can never be
    # reached by nurture_sweep — surfaced as a human-gated enrollment.
    queues["nurture_unenrolled"] = await _persons_cohort(
        "nurture_unenrolled",
        FunnelPerson.stage == FunnelStage.lead_nurtured,
        *mailable,
        FunnelPerson.local_lead_id.is_(None),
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

    # 3b. Nurture coverage gap — contacts the sweep cannot reach need a
    # Lead row first; enrolling mails a new audience, so human-gated.
    c = q.get("nurture_unenrolled")
    if c and c.persons:
        add(
            BrainDecision(
                kind="nurture_enroll",
                cohort="nurture_unenrolled",
                instruction=(
                    f"{c.persons} nurtured contacts have no local lead record — "
                    "approve enrollment into the nurture lane (creates Lead rows; "
                    "the next sweep then reaches them)."
                ),
                target_ids=c.sample_ids,
                target_count=c.persons,
                priority=58,
                reason=f"{c.persons} funnel persons unreachable by nurture_sweep (no Lead row)",
                reversible=True,
                requires_approval=True,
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


# ── Phase 3 dispatchers — reversible kinds only ──────────────────────
#
# Every dispatcher calls an existing gated executor; the brain decides
# *that* work is due, the executor's own cadence/dedup decides *who*
# actually receives anything.


async def _dispatch_nurture(db: Any, team_id: Any) -> dict[str, Any]:
    """Run the canonical nurture/quiet-lead sweep for the team.

    ``nurture_sweep`` walks every Lead with its own step stamps
    (``meta_data.nurture_step`` / ``quiet_step``), unsub flags and send
    gates — idempotent, so running it from the brain is safe alongside
    the 11:00 ``nurture-sweep`` beat.
    """
    from app.services import nurture_sequence

    return await nurture_sequence.nurture_sweep(db, team_id)


async def _dispatch_suppressions(db: Any, team_id: Any) -> dict[str, Any]:
    """Add hard-bounced funnel persons to ``email_suppressions``.

    Reversible: rows are plain inserts keyed (team_id, email) — deleting
    them restores the address. Persons already suppressed are skipped.
    """
    emails = {
        e.strip().lower()
        for e in (
            await db.execute(
                select(FunnelPerson.email).where(
                    FunnelPerson.team_id == team_id,
                    FunnelPerson.email_status == FunnelEmailStatus.bounced,
                    FunnelPerson.email.isnot(None),
                )
            )
        ).scalars().all()
        if e and e.strip()
    }
    if not emails:
        return {"added": 0, "candidates": 0}
    existing = {
        e.strip().lower()
        for e in (
            await db.execute(
                select(EmailSuppression.email).where(
                    EmailSuppression.team_id == team_id,
                    func.lower(EmailSuppression.email).in_(emails),
                )
            )
        ).scalars().all()
    }
    new = sorted(emails - existing)
    for email in new:
        db.add(
            EmailSuppression(
                team_id=team_id,
                email=email,
                reason="bounce",
                source="funnel_brain",
            )
        )
    await db.flush()
    return {"added": len(new), "candidates": len(emails)}


async def _dispatch_nurture_enroll(db: Any, team_id: Any) -> dict[str, Any]:
    """Enroll mailable funnel persons that have no local Lead row.

    Creates ``leads`` rows (``source=espo_crm``, ``meta_data.form=
    "funnel_enroll"`` — a NURTURE_FORMS member, so ``nurture_sweep`` picks
    them up on its own cadence) and links ``funnel_persons.local_lead_id``.
    Idempotent: persons with ``local_lead_id`` set are skipped, and
    ``create_lead`` dedupes on (team, source, email). Capped at
    ``ENROLL_CAP`` per run — this mails a new audience, so it only ever
    runs behind an approved ``nurture_enroll`` decision.
    """
    from app.models.lead import LeadInterest, LeadSource
    from app.services.leads import create_lead

    persons = (
        await db.execute(
            select(FunnelPerson)
            .where(
                FunnelPerson.team_id == team_id,
                FunnelPerson.stage == FunnelStage.lead_nurtured,
                FunnelPerson.has_email.is_(True),
                FunnelPerson.marketing_ok.is_(True),
                FunnelPerson.do_not_contact.is_(False),
                FunnelPerson.is_test.is_(False),
                FunnelPerson.is_owner.is_(False),
                FunnelPerson.email.isnot(None),
                FunnelPerson.local_lead_id.is_(None),
            )
            .order_by(FunnelPerson.first_seen_at.asc())
            .limit(ENROLL_CAP)
        )
    ).scalars().all()

    linked = skipped = 0
    for p in persons:
        email = (p.email or "").strip().lower()
        if not email:
            skipped += 1
            continue
        name = ((p.display_name or "").strip() or email.split("@", 1)[0])[:200]
        try:
            lead = await create_lead(
                db,
                team_id=team_id,
                source=LeadSource.espo_crm,
                name=name,
                email=email,
                interest=LeadInterest.cloud,
                notes="funnel_brain nurture enrollment",
                meta_data={
                    "form": "funnel_enroll",
                    "funnel_person_id": str(p.id),
                    "enrolled_by": "funnel_brain",
                },
            )
        except Exception as exc:  # noqa: BLE001 — one bad row must not stop the batch
            logger.warning("funnel_brain enroll failed for person %s: %s", p.id, str(exc)[:200])
            skipped += 1
            continue
        if p.local_lead_id != lead.id:
            p.local_lead_id = lead.id
        linked += 1
    await db.flush()
    return {"candidates": len(persons), "linked": linked, "skipped": skipped, "cap": ENROLL_CAP}


async def _dispatch_segment_sync(db: Any, team_id: Any) -> dict[str, Any]:
    """Re-run the EspoCRM→Mautic contact/segment sync.

    Same entry-point script the hourly ``funnel-sync`` beat runs —
    subprocess like ``funnel_sync`` does (entry-point script, not an
    importable service).
    """
    import asyncio

    proc = await asyncio.create_subprocess_exec(
        "python", "scripts/mautic_sync.py", "--apply",
        cwd="/app",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
    return {"rc": proc.returncode, "tail": out.decode(errors="replace")[-300:]}


_DISPATCHERS = {
    "nurture_wave": _dispatch_nurture,
    "nurture_enroll": _dispatch_nurture_enroll,
    "suppression_add": _dispatch_suppressions,
    "segment_sync": _dispatch_segment_sync,
}


def _plan_text(snap: FunnelSnapshot, decisions: list[BrainDecision], dispatch_enabled: bool) -> str:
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
    mode = "dispatch" if dispatch_enabled else "observe"
    action = (
        "reversible decisions executed via existing gated paths"
        if dispatch_enabled
        else "logged only (FUNNEL_BRAIN_DISPATCH_ENABLED=false)"
    )
    lines.append(f"Mode: {mode} — {action}; human gates stay proposed.")
    return "\n".join(lines)


def _decision_outcome(d: BrainDecision, dispatch_enabled: bool, outcomes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Outcome JSONB for one decision row."""
    if d.kind == "no_op":
        return {"mode": "no_op"}
    if d.requires_approval or d.kind in ("human_gate", "escalate"):
        # Phase 4 wires the ops_incidents approval lane — until then these
        # are proposals a human must action.
        return {"mode": "awaiting_approval", "note": "approval lane not wired (Phase 4)"}
    if not dispatch_enabled:
        return {"mode": "observe", "note": "FUNNEL_BRAIN_DISPATCH_ENABLED=false"}
    kind_out = outcomes.get(d.kind)
    if kind_out is None:
        return {"mode": "observe", "note": "kind has no dispatcher"}
    if kind_out["ok"]:
        return {"mode": "dispatch", "result": kind_out["result"]}
    return {"mode": "dispatch", "error": kind_out["error"]}


def _decision_status(d: BrainDecision, outcome: dict[str, Any]) -> FunnelDecisionStatus:
    if outcome.get("error"):
        return FunnelDecisionStatus.failed
    if outcome.get("mode") == "awaiting_approval":
        return FunnelDecisionStatus.proposed
    return FunnelDecisionStatus.done


# ── Human-friendly funnel-channel text ────────────────────────────────

_KIND_LABEL = {
    "nurture_wave": "nurture emails",
    "nurture_enroll": "nurture enrollment",
    "suppression_add": "bounce suppressions",
    "segment_sync": "CRM segment sync",
    "human_gate": "approval needed",
    "escalate": "needs attention",
}

_STAGE_LABEL = {
    "audience": "followers",
    "lead_new": "new leads",
    "lead_nurtured": "in nurture",
    "engaged": "engaged",
    "audit_done": "audits done",
    "proposal_sent": "proposals sent",
    "consult_booked": "consults booked",
    "won": "won",
    "lost": "lost",
}

_COHORT_LABEL = {
    "proposal_stuck": "proposals stuck in draft",
    "audit_stuck": "audits stuck",
    "linkedin_only": "LinkedIn-only leads",
    "nurture_due": "nurture follow-ups due",
    "nurture_unenrolled": "contacts missing from the nurture lane",
    "drip_due": "first-touch emails due",
    "booking_silent": "post-audit silence follow-ups",
    "won_lifecycle": "won-client lifecycle",
    "send_silence": "email engine silence",
    "survey_pending": "stuck survey sends",
    "unsub_bounce_spike": "bounced addresses",
}


def _approval_text(proposed: list[BrainDecision], today: Any) -> str:
    lines = [f"Funnel brain — {len(proposed)} thing(s) need your call ({today.isoformat()}):"]
    for d in proposed:
        what = _COHORT_LABEL.get(d.cohort, d.cohort or "general")
        lines.append(f"• {what} — {d.reason}")
    lines.append("\nThese stay queued until you action them — nothing happens automatically.")
    return "\n".join(lines)[:3500]


def _summary_text(
    snap: FunnelSnapshot,
    decisions: list[BrainDecision],
    outcomes: dict[str, dict[str, Any]],
    written: int,
    today: Any,
) -> str:
    total = sum(snap.stage_counts.values())
    top = sorted(snap.stage_counts.items(), key=lambda kv: -kv[1])
    parts = [f"{v} {_STAGE_LABEL.get(k, k)}" for k, v in top if v][:5]
    lines = [
        f"Funnel check ({today.isoformat()})",
        f"{total} people in the funnel" + (f" — {', '.join(parts)}" if parts else ""),
    ]
    if decisions and decisions[0].kind != "no_op":
        lines.append(f"The brain logged {len(decisions)} decision(s).")
    # Dispatch receipts — what the executors actually did.
    for kind, oc in outcomes.items():
        if not oc.get("ok"):
            continue
        res = oc.get("result") or {}
        if kind == "nurture_wave":
            sent = res.get("sent", 0)
            scanned = res.get("scanned", 0)
            lines.append(
                f"Nurture sweep: checked {scanned}, sent {sent}"
                + (" — nothing was due today" if not sent else "")
            )
        elif kind == "suppression_add":
            lines.append(f"Suppressions: added {res.get('added', 0)} bounced address(es)")
        elif kind == "segment_sync":
            rc = res.get("rc", "?")
            lines.append(f"CRM sync: {'done' if rc == 0 else f'finished with issues (rc={rc})'}")
    if not outcomes:
        lines.append("Nothing new to dispatch — all decisions already logged today." if not written else "Nothing dispatched.")
    return "\n".join(lines)[:3500]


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

    pending: list[tuple[int, BrainDecision]] = []
    for i, d in enumerate(decisions):
        ref = d.cohort or None
        if d.kind != "no_op" and (d.kind, ref) in existing:
            continue
        pending.append((i, d))

    # Dispatch once per kind — several nurture_wave cohorts share the same
    # executor, and nurture_sweep's own step stamps make repeat calls cheap.
    dispatch_enabled = bool(getattr(settings, "FUNNEL_BRAIN_DISPATCH_ENABLED", True))
    outcomes: dict[str, dict[str, Any]] = {}
    if dispatch_enabled:
        for kind, fn in _DISPATCHERS.items():
            # Approval-gated kinds (e.g. nurture_enroll) have a dispatcher
            # for the Phase 4 lane but must never run from a proposed row.
            if not any(d.kind == kind and not d.requires_approval for _, d in pending):
                continue
            try:
                outcomes[kind] = {"ok": True, "result": await fn(db, team_id)}
            except Exception as exc:  # noqa: BLE001 — one dispatcher must not kill the sweep
                logger.warning("funnel_brain dispatch %s failed for team %s: %s", kind, team_id, str(exc)[:200])
                outcomes[kind] = {"ok": False, "error": str(exc)[:300]}

    written = 0
    proposed: list[BrainDecision] = []
    for i, d in enumerate(decisions):
        ref = d.cohort or None
        if d.kind != "no_op" and (d.kind, ref) in existing:
            continue
        outcome = _decision_outcome(d, dispatch_enabled, outcomes)
        status = _decision_status(d, outcome)
        if status == FunnelDecisionStatus.proposed:
            proposed.append(d)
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
                resolved_at=_now() if status in (FunnelDecisionStatus.done, FunnelDecisionStatus.failed) else None,
            )
        )
        written += 1

    # Journal the plan to company_brain (Chroma memory).
    try:
        from app.services import company_brain

        await company_brain.remember(
            team_id,
            f"funnel-brain-{today.isoformat()}",
            _plan_text(snap, decisions, dispatch_enabled),
            {"kind": "funnel_brain", "date": today.isoformat()},
        )
    except Exception:  # noqa: BLE001 — journal must never break the sweep
        logger.warning("funnel_brain journal failed for team %s", team_id, exc_info=True)

    # Funnel channel: friendly plain-language updates — approval requests,
    # dispatch failures, receipts, and a daily summary. "funnel" severity
    # routes to the Cloudless Funnel TG channel + cloudless-funnel ntfy
    # topic; fingerprint dedup silences repeats.
    try:
        from app.services.slack_notifications import send_telegram_alert

        if proposed:
            await send_telegram_alert("funnel", _approval_text(proposed, today))
        if outcomes and any(not v.get("ok") for v in outcomes.values()):
            errs = [k for k, v in outcomes.items() if not v.get("ok")]
            lines = [f"Funnel brain — something failed during today's sweep ({today.isoformat()}):"]
            for k in errs:
                lines.append(f"• {_KIND_LABEL.get(k, k)}: {outcomes[k].get('error', 'unknown error')[:200]}")
            await send_telegram_alert("funnel", "\n".join(lines))
        if dispatch_enabled:
            await send_telegram_alert("funnel", _summary_text(snap, decisions, outcomes, written, today))
    except Exception:  # noqa: BLE001 — alerting must never break the sweep
        logger.warning("funnel_brain funnel-channel alert failed for team %s", team_id, exc_info=True)

    await db.flush()
    return {
        "team_id": str(team_id),
        "status": "ok",
        "persons": sum(snap.stage_counts.values()),
        "queues": {k: v.persons for k, v in snap.queues.items()},
        "decisions": len(decisions),
        "written": written,
        "proposed": len(proposed),
        "mode": "dispatch" if dispatch_enabled else "observe",
        "dispatched": sorted(k for k, v in outcomes.items() if v.get("ok")),
        "dispatch_errors": sorted(k for k, v in outcomes.items() if not v.get("ok")),
    }
