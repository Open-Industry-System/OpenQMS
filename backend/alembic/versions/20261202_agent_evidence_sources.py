"""Bind secondary Agent receipts to their actual source object."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "20261202_agent_evidence_sources"
down_revision = "20261202_agent_draft_approval"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_projection_receipts", sa.Column("source_object_id", UUID(as_uuid=True), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_projection_receipts", "source_object_id")
