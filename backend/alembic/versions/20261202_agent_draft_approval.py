"""Store task approval preferences and employee CAPA draft requests."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "20261202_agent_draft_approval"
down_revision = "20261202_agent_task_start"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for field in ("initial_approval_mode", "approval_mode"):
        op.add_column("agent_tasks", sa.Column(field, sa.String(8), server_default="manual", nullable=False))
        op.create_check_constraint(f"ck_agent_tasks_{field}", "agent_tasks", f"{field} IN ('auto','manual','full')")
    op.create_table(
        "agent_draft_requests",
        sa.Column("request_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("agent_tasks.task_id"), nullable=False),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("agent_results.result_id"), nullable=False),
        sa.Column("recommendation_index", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("approval_mode", sa.String(8), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("proposed_text", sa.Text(), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("verification_id", UUID(as_uuid=True),
                  sa.ForeignKey("capa_root_cause_verification.verification_id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("task_id", "idempotency_key", name="uq_agent_draft_request_key"),
        sa.CheckConstraint("approval_mode IN ('auto','manual','full')", name="ck_agent_draft_request_mode"),
        sa.CheckConstraint("status IN ('pending','saved','cancelled')", name="ck_agent_draft_request_status"),
        sa.CheckConstraint("(status = 'saved') = (verification_id IS NOT NULL)", name="ck_agent_draft_saved_verification"),
        sa.CheckConstraint("recommendation_index BETWEEN 0 AND 19", name="ck_agent_draft_request_index"),
    )


def downgrade() -> None:
    op.drop_table("agent_draft_requests")
    for field in ("initial_approval_mode", "approval_mode"):
        op.drop_constraint(f"ck_agent_tasks_{field}", "agent_tasks", type_="check")
        op.drop_column("agent_tasks", field)
