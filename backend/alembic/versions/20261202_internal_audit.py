"""Persist internal audit scope, signed reports and evidence history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261202_internal_audit"
down_revision = "20261202_rma_receipts"
branch_labels = None
depends_on = None

AUDIT_TABLES = ("audit_programs", "audit_plans", "audit_findings")


def upgrade():
    for table in AUDIT_TABLES:
        op.add_column(table, sa.Column("internal_audit_data", postgresql.JSONB(), nullable=True))


def downgrade():
    for table in reversed(AUDIT_TABLES):
        op.drop_column(table, "internal_audit_data")
