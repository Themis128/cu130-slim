"""add linkedin_prospects ICP registry

Revision ID: b7c8d9e0f1a2
Revises: h7i8j9k0l1m2
Create Date: 2026-12-01 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'c4d5e6f7a8b9'
down_revision: str | None = 'h7i8j9k0l1m2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if 'linkedin_prospects' not in inspector.get_table_names():
        op.create_table(
            'linkedin_prospects',
            sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column('handle', sa.String(160), nullable=False),
            sa.Column('name', sa.String(160), nullable=False, server_default=''),
            sa.Column('headline', sa.String(400), nullable=False, server_default=''),
            sa.Column('degree', sa.String(8), nullable=False, server_default=''),
            sa.Column('company', sa.String(160), nullable=False, server_default=''),
            sa.Column('profile_slug', sa.String(160), nullable=False, server_default=''),
            sa.Column('icp_score', sa.Float(), nullable=False, server_default='0'),
            sa.Column('signals', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('meta_data', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('handle', name='uq_linkedin_prospects_handle'),
        )
        op.create_index('ix_linkedin_prospects_icp', 'linkedin_prospects', ['icp_score'])


def downgrade() -> None:
    op.drop_index('ix_linkedin_prospects_icp', table_name='linkedin_prospects')
    op.drop_table('linkedin_prospects')
