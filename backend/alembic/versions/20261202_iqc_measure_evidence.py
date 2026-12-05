"""Preserve the observed IQC sample and measurement evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261202_iqc_measure_evidence"
down_revision = "20261202_spc_sample_reaction"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("iqc_inspection_items", sa.Column("spec_unit", sa.String(20), nullable=True))
    op.add_column("iqc_item_measurements", sa.Column("evidence", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("iqc_item_measurements", "evidence")
    op.drop_column("iqc_inspection_items", "spec_unit")
