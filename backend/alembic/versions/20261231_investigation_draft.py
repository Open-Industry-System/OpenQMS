"""Private investigation material and its frozen approval route."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261231_investigation_draft"
down_revision = "20261230_d3_history"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agent_investigation_drafts",
        sa.Column("draft_id", UUID(), primary_key=True),
        sa.Column("task_id", UUID(), sa.ForeignKey("agent_tasks.task_id"), nullable=False),
        sa.Column("result_id", UUID(), sa.ForeignKey("agent_results.result_id"), nullable=False),
        sa.Column("idempotency_key", UUID(), nullable=False),
        sa.Column("approval_mode", sa.String(8), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("review", sa.String(16), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("material", JSONB()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("task_id", "idempotency_key", name="uq_investigation_request"),
        sa.CheckConstraint("approval_mode IN ('manual','full','auto')", name="ck_investigation_mode"),
        sa.CheckConstraint("status IN ('reviewing','pending','saved','rejected','cancelled')", name="ck_investigation_status"),
        sa.CheckConstraint("(status = 'saved') = (material IS NOT NULL)", name="ck_investigation_saved"),
    )


def downgrade():
    op.drop_table("agent_investigation_drafts")
