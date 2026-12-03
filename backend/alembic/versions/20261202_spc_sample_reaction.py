"""Retain SPC sample identity, corrections, and reviewed alarm reactions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261202_spc_sample_reaction"
down_revision = "20261202_spc_alarm_limit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("inspection_characteristics", sa.Column("unit", sa.String(32)))
    op.add_column("sample_batches", sa.Column("sample_record_id", sa.String(100)))
    op.add_column("sample_batches", sa.Column("submission_hash", sa.String(64)))
    op.add_column("sample_batches", sa.Column("replaces_batch_id", postgresql.UUID(as_uuid=True)))
    op.create_unique_constraint("uq_spc_sample_record", "sample_batches", ["ic_id", "sample_record_id"])
    op.create_unique_constraint("uq_spc_sample_replacement", "sample_batches", ["replaces_batch_id"])
    op.create_foreign_key(
        "fk_spc_sample_replacement", "sample_batches", "sample_batches", ["replaces_batch_id"], ["batch_id"],
    )
    op.add_column("spc_alarms", sa.Column("previous_alarm_id", postgresql.UUID(as_uuid=True)))
    op.add_column("spc_alarms", sa.Column("reaction", postgresql.JSONB()))
    op.add_column("spc_alarms", sa.Column("closed_at", sa.DateTime(timezone=True)))
    op.add_column("spc_alarms", sa.Column("closed_by_id", postgresql.UUID(as_uuid=True)))
    op.create_foreign_key(
        "fk_spc_alarm_previous", "spc_alarms", "spc_alarms", ["previous_alarm_id"], ["alarm_id"], ondelete="SET NULL",
    )
    op.create_foreign_key("fk_spc_alarm_closer", "spc_alarms", "users", ["closed_by_id"], ["user_id"])


def downgrade() -> None:
    conn = op.get_bind()
    if conn.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM sample_batches WHERE replaces_batch_id IS NOT NULL)")) or (
        conn.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM spc_alarms WHERE reaction IS NOT NULL)"))
    ):
        raise RuntimeError("Downgrade would lose signed SPC corrections or alarm reactions")
    op.drop_constraint("fk_spc_alarm_closer", "spc_alarms", type_="foreignkey")
    op.drop_constraint("fk_spc_alarm_previous", "spc_alarms", type_="foreignkey")
    for name in ("closed_by_id", "closed_at", "reaction", "previous_alarm_id"):
        op.drop_column("spc_alarms", name)
    op.drop_constraint("fk_spc_sample_replacement", "sample_batches", type_="foreignkey")
    op.drop_constraint("uq_spc_sample_replacement", "sample_batches", type_="unique")
    op.drop_constraint("uq_spc_sample_record", "sample_batches", type_="unique")
    for name in ("replaces_batch_id", "submission_hash", "sample_record_id"):
        op.drop_column("sample_batches", name)
    op.drop_column("inspection_characteristics", "unit")
