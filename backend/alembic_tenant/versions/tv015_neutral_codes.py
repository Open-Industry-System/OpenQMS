"""Neutral English codes for stored enum values (tenant twin of 20261125_neutral_codes)."""
from alembic import op

from app.core.legacy_value_codes import downgrade_statements, run, upgrade_statements

revision = "tv015_neutral_codes"
down_revision = "tv014_r5_responses"
branch_labels = None
depends_on = None


def upgrade():
    run(op.execute, upgrade_statements())


def downgrade():
    run(op.execute, downgrade_statements())
