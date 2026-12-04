"""Preserve supplier manufacturing identity and evaluation review history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261202_supplier_review"
down_revision = "20261202_customer_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("suppliers", sa.Column("manufacturing_site", sa.String(255), nullable=True))
    op.add_column("suppliers", sa.Column("external_supplier_code", sa.String(100), nullable=True))
    op.add_column("supplier_evaluations", sa.Column(
        "review_data", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb"),
    ))


def downgrade() -> None:
    op.drop_column("supplier_evaluations", "review_data")
    op.drop_column("suppliers", "external_supplier_code")
    op.drop_column("suppliers", "manufacturing_site")
