"""add funnel_state projection tables

funnel_persons (per-person funnel record), funnel_stage_snapshots (daily
stage headcounts), funnel_decisions (brain decision log).

Revision ID: f0a1b2c3d4e5
Revises: c4d5e6f7a8b9
Create Date: 2026-12-01 14:00:00.000000

"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "f0a1b2c3d4e5"
down_revision = "c4d5e6f7a8b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    stage_enum = postgresql.ENUM(
        "audience", "lead_new", "lead_nurtured", "engaged", "audit_done",
        "proposal_sent", "consult_booked", "won", "lost",
        name="funnelstage", create_type=False,
    )
    stage_enum.create(op.get_bind(), checkfirst=True)

    email_status_enum = postgresql.ENUM(
        "ok", "bounced", "complained", "unsub", "invalid",
        name="funnelemailstatus", create_type=False,
    )
    email_status_enum.create(op.get_bind(), checkfirst=True)

    lane_enum = postgresql.ENUM(
        "none", "nurture", "quiet", "drip", "survey",
        name="funnelnurturelane", create_type=False,
    )
    lane_enum.create(op.get_bind(), checkfirst=True)

    tier_enum = postgresql.ENUM(
        "hot", "warm", "cold", name="funnelscoretier", create_type=False,
    )
    tier_enum.create(op.get_bind(), checkfirst=True)

    decision_status_enum = postgresql.ENUM(
        "proposed", "approved", "dispatched", "queued", "done", "failed",
        "rejected", "expired",
        name="funneldecisionstatus", create_type=False,
    )
    decision_status_enum.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "funnel_persons",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("team_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("person_key", sa.String(200), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=True),
        sa.Column("email", sa.String(320), nullable=True),
        sa.Column("phone", sa.String(40), nullable=True),
        sa.Column("espo_lead_id", sa.String(40), nullable=True),
        sa.Column("espo_contact_id", sa.String(40), nullable=True),
        sa.Column("espo_account_id", sa.String(40), nullable=True),
        sa.Column("espo_opp_id", sa.String(40), nullable=True),
        sa.Column("local_lead_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("leads.id", ondelete="SET NULL"), nullable=True),
        sa.Column("stage", stage_enum, nullable=False, server_default="lead_new"),
        sa.Column("pipeline_stage", sa.String(60), nullable=True),
        sa.Column("stage_entered_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("source", sa.String(60), nullable=True),
        sa.Column("utm_source", sa.String(120), nullable=True),
        sa.Column("utm_medium", sa.String(120), nullable=True),
        sa.Column("utm_campaign", sa.String(120), nullable=True),
        sa.Column("has_email", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("email_status", email_status_enum, nullable=True),
        sa.Column("linkedin_reachable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("marketing_ok", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("do_not_contact", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("touch_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_touch_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_touch_channel", sa.String(30), nullable=True),
        sa.Column("last_inbound_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("nurture_lane", lane_enum, nullable=False, server_default="none"),
        sa.Column("nurture_step", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("nurture_next_due", sa.DateTime(timezone=True), nullable=True),
        sa.Column("nurture_done", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("score_tier", tier_enum, nullable=True),
        sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_owner", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("meta_data", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("team_id", "person_key", name="uq_funnel_persons_team_key"),
    )
    op.create_index("ix_funnel_persons_stage_due", "funnel_persons", ["team_id", "stage", "nurture_next_due"])
    op.create_index("ix_funnel_persons_email", "funnel_persons", ["team_id", "email"])
    op.create_index("ix_funnel_persons_espo", "funnel_persons", ["espo_lead_id"])
    op.create_index("ix_funnel_persons_inbound", "funnel_persons", ["team_id", "last_inbound_at"])

    op.create_table(
        "funnel_stage_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("team_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("stage", stage_enum, nullable=False),
        sa.Column("persons", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("conv_from_prev", sa.Numeric(6, 4), nullable=True),
        sa.Column("meta", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("team_id", "snapshot_date", "stage", name="uq_funnel_stage_snapshots_day"),
    )
    op.create_index("ix_funnel_stage_snapshots_day", "funnel_stage_snapshots", ["team_id", "snapshot_date"])

    op.create_table(
        "funnel_decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("team_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sweep_day", sa.Date(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("target_ref", sa.String(200), nullable=True),
        sa.Column("target_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("instruction", sa.Text(), nullable=False, server_default=""),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("reversible", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("requires_approval", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("est_sends", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", decision_status_enum, nullable=False, server_default="proposed"),
        sa.Column("dispatch_ref", sa.String(120), nullable=True),
        sa.Column("outcome", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_funnel_decisions_sweep", "funnel_decisions", ["team_id", "sweep_day"])
    op.create_index("ix_funnel_decisions_status", "funnel_decisions", ["team_id", "status"])


def downgrade() -> None:
    op.drop_table("funnel_decisions")
    op.drop_table("funnel_stage_snapshots")
    op.drop_table("funnel_persons")
    for name in ("funneldecisionstatus", "funnelscoretier", "funnelnurturelane", "funnelemailstatus", "funnelstage"):
        sa.Enum(name=name).drop(op.get_bind(), checkfirst=True)
