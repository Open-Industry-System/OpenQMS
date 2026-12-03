"""Store explicit recipient-bound Agent result links."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "20261202_agent_result_shares"
down_revision = "20261202_agent_evidence_sources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_result_shares",
        sa.Column("share_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("agent_results.result_id"), nullable=False),
        sa.Column("recipient_id", UUID(as_uuid=True), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("uq_agent_result_share_active", "agent_result_shares", ["result_id", "recipient_id"],
                    unique=True, postgresql_where=sa.text("revoked_at IS NULL"))


def downgrade() -> None:
    op.drop_table("agent_result_shares")
