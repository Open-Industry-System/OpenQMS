"""Retain effective risk rule versions and alert workflow evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261202_supplier_risk_evidence"
down_revision = "20261202_management_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("supplier_risk_configs", sa.Column(
        "version_history", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"),
    ))
    op.add_column("supplier_risk_alerts", sa.Column(
        "workflow_data", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb"),
    ))


def downgrade() -> None:
    op.drop_column("supplier_risk_alerts", "workflow_data")
    op.drop_column("supplier_risk_configs", "version_history")
