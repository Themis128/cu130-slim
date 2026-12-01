"""Funnel-state projection — unified per-person funnel record.

Read-only materialization of the funnel across EspoCRM, local leads,
campaigns, surveys, analytics and billing. EspoCRM/Postgres/Polar stay the
systems of record; these tables exist so the funnel brain (and audits) can
answer "who is where, and what is due" with one query instead of a join
 expedition across five systems.

Stage derivation lives in ``app.services.funnel_state`` — keep it
deterministic; the brain decides, this layer only projects.
"""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class FunnelStage(enum.StrEnum):
    audience = "audience"
    lead_new = "lead_new"
    lead_nurtured = "lead_nurtured"
    engaged = "engaged"
    audit_done = "audit_done"
    proposal_sent = "proposal_sent"
    consult_booked = "consult_booked"
    won = "won"
    lost = "lost"


class FunnelEmailStatus(enum.StrEnum):
    ok = "ok"
    bounced = "bounced"
    complained = "complained"
    unsub = "unsub"
    invalid = "invalid"


class FunnelNurtureLane(enum.StrEnum):
    none = "none"
    nurture = "nurture"
    quiet = "quiet"
    drip = "drip"
    survey = "survey"


class FunnelScoreTier(enum.StrEnum):
    hot = "hot"
    warm = "warm"
    cold = "cold"


class FunnelDecisionStatus(enum.StrEnum):
    proposed = "proposed"
    approved = "approved"
    dispatched = "dispatched"
    queued = "queued"
    done = "done"
    failed = "failed"
    rejected = "rejected"
    expired = "expired"


class FunnelPerson(Base):
    """One resolved human in the funnel. ``person_key`` is the dedupe key —
    precedence email > espo_lead > platform handle (see funnel_state service).
    ``email`` is nullable on purpose: most CRM leads are LinkedIn-native and
    unreachable by mail; ``linkedin_reachable`` is their nurture lane."""

    __tablename__ = "funnel_persons"
    __table_args__ = (
        Index("ix_funnel_persons_stage_due", "team_id", "stage", "nurture_next_due"),
        Index("ix_funnel_persons_email", "team_id", "email"),
        Index("ix_funnel_persons_espo", "espo_lead_id"),
        Index("ix_funnel_persons_inbound", "team_id", "last_inbound_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)

    person_key: Mapped[str] = mapped_column(String(200), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(40), nullable=True)

    # CRM linkage — Espo ids are opaque strings, not uuids.
    espo_lead_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    espo_contact_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    espo_account_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    espo_opp_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    local_lead_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("leads.id", ondelete="SET NULL"), nullable=True)

    stage: Mapped[FunnelStage] = mapped_column(
        SQLEnum(FunnelStage, values_callable=lambda o: [e.value for e in o]),
        nullable=False,
        default=FunnelStage.lead_new,
    )
    pipeline_stage: Mapped[str | None] = mapped_column(String(60), nullable=True)
    stage_entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    source: Mapped[str | None] = mapped_column(String(60), nullable=True)
    utm_source: Mapped[str | None] = mapped_column(String(120), nullable=True)
    utm_medium: Mapped[str | None] = mapped_column(String(120), nullable=True)
    utm_campaign: Mapped[str | None] = mapped_column(String(120), nullable=True)

    has_email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    email_status: Mapped[FunnelEmailStatus | None] = mapped_column(
        SQLEnum(FunnelEmailStatus, values_callable=lambda o: [e.value for e in o]), nullable=True
    )
    linkedin_reachable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    marketing_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    do_not_contact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    touch_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_touch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_touch_channel: Mapped[str | None] = mapped_column(String(30), nullable=True)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    nurture_lane: Mapped[FunnelNurtureLane] = mapped_column(
        SQLEnum(FunnelNurtureLane, values_callable=lambda o: [e.value for e in o]),
        nullable=False,
        default=FunnelNurtureLane.none,
    )
    nurture_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    nurture_next_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    nurture_done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    score_tier: Mapped[FunnelScoreTier | None] = mapped_column(
        SQLEnum(FunnelScoreTier, values_callable=lambda o: [e.value for e in o]), nullable=True
    )
    is_test: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_owner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    meta_data: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)


class FunnelStageSnapshot(Base):
    """Daily per-stage headcount — the longitudinal record the brain scores
    decisions against. One row per (team, day, stage)."""

    __tablename__ = "funnel_stage_snapshots"
    __table_args__ = (
        Index("ix_funnel_stage_snapshots_day", "team_id", "snapshot_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    snapshot_date: Mapped[object] = mapped_column(Date, nullable=False)  # datetime.date
    stage: Mapped[FunnelStage] = mapped_column(
        SQLEnum(FunnelStage, values_callable=lambda o: [e.value for e in o]), nullable=False
    )
    persons: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    conv_from_prev: Mapped[float | None] = mapped_column(Numeric(6, 4), nullable=True)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class FunnelDecision(Base):
    """The funnel brain's decision log — proposed → approved/dispatched →
    done/failed, with the outcome scored by the next sweep (MEASURE/LEARN)."""

    __tablename__ = "funnel_decisions"
    __table_args__ = (
        Index("ix_funnel_decisions_sweep", "team_id", "sweep_day"),
        Index("ix_funnel_decisions_status", "team_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    sweep_day: Mapped[object] = mapped_column(Date, nullable=False)  # datetime.date
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    target_ref: Mapped[str | None] = mapped_column(String(200), nullable=True)
    target_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    instruction: Mapped[str] = mapped_column(Text, nullable=False, default="")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    reversible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    est_sends: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    status: Mapped[FunnelDecisionStatus] = mapped_column(
        SQLEnum(FunnelDecisionStatus, values_callable=lambda o: [e.value for e in o]),
        nullable=False,
        default=FunnelDecisionStatus.proposed,
    )
    dispatch_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    outcome: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
