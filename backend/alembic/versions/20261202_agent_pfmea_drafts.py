"""Persist employee-reviewed PFMEA revision drafts for sourced Agent tasks."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "20261202_agent_pfmea_drafts"
down_revision = "20261202_agent_result_shares"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_pfmea_revision_drafts",
        sa.Column("draft_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("agent_tasks.task_id"), nullable=False),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("agent_results.result_id"), nullable=False),
        sa.Column("fmea_id", UUID(as_uuid=True), sa.ForeignKey("fmea_documents.fmea_id"), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("approval_mode", sa.String(8), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("source_lock_version", sa.Integer(), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("old_title", sa.String(200), nullable=False),
        sa.Column("proposed_title", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("task_id", "idempotency_key", name="uq_agent_pfmea_draft_key"),
        sa.CheckConstraint("status IN ('pending','draft','cancelled')", name="ck_agent_pfmea_draft_status"),
        sa.CheckConstraint("approval_mode IN ('auto','manual','full')", name="ck_agent_pfmea_draft_mode"),
    )


def downgrade() -> None:
    op.drop_table("agent_pfmea_revision_drafts")
