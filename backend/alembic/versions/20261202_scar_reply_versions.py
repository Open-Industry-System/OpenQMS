"""Store supplier replies and return decisions with their source metadata."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261202_scar_reply_versions"
down_revision = "20261202_ppap_customer_export"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "supplier_scars",
        sa.Column("reply_versions", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )


def downgrade() -> None:
    op.drop_column("supplier_scars", "reply_versions")
