"""Record the verified material revision of an IQC lot."""

import sqlalchemy as sa
from alembic import op


revision = "20261202_iqc_part_revision"
down_revision = "20261202_iqc_inventory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("iqc_inspections", sa.Column("part_revision", sa.String(50), nullable=True))


def downgrade() -> None:
    op.drop_column("iqc_inspections", "part_revision")
