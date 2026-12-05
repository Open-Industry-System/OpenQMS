"""Retain customer complaint intake and signed response evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261202_cq_evidence"
down_revision = "20261202_apqp_gate_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customer_complaints", sa.Column("workflow_evidence", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.create_index(
        "uq_cq_customer_original_case", "customer_complaints",
        ["factory_id", "customer_id", sa.text("(workflow_evidence #>> '{intake,site_key}')"),
         sa.text("(workflow_evidence #>> '{intake,case_key}')")],
        unique=True, postgresql_where=sa.text("(workflow_evidence #>> '{intake,case_key}') IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_cq_customer_original_case", table_name="customer_complaints")
    op.drop_column("customer_complaints", "workflow_evidence")
