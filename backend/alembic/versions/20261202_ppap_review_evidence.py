"""Persist scoped PPAP identity and decisions, and material review evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261202_ppap_review_evidence"
down_revision = "20261202_internal_audit"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("supplier_ppap_submissions", sa.Column("review_data", JSONB(), nullable=True))
    op.add_column("supplier_ppap_elements", sa.Column("review_data", JSONB(), nullable=True))


def downgrade():
    op.drop_column("supplier_ppap_elements", "review_data")
    op.drop_column("supplier_ppap_submissions", "review_data")
