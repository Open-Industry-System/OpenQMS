"""Preserve supplier admission decisions and certificate verification records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261202_supplier_admission"
down_revision = "20261202_ppap_disposition"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, column in (
        ("suppliers", "admission_data"),
        ("supplier_certifications", "verification_data"),
    ):
        op.add_column(table, sa.Column(column, JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("supplier_certifications", "verification_data")
    op.drop_column("suppliers", "admission_data")
