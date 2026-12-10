"""funnel_brain — daily funnel decision sweep (Phase 5: score + measure/learn).

SENSE → PLAN → JOURNAL → DISPATCH (reversible kinds) → MEASURE/LEARN.

Phase 5 closes the loop: ``funnel_state`` projects deterministic
``score_tier`` bands, ``collect()`` rolls up the last 14d of decision
outcomes, and ``decide()`` escalates instead of re-dispatching kinds that
have repeatedly produced zero measured effect.

Phase 3 arms the reversible decisions: ``nurture_wave`` runs the existing
``nurture_sweep`` (its own step cadence + unsub gates decide who actually
gets mail), ``suppression_add`` inserts ``email_suppressions`` rows for
bounced persons, and ``segment_sync`` re-runs the EspoCRM→Mautic sync.
``human_gate`` / ``escalate`` / ``nurture_enroll`` decisions stay
``proposed`` until a human actions them — the Phase 4 approval lane
(Telegram inline buttons, ntfy action buttons, admin API) resolves them
through ``resolve_decision``. Every decision lands in ``funnel_decisions``
and the plan is journaled to ``company_brain``.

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

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text

from app.core.config import settings
from app.models.agency import AgencyAudit, AgencyAuditStatus, AgencyProposal, AgencyProposalStatus
from app.models.content import Post, PostStatus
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
    score_counts: dict[str, int] = field(default_factory=dict)
    decision_stats: dict[str, dict[str, int]] = field(default_factory=dict)
    lane_activity: dict[str, int] = field(default_factory=dict)


@dataclass
class BrainDecision:
    kind: str  # nurture_wave|nurture_enroll|segment_sync|suppression_add|content_seed|escalate|human_gate|no_op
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


def _outcome_effective(kind: str, outcome: dict[str, Any] | None) -> bool:
    """Did this decision's recorded outcome do the thing it was for?"""
    if not isinstance(outcome, dict):
        return False
    mode = outcome.get("mode")
    if outcome.get("error"):
        return False
    if mode == "acknowledged":
        return True
    if mode != "dispatch":
        return False
    result = outcome.get("result") or {}
    if kind == "nurture_wave":
        return int(result.get("sent") or 0) > 0
    if kind == "suppression_add":
        return int(result.get("added") or 0) > 0
    if kind == "segment_sync":
        return result.get("rc") == 0
    if kind == "nurture_enroll":
        return int(result.get("linked") or 0) > 0
    return bool(result)


async def _collect_decision_stats(db: Any, team_id: Any, now: datetime) -> dict[str, dict[str, int]]:
    """MEASURE — roll up the last 14d of decision outcomes per kind/cohort."""
    since = (now - timedelta(days=14)).date()
    rows = (
        await db.execute(
            select(FunnelDecision.kind, FunnelDecision.target_ref, FunnelDecision.status, FunnelDecision.outcome).where(
                FunnelDecision.team_id == team_id,
                FunnelDecision.sweep_day >= since,
            )
        )
    ).all()
    stats: dict[str, dict[str, int]] = {}
    for kind, ref, status, outcome in rows:
        key = f"{kind}:{ref or '-'}"
        st = stats.setdefault(key, {"decisions": 0, "dispatches": 0, "effective": 0, "failed": 0, "awaiting": 0})
        st["decisions"] += 1
        status_v = status.value if hasattr(status, "value") else str(status)
        outcome = outcome or {}
        if status_v == "failed" or outcome.get("error"):
            st["failed"] += 1
        if status_v == "proposed":
            st["awaiting"] += 1
        if outcome.get("mode") == "dispatch":
            st["dispatches"] += 1
        if _outcome_effective(kind, outcome):
            st["effective"] += 1
    return stats


