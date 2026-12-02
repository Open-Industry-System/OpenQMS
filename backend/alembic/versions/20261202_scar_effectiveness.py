"""Store versioned SCAR effectiveness plans and evidence decisions."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261202_scar_effectiveness"
down_revision = "20261202_scar_reply_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supplier_scars",
        sa.Column("verification_history", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )


def downgrade() -> None:
    op.drop_column("supplier_scars", "verification_history")
