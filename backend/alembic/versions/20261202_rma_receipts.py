"""Persist RMA authorization and warehouse receipt evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261202_rma_receipts"
down_revision = "20261202_supplier_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rma_records", sa.Column("workflow_evidence", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("rma_records", "workflow_evidence")
