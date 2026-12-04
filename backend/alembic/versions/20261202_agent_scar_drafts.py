"""Store employee-reviewed Agent SCAR drafts against existing business records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "20261202_agent_scar_drafts"
down_revision = "20261202_agent_pfmea_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_scar_drafts",
        sa.Column("draft_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("task_id", UUID(as_uuid=True), sa.ForeignKey("agent_tasks.task_id"), nullable=False),
        sa.Column("result_id", UUID(as_uuid=True), sa.ForeignKey("agent_results.result_id"), nullable=False),
        sa.Column("supplier_id", UUID(as_uuid=True), sa.ForeignKey("suppliers.supplier_id"), nullable=False),
        sa.Column("inspection_id", UUID(as_uuid=True), sa.ForeignKey("iqc_inspections.inspection_id"), nullable=False),
        sa.Column("scar_id", UUID(as_uuid=True), sa.ForeignKey("supplier_scars.scar_id"), unique=True),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("approval_mode", sa.String(8), nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("part_no", sa.String(100), nullable=False),
        sa.Column("lot_no", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("requested_action", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("task_id", "idempotency_key", name="uq_agent_scar_draft_key"),
        sa.CheckConstraint("status IN ('pending','saved','cancelled')", name="ck_agent_scar_draft_status"),
        sa.CheckConstraint("approval_mode IN ('auto','manual','full')", name="ck_agent_scar_draft_mode"),
        sa.CheckConstraint("(status = 'saved') = (scar_id IS NOT NULL)", name="ck_agent_scar_saved_draft"),
    )


def downgrade() -> None:
    op.drop_table("agent_scar_drafts")