async def collect(db: Any, team_id: Any) -> FunnelSnapshot:
    """SENSE — read funnel_persons + operational queues into a snapshot."""
    now = _now()

    stage_counts: dict[str, int] = {
        (s.value if hasattr(s, "value") else str(s)): c
        for s, c in (await db.execute(select(FunnelPerson.stage, func.count()).where(FunnelPerson.team_id == team_id).group_by(FunnelPerson.stage))).all()
    }

    latest_day = (await db.execute(select(func.max(FunnelStageSnapshot.snapshot_date)).where(FunnelStageSnapshot.team_id == team_id))).scalar()
    stage_conv: dict[str, float] = {}
    if latest_day:
        conv_rows = (
            await db.execute(
                select(FunnelStageSnapshot.stage, FunnelStageSnapshot.conv_from_prev).where(
                    FunnelStageSnapshot.team_id == team_id,
                    FunnelStageSnapshot.snapshot_date == latest_day,
                )
            )
        ).all()
        stage_conv = {(s.value if hasattr(s, "value") else str(s)): float(c) for s, c in conv_rows if c is not None}

    queues: dict[str, FunnelCohort] = {}

    async def _persons_cohort(key: str, *where: Any, order_col: Any = FunnelPerson.first_seen_at) -> FunnelCohort:
        base = select(FunnelPerson).where(FunnelPerson.team_id == team_id, *where)
        total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar() or 0
        reachable = (
            await db.execute(
                select(func.count())
                .select_from(FunnelPerson)
                .where(
                    FunnelPerson.team_id == team_id,
                    *where,
                    or_(FunnelPerson.has_email.is_(True), FunnelPerson.linkedin_reachable.is_(True)),
                )
            )
        ).scalar() or 0
        rows = (await db.execute(base.order_by(order_col.asc()).limit(SAMPLE_CAP))).scalars().all()
        oldest = _days_old(rows[0].first_seen_at) if rows else 0.0
        return FunnelCohort(
            key=key,
            persons=int(total),
            sample_ids=[str(r.id) for r in rows[:SAMPLE_CAP]],
            oldest_waiting_days=oldest,
            est_reachable=int(reachable),
        )

    mailable = [
        FunnelPerson.has_email.is_(True),
        FunnelPerson.marketing_ok.is_(True),
        FunnelPerson.do_not_contact.is_(False),
        FunnelPerson.is_test.is_(False),
        FunnelPerson.is_owner.is_(False),
    ]

    # "Due" means the projected cadence says a touch is scheduled for today
    # or earlier — nurture_next_due comes from the lead's nurture/quiet
    # step stamps, so EspoCRM-only persons (no local Lead) never qualify.
    due_now = [
        FunnelPerson.nurture_next_due.isnot(None),
        FunnelPerson.nurture_next_due <= now,
    ]
    consent_clean = [
        FunnelPerson.do_not_contact.is_(False),
        FunnelPerson.is_test.is_(False),
        FunnelPerson.is_owner.is_(False),
    ]

    queues["nurture_due"] = await _persons_cohort(
        "nurture_due",
        FunnelPerson.stage == FunnelStage.lead_nurtured,
        *mailable,
        *due_now,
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
        *due_now,
    )
    queues["linkedin_only"] = await _persons_cohort(
        "linkedin_only",
        FunnelPerson.stage == FunnelStage.lead_new,
        FunnelPerson.has_email.is_(False),
        FunnelPerson.linkedin_reachable.is_(True),
        FunnelPerson.first_seen_at < now - timedelta(days=14),
        *consent_clean,
        # Worked-stamped persons leave the queue: linkedin_invite_at = the
        # connect lane sent/pending/connected them; linkedin_url_missing =
        # no profile link exists, so no lane can ever reach them.
        FunnelPerson.meta_data["linkedin_invite_at"].astext.is_(None),
        FunnelPerson.meta_data["linkedin_url_missing"].astext.is_(None),
    )
    queues["booking_silent"] = await _persons_cohort(
        "booking_silent",
        FunnelPerson.stage.in_([FunnelStage.audit_done, FunnelStage.proposal_sent]),
        FunnelPerson.stage_entered_at < now - timedelta(days=7),
        *consent_clean,
    )
    queues["won_lifecycle"] = await _persons_cohort(
        "won_lifecycle",
        FunnelPerson.stage == FunnelStage.won,
        *consent_clean,
    )

    # LinkedIn invite-lane activity — stamps in the last 7d prove the
    # automated connect lane is alive and draining linkedin_only at
    # platform-safe pace. Stamps are ISO strings from datetime.now(UTC),
    # so a lexicographic cutoff compare is exact.
    li_lane_cutoff = (now - timedelta(days=7)).isoformat()
    li_lane_stamps = (
        await db.execute(
            select(func.count())
            .select_from(FunnelPerson)
            .where(
                FunnelPerson.team_id == team_id,
                FunnelPerson.meta_data["linkedin_invite_at"].astext >= li_lane_cutoff,
            )
        )
    ).scalar() or 0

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
            select(func.count())
            .select_from(EmailRecipient)
            .where(
                EmailRecipient.team_id == team_id,
                EmailRecipient.status == RecipientStatus.pending,
            )
        )
    ).scalar() or 0
    if pending_any and (last_send is None or _days_old(last_send) > 2):
        queues["send_silence"] = FunnelCohort(key="send_silence", persons=int(pending_any), oldest_waiting_days=_days_old(last_send))

    bounced = (
        await db.execute(
            select(func.count())
            .select_from(FunnelPerson)
            .where(
                FunnelPerson.team_id == team_id,
                FunnelPerson.email_status == FunnelEmailStatus.bounced,
            )
        )
    ).scalar() or 0
    if bounced:
        queues["unsub_bounce_spike"] = FunnelCohort(key="unsub_bounce_spike", persons=int(bounced))

    week_ago = now - timedelta(days=7)

    # Content gap — top-of-funnel demand with nothing published to feed it.
    posts_7d = (
        await db.execute(
            select(func.count())
            .select_from(Post)
            .where(
                Post.team_id == team_id,
                Post.status == PostStatus.PUBLISHED,
                Post.published_at >= week_ago,
            )
        )
    ).scalar() or 0
    lead_new = int(stage_counts.get("lead_new") or 0)
    if posts_7d == 0 and lead_new > 0:
        queues["content_gap"] = FunnelCohort(key="content_gap", persons=lead_new)

    events_7d = {
        "persons_new": (
            await db.execute(select(func.count()).select_from(FunnelPerson).where(FunnelPerson.team_id == team_id, FunnelPerson.first_seen_at >= week_ago))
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

    score_rows = (
        await db.execute(
            select(FunnelPerson.score_tier, func.count())
            .where(FunnelPerson.team_id == team_id, FunnelPerson.score_tier.isnot(None))
            .group_by(FunnelPerson.score_tier)
        )
    ).all()
    score_counts = {(s.value if hasattr(s, "value") else str(s)): int(c) for s, c in score_rows}
    decision_stats = await _collect_decision_stats(db, team_id, now)

    return FunnelSnapshot(
        team_id=team_id,
        generated_at=now,
        stage_counts=stage_counts,
        stage_conv=stage_conv,
        queues=queues,
        funnel_events_7d=events_7d,
        score_counts=score_counts,
        decision_stats=decision_stats,
        lane_activity={"linkedin_invites_7d": int(li_lane_stamps)},
    )


def _decision_stat(snap: FunnelSnapshot, kind: str, cohort: str) -> dict[str, int]:
    return snap.decision_stats.get(f"{kind}:{cohort or '-'}", {})


def _learned_noop(snap: FunnelSnapshot, kind: str, cohort: str, *, min_dispatches: int = 3) -> bool:
    """LEARN — repeated dispatches with zero measured effect stop auto-running."""
    st = _decision_stat(snap, kind, cohort)
    return st.get("dispatches", 0) >= min_dispatches and st.get("effective", 0) == 0


def _decision_stats_kind(snap: FunnelSnapshot, kind: str) -> dict[str, int]:
    """Sum decision_stats across every cohort for kinds with a shared executor."""
    total = {"decisions": 0, "dispatches": 0, "effective": 0, "failed": 0, "awaiting": 0}
    prefix = f"{kind}:"
    for key, st in snap.decision_stats.items():
        if not key.startswith(prefix):
            continue
        for k in total:
            total[k] += st.get(k, 0)
    return total


def _learned_noop_kind(snap: FunnelSnapshot, kind: str, *, min_dispatches: int = 3) -> bool:
    st = _decision_stats_kind(snap, kind)
    return st.get("dispatches", 0) >= min_dispatches and st.get("effective", 0) == 0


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
        st = _decision_stat(snap, "suppression_add", "unsub_bounce_spike")
        if _learned_noop(snap, "suppression_add", "unsub_bounce_spike"):
            add(
                BrainDecision(
                    kind="escalate",
                    cohort="unsub_bounce_spike",
                    instruction=(
                        "Bounce suppressions have run repeatedly with no new addresses added "
                        "while bounced persons remain — check email_status projection vs suppression writes."
                    ),
                    target_count=q["unsub_bounce_spike"].persons,
                    priority=84,
                    reason=(
                        f"learned: {st.get('dispatches', 0)} suppression_add dispatches, 0 effective; {q['unsub_bounce_spike'].persons} bounced persons remain"
                    ),
                    reversible=False,
                )
            )
        else:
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
        st = _decision_stats_kind(snap, "nurture_wave")
        if _learned_noop_kind(snap, "nurture_wave"):
            add(
                BrainDecision(
                    kind="escalate",
                    cohort=key,
                    instruction=(
                        f"The {label} sweep has run {st.get('dispatches', 0)} times with no measurable sends "
                        f"while {c.persons} persons remain due — check nurture_next_due projection and lead cadence stamps."
                    ),
                    target_count=c.persons,
                    priority=70,
                    reason=f"learned: {st.get('dispatches', 0)} nurture_wave dispatches, 0 effective; {c.persons} still due",
                    reversible=False,
                )
            )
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
        st = _decision_stat(snap, "segment_sync", "won_lifecycle")
        if _learned_noop(snap, "segment_sync", "won_lifecycle"):
            add(
                BrainDecision(
                    kind="escalate",
                    cohort="won_lifecycle",
                    instruction=(
                        "CRM segment sync has run repeatedly without a clean rc while won clients remain — "
                        "check mautic_sync logs before the lifecycle ladder drifts."
                    ),
                    target_count=q["won_lifecycle"].persons,
                    priority=54,
                    reason=(f"learned: {st.get('dispatches', 0)} segment_sync dispatches, 0 effective; {q['won_lifecycle'].persons} won persons"),
                    reversible=False,
                )
            )
        else:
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

    # 4b. Content gap — leads arriving but nothing published in 7d; seed a
    # funnel-aware brief into company_brain for the content pipeline.
    c = q.get("content_gap")
    if c and c.persons:
        add(
            BrainDecision(
                kind="content_seed",
                cohort="content_gap",
                instruction=(f"{c.persons} new leads but zero posts published in 7d — seed a funnel-aware content brief into company_brain."),
                target_count=c.persons,
                priority=48,
                reason=f"{c.persons} lead_new persons, 0 posts published in 7d",
                reversible=True,
            )
        )

    # 5. Growth — LinkedIn-only leads need the human-paced DM lane.
    if "linkedin_only" in q and q["linkedin_only"].persons:
        lane_stamps = snap.lane_activity.get("linkedin_invites_7d", 0)
        if lane_stamps == 0:
            # Only surface the cohort when the automated invite lane is
            # stalled. While the lane is draining at platform-safe pace
            # there is no human action to take — the old daily human_gate
            # was ceremonial (approval dispatched nothing) and trained the
            # owner to ignore the approval lane entirely.
            add(
                BrainDecision(
                    kind="escalate",
                    cohort="linkedin_only",
                    instruction=(
                        "The LinkedIn invite lane produced no connect stamps in 7 days while "
                        f"{q['linkedin_only'].persons} leads wait — check send_profile_invites "
                        "beat delivery, the LinkedIn sidecar session, and the daily invite budget."
                    ),
                    target_ids=q["linkedin_only"].sample_ids[:20],
                    target_count=q["linkedin_only"].persons,
                    priority=70,
                    reason=(
                        f"{q['linkedin_only'].persons} LinkedIn-only leads (oldest "
                        f"{q['linkedin_only'].oldest_waiting_days:.0f}d) and zero lane stamps in 7d"
                    ),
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
        )
        .scalars()
        .all()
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
        )
        .scalars()
        .all()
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
        (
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
        )
        .scalars()
        .all()
    )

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
        "python",
        "scripts/mautic_sync.py",
        "--apply",
        cwd="/app",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=600)
    return {"rc": proc.returncode, "tail": out.decode(errors="replace")[-300:]}


