"""Add the IQC inventory execution and confirmation ledger."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID


revision = "20261202_iqc_inventory"
down_revision = "20261202_scar_issuance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "iqc_inventory_events",
        sa.Column("event_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("inspection_id", UUID(as_uuid=True), sa.ForeignKey("iqc_inspections.inspection_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("related_event_id", UUID(as_uuid=True), sa.ForeignKey("iqc_inventory_events.event_id", ondelete="RESTRICT")),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("event_key", sa.String(350), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("operated_by", UUID(as_uuid=True), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("inspection_id", "sequence", name="uq_iqc_inventory_sequence"),
        sa.UniqueConstraint("inspection_id", "event_key", name="uq_iqc_inventory_event_key"),
    )


def downgrade() -> None:
    op.drop_table("iqc_inventory_events")
