"""Keep approved SCAR issue versions, delivery proof and phase commitments."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261202_scar_issuance"
down_revision = "20261202_msa_metric_availability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supplier_scars",
        sa.Column("issuance_history", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("supplier_scars", "issuance_history")