async def _dispatch_content_seed(db: Any, team_id: Any) -> dict[str, Any]:
    """Seed a funnel-aware content brief into ``company_brain``.

    The brain never writes posts — it journals a brief (stage mix, weakest
    measured conversion link, cohort pressures) that content generation
    and ``central_brain`` recall can pick up on their next pass. A journal
    entry is the reversible artifact; nothing external is touched.
    """
    from app.services import company_brain

    stage_rows = (await db.execute(select(FunnelPerson.stage, func.count()).where(FunnelPerson.team_id == team_id).group_by(FunnelPerson.stage))).all()
    counts = {(s.value if hasattr(s, "value") else str(s)): int(c) for s, c in stage_rows}
    total = sum(counts.values())

    latest = (await db.execute(select(func.max(FunnelStageSnapshot.snapshot_date)).where(FunnelStageSnapshot.team_id == team_id))).scalar()
    conv: dict[str, float] = {}
    if latest:
        conv = {
            (s.value if hasattr(s, "value") else str(s)): float(c)
            for s, c in (
                await db.execute(
                    select(FunnelStageSnapshot.stage, FunnelStageSnapshot.conv_from_prev).where(
                        FunnelStageSnapshot.team_id == team_id,
                        FunnelStageSnapshot.snapshot_date == latest,
                    )
                )
            ).all()
            if c is not None
        }
    weakest = min(conv.items(), key=lambda kv: kv[1]) if conv else None

    today = _now().date().isoformat()
    lines = [f"Funnel content seed {today} — {total} persons in the funnel, zero posts published in 7d."]
    for stage, n in sorted(counts.items(), key=lambda kv: -kv[1])[:6]:
        lines.append(f"- {stage}: {n}")
    if weakest:
        lines.append(f"Weakest measured link: {weakest[0]} (conv_from_prev={weakest[1]:.2f}).")
    lines.append("Priority angles: free-audit CTA content, lead-magnet follow-up, proof/outcome posts — the funnel has demand but no fresh content feeding it.")
    brief = "\n".join(lines)
    await company_brain.remember(
        team_id,
        f"funnel-content-seed-{today}",
        brief,
        {"kind": "funnel_content_seed", "date": today, "persons": total},
    )
    return {"seeded": True, "persons": total, "brief": brief[:300]}


