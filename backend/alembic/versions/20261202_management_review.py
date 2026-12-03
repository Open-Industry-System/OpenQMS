"""Retain management review inputs, decision evidence and signed snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261202_management_review"
down_revision = "20261202_quality_goal_workflow"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("management_reviews", sa.Column("workflow_data", postgresql.JSONB(), nullable=True))
    op.add_column("review_outputs", sa.Column("workflow_data", postgresql.JSONB(), nullable=True))
    op.add_column("review_reports", sa.Column("snapshot", postgresql.JSONB(), nullable=True))


def downgrade():
    op.drop_column("review_reports", "snapshot")
    op.drop_column("review_outputs", "workflow_data")
    op.drop_column("management_reviews", "workflow_data")
