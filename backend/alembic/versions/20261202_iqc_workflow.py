"""Retain IQC intake identity, frozen inspection plans and follow-up evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261202_iqc_workflow"
down_revision = "20261202_risk_problem_keys"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("iqc_inspections", sa.Column("workflow_data", postgresql.JSONB(), nullable=True))


def downgrade():
    op.drop_column("iqc_inspections", "workflow_data")