_DISPATCHERS = {
    "nurture_wave": _dispatch_nurture,
    "nurture_enroll": _dispatch_nurture_enroll,
    "suppression_add": _dispatch_suppressions,
    "segment_sync": _dispatch_segment_sync,
    "content_seed": _dispatch_content_seed,
}


# ── Phase 4: human approval lane ──────────────────────────────────────
# Proposed rows are actioned three ways, all converging on resolve_decision:
#   * Telegram inline buttons on the funnel alert (owner-only callback)
#   * ntfy http-action buttons carrying a signed, expiring capability URL
#   * admin API endpoints (used by the web UI / ops tooling)

ACTION_TOKEN_TTL_S = 7 * 24 * 3600


def _action_secret() -> bytes:
    raw = (getattr(settings, "FUNNEL_DECISION_ACTION_SECRET", "") or "").strip()
    return (raw or settings.JWT_SECRET_KEY).encode()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def make_decision_action_token(decision_id: Any, action: str, *, ttl_s: int = ACTION_TOKEN_TTL_S) -> str:
    """Signed capability token for one approve/reject tap on an ntfy button."""
    payload = {
        "did": str(decision_id),
        "act": action,
        "exp": int(time.time()) + int(ttl_s),
        "nonce": secrets.token_hex(8),
    }
    raw = _b64e(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64e(hmac.new(_action_secret(), raw.encode(), hashlib.sha256).digest())
    return f"{raw}.{sig}"


def verify_decision_action_token(token: str) -> dict[str, Any] | None:
    """Return the token payload when signature + expiry check out, else None."""
    try:
        raw, sig = str(token).split(".", 1)
    except ValueError:
        return None
    expected = _b64e(hmac.new(_action_secret(), raw.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64d(raw))
    except Exception:  # noqa: BLE001 — malformed token is just invalid
        return None
    if not isinstance(payload, dict) or payload.get("act") not in ("approve", "reject"):
        return None
    try:
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
    except (TypeError, ValueError):
        return None
    return payload


def _action_base_url() -> str:
    base = (getattr(settings, "TELEGRAM_WEBHOOK_BASE", "") or "").strip()
    return (base or "https://social.cloudless.gr/api/v1").rstrip("/")


def decision_action_urls(decision: FunnelDecision) -> dict[str, str]:
    """ntfy button targets for one proposed decision (approve + reject)."""
    return {
        "approve": f"{_action_base_url()}/funnel/decision-actions/{make_decision_action_token(decision.id, 'approve')}",
        "reject": f"{_action_base_url()}/funnel/decision-actions/{make_decision_action_token(decision.id, 'reject')}",
    }


def approval_markup(decisions: list[FunnelDecision]) -> dict[str, Any] | None:
    """Telegram inline keyboard — one Approve/Reject row per proposed decision."""
    if not decisions:
        return None
    from app.services.telegram_api import inline_keyboard

    rows = []
    for d in decisions:
        label = (_COHORT_LABEL.get(d.target_ref or "", d.target_ref or d.kind or "decision"))[:22]
        rows.append(
            [
                {"text": f"Approve {label}", "callback_data": f"fd:{d.id}:a"},
                {"text": "Reject", "callback_data": f"fd:{d.id}:r"},
            ]
        )
    return inline_keyboard(rows)


def approval_ntfy_actions(decisions: list[FunnelDecision]) -> list[dict[str, Any]]:
    """ntfy http actions mirroring the Telegram buttons (signed capability URLs).

    ntfy caps a message at 3 user actions, so only the first proposed
    decision gets phone buttons — Telegram + the admin API cover the rest.
    """
    actions: list[dict[str, Any]] = []
    for d in decisions:
        if len(actions) + 2 > 3:
            break
        label = (_COHORT_LABEL.get(d.target_ref or "", d.target_ref or d.kind or "decision"))[:24]
        urls = decision_action_urls(d)
        actions.append({"action": "http", "label": f"Approve {label}", "url": urls["approve"], "method": "POST", "clear": True})
        actions.append({"action": "http", "label": f"Reject {label}", "url": urls["reject"], "method": "POST", "clear": True})
    return actions


def decision_payload(row: FunnelDecision) -> dict[str, Any]:
    """API/Telegram-facing shape for one funnel_decisions row."""
    return {
        "id": str(row.id),
        "team_id": str(row.team_id),
        "sweep_day": row.sweep_day.isoformat() if hasattr(row.sweep_day, "isoformat") else str(row.sweep_day),
        "seq": row.seq,
        "kind": row.kind,
        "target_ref": row.target_ref,
        "target_count": row.target_count,
        "instruction": row.instruction,
        "priority": row.priority,
        "reason": row.reason,
        "reversible": row.reversible,
        "requires_approval": row.requires_approval,
        "est_sends": row.est_sends,
        "status": row.status.value if hasattr(row.status, "value") else str(row.status),
        "dispatch_ref": row.dispatch_ref,
        "outcome": row.outcome,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
    }


async def resolve_decision(
    db: Any,
    decision_id: Any,
    action: str,
    *,
    actor: str,
    note: str | None = None,
) -> FunnelDecision:
    """Apply a human approve/reject to a proposed funnel decision.

    Approve runs the kind's dispatcher when one exists (``nurture_enroll``
    creates Lead rows; human gates have no executor and resolve as an
    acknowledged decision). Reject closes the row without side effects.
    """
    if action not in ("approve", "reject"):
        raise ValueError("action must be 'approve' or 'reject'")
    row = await db.get(FunnelDecision, decision_id)
    if row is None:
        raise LookupError("decision not found")
    if row.status != FunnelDecisionStatus.proposed:
        raise ValueError(f"decision already {row.status.value if hasattr(row.status, 'value') else row.status}")

    now = _now()
    outcome = dict(row.outcome or {})
    if action == "reject":
        row.status = FunnelDecisionStatus.rejected
        row.resolved_at = now
        outcome.update({"mode": "rejected", "rejected_by": actor, "rejected_at": now.isoformat()})
        if note:
            outcome["note"] = note[:500]
        row.outcome = outcome
        await db.flush()
        return row

    outcome["approved_by"] = actor
    outcome["approved_at"] = now.isoformat()
    dispatcher = _DISPATCHERS.get(row.kind)
    if dispatcher is None:
        # human_gate / escalate — the human action IS the resolution.
        row.status = FunnelDecisionStatus.done
        row.resolved_at = now
        outcome.update({"mode": "acknowledged", "note": (note or "human gate handled outside the brain")[:500]})
        row.outcome = outcome
        await db.flush()
        return row

    try:
        result = await dispatcher(db, row.team_id)
    except Exception as exc:  # noqa: BLE001 — surface dispatch failure on the row
        row.status = FunnelDecisionStatus.failed
        row.resolved_at = now
        outcome.update({"mode": "dispatch", "error": str(exc)[:300]})
        row.outcome = outcome
        await db.flush()
        return row

    row.status = FunnelDecisionStatus.done
    row.resolved_at = now
    row.dispatch_ref = row.kind
    outcome.update({"mode": "dispatch", "result": result})
    row.outcome = outcome
    await db.flush()
    return row


# ── Phase 4: LLM prose polish ─────────────────────────────────────────
# Advisory only — the LLM may rewrite instruction/reason phrasing; kind,
# priority, approval flags, targets and caps are structurally untouchable.

_LLM_TEXT_TIMEOUT = 90.0  # matches central_brain._LLM_DECISION_TIMEOUT (DMR cold-load)

_LLM_TEXT_PROMPT = """You are the funnel brain's writer. Rewrite each decision's text into plain English for a non-technical business owner.

Rules:
- One short sentence per field, <=160 chars each.
- No jargon (never say cohort, dispatch, projection, sweep internals).
- Keep every number factual — do not invent counts.
- No emoji, no hype.

Funnel snapshot: {snapshot}

Decisions (index|kind|cohort|instruction|reason):
{candidates}

Return ONLY a JSON array, one object per decision in the same order:
[{{"i":0,"instruction":"...","reason":"..."}}]"""


def _llm_text_parse(text: str, n: int) -> list[dict[str, Any]]:
    """Extract the JSON array from an LLM reply; [] on any malformation."""
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        arr = json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        return []
    if not isinstance(arr, list):
        return []
    return [x for x in arr if isinstance(x, dict) and isinstance(x.get("i"), int) and 0 <= x["i"] < n]


async def _llm_adjust_decisions(db: Any, team_id: Any, snap: FunnelSnapshot, decisions: list[BrainDecision]) -> None:
    """Polish instruction/reason text via the inference chain (DMR).

    Mutates the passed decisions in place; any failure keeps the
    deterministic rule-engine text — rules are the floor.
    """
    if not getattr(settings, "FUNNEL_BRAIN_LLM_ENABLED", False) or not decisions:
        return
    try:
        import asyncio

        from app.services.inference import call_inference

        snap_text = f"stage_counts={snap.stage_counts} queues={ {k: v.persons for k, v in snap.queues.items()} } score_counts={snap.score_counts}"
        candidates = "\n".join(f"{i}|{d.kind}|{d.cohort}|{d.instruction}|{d.reason}" for i, d in enumerate(decisions))
        prompt = _LLM_TEXT_PROMPT.format(snapshot=snap_text, candidates=candidates)
        resp = await asyncio.wait_for(
            call_inference(
                prompt,
                provider_name="dmr",
                db=db,
                team_id=team_id,
                max_tokens=1500,
                allow_fallback=True,
            ),
            timeout=_LLM_TEXT_TIMEOUT,
        )
        text = ""
        if isinstance(resp, dict):
            text = str(resp.get("text") or resp.get("response") or "")
        for item in _llm_text_parse(text, len(decisions)):
            d = decisions[item["i"]]
            ins = str(item.get("instruction") or "").strip()
            rsn = str(item.get("reason") or "").strip()
            if ins:
                d.instruction = ins[:300]
            if rsn:
                d.reason = rsn[:300]
    except Exception as exc:  # noqa: BLE001 — deterministic text is the floor
        logger.warning("funnel_brain llm adjust failed: %s", str(exc)[:160])


def _plan_text(snap: FunnelSnapshot, decisions: list[BrainDecision], dispatch_enabled: bool) -> str:
    lines = [
        f"Funnel brain sweep — {snap.generated_at.date().isoformat()}",
        "",
        "Stages: " + ", ".join(f"{k}={v}" for k, v in sorted(snap.stage_counts.items(), key=lambda kv: -kv[1])),
        "",
        "Cohorts: " + (", ".join(f"{k}={v.persons}" for k, v in snap.queues.items()) or "none"),
    ]
    if snap.score_counts:
        lines.append("Score tiers: " + ", ".join(f"{k}={v}" for k, v in sorted(snap.score_counts.items())))
    prior_dispatches = sum(st.get("dispatches", 0) for st in snap.decision_stats.values())
    prior_effective = sum(st.get("effective", 0) for st in snap.decision_stats.values())
    if prior_dispatches:
        lines.append(f"Prior decisions (14d): {prior_effective}/{prior_dispatches} dispatches effective")
    lines += [
        "",
        "Decisions:",
    ]
    for i, d in enumerate(decisions, 1):
        lines.append(f"  {i}. [{d.kind}] {d.cohort or '-'} p{d.priority} est_sends={d.est_sends} — {d.reason}")
    lines.append("")
    mode = "dispatch" if dispatch_enabled else "observe"
    action = "reversible decisions executed via existing gated paths" if dispatch_enabled else "logged only (FUNNEL_BRAIN_DISPATCH_ENABLED=false)"
    lines.append(f"Mode: {mode} — {action}; human gates stay proposed.")
    return "\n".join(lines)


def _decision_outcome(d: BrainDecision, dispatch_enabled: bool, outcomes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Outcome JSONB for one decision row."""
    if d.kind == "no_op":
        return {"mode": "no_op"}
    if d.kind == "escalate":
        # Escalations file an ops_incident for the RCA loop — the incident
        # IS the action, so they resolve done/failed, never proposed.
        return {"mode": "incident"}
    if d.requires_approval or d.kind == "human_gate":
        return {"mode": "awaiting_approval", "note": "queued for human action via the Phase 4 approval lane"}
    if not dispatch_enabled:
        return {"mode": "observe", "note": "FUNNEL_BRAIN_DISPATCH_ENABLED=false"}
    kind_out = outcomes.get(d.kind)
    if kind_out is None:
        return {"mode": "observe", "note": "kind has no dispatcher"}
    if kind_out["ok"]:
        return {"mode": "dispatch", "result": kind_out["result"]}
    return {"mode": "dispatch", "error": kind_out["error"]}


async def _escalate_incident(db: Any, team_id: Any, d: BrainDecision, outcome: dict[str, Any]) -> tuple[dict[str, Any], FunnelDecisionStatus]:
    """File an ``ops_incident`` for an escalate decision.

    ``report_incident`` upserts on a stable fingerprint — repeat sweeps
    refresh ``last_seen``/bump ``recurrence_count`` instead of spamming,
    and the ops-agent RCA loop picks the incident up automatically.
    """
    try:
        from app.services.ops_agent import report_incident

        inc = await report_incident(
            db,
            source="funnel_brain",
            kind=f"funnel_{d.cohort or 'general'}",
            title=(d.instruction or d.reason or "funnel escalation")[:300],
            target=d.cohort or "",
            severity="ops",
            detail={
                "decision_kind": d.kind,
                "cohort": d.cohort,
                "reason": d.reason,
                "priority": d.priority,
                "reversible": d.reversible,
            },
        )
        return (
            {**outcome, "mode": "incident", "incident": inc.fingerprint, "incident_id": str(inc.id)},
            FunnelDecisionStatus.done,
        )
    except Exception as exc:  # noqa: BLE001 — surface on the decision row
        logger.warning("funnel_brain escalation incident failed for %s: %s", d.cohort, str(exc)[:200])
        return {**outcome, "mode": "incident", "error": str(exc)[:300]}, FunnelDecisionStatus.failed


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
    "content_seed": "content seed",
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
    "content_gap": "content gap — no posts in 7d",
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
            lines.append(f"Nurture sweep: checked {scanned}, sent {sent}" + (" — nothing was due today" if not sent else ""))
        elif kind == "suppression_add":
            lines.append(f"Suppressions: added {res.get('added', 0)} bounced address(es)")
        elif kind == "segment_sync":
            rc = res.get("rc", "?")
            lines.append(f"CRM sync: {'done' if rc == 0 else f'finished with issues (rc={rc})'}")
        elif kind == "content_seed":
            lines.append("Content seed: funnel-aware brief journaled for the content pipeline")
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
            await db.execute(select(FunnelDecision.kind, FunnelDecision.target_ref).where(FunnelDecision.team_id == team_id, FunnelDecision.sweep_day == today))
        ).all()
    }

    pending: list[tuple[int, BrainDecision]] = []
    for i, d in enumerate(decisions):
        ref = d.cohort or None
        if d.kind != "no_op" and (d.kind, ref) in existing:
            continue
        pending.append((i, d))

    # LLM prose polish on the pending set only — deduped decisions keep
    # yesterday's wording and don't burn an inference call.
    await _llm_adjust_decisions(db, team_id, snap, [d for _, d in pending])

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
    proposed: list[tuple[BrainDecision, FunnelDecision]] = []
    for i, d in enumerate(decisions):
        ref = d.cohort or None
        if d.kind != "no_op" and (d.kind, ref) in existing:
            continue
        outcome = _decision_outcome(d, dispatch_enabled, outcomes)
        status = _decision_status(d, outcome)
        if d.kind == "escalate":
            outcome, status = await _escalate_incident(db, team_id, d, outcome)
        row = FunnelDecision(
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
        db.add(row)
        if status == FunnelDecisionStatus.proposed:
            proposed.append((d, row))
        written += 1

    # Flush before alerting so proposed rows have ids for the action buttons.
    await db.flush()

    # Supersede still-proposed rows from earlier sweeps — today's run
    # re-derives the pending set, so stale proposals expire instead of
    # piling up as unactioned duplicates.
    stale_proposed = (
        (
            await db.execute(
                select(FunnelDecision).where(
                    FunnelDecision.team_id == team_id,
                    FunnelDecision.sweep_day < today,
                    FunnelDecision.status == FunnelDecisionStatus.proposed,
                )
            )
        )
        .scalars()
        .all()
    )
    for old in stale_proposed:
        old.status = FunnelDecisionStatus.expired
        old.resolved_at = _now()
        old.outcome = {**(old.outcome or {}), "mode": "expired", "note": "superseded by a newer sweep"}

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
            proposed_rows = [row for _, row in proposed]
            await send_telegram_alert(
                "funnel",
                _approval_text([d for d, _ in proposed], today),
                reply_markup=approval_markup(proposed_rows),
                ntfy_actions=approval_ntfy_actions(proposed_rows),
            )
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
        "score_tiers": snap.score_counts,
        "queues": {k: v.persons for k, v in snap.queues.items()},
        "decisions": len(decisions),
        "written": written,
        "proposed": len(proposed),
        "mode": "dispatch" if dispatch_enabled else "observe",
        "dispatched": sorted(k for k, v in outcomes.items() if v.get("ok")),
        "dispatch_errors": sorted(k for k, v in outcomes.items() if not v.get("ok")),
    }
