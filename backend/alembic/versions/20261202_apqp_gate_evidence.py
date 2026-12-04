"""Persist APQP project scope and structured gate evidence."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261202_apqp_gate_evidence"
down_revision = "20261202_spc_plan_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("apqp_projects", sa.Column("plan_data", postgresql.JSONB()))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM apqp_projects WHERE plan_data IS NOT NULL)")):
        raise RuntimeError("Downgrade would discard recorded APQP scope and gate evidence")
    op.drop_column("apqp_projects", "plan_data")
