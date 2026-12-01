"""add espo_crm to leadsource enum"""
from alembic import op

revision = 'c7d8e9f0a1b2'
down_revision = 'f0a1b2c3d4e5'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TYPE leadsource ADD VALUE IF NOT EXISTS 'espo_crm'")


def downgrade():
    pass  # enum values cannot be removed
