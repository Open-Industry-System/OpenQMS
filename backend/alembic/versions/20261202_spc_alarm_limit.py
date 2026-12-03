"""Retain the control-limit snapshot used to trigger a new SPC alarm."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261202_spc_alarm_limit"
down_revision = "20261202_iqc_part_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("spc_alarms", sa.Column("control_limit_snapshot_id", postgresql.UUID(as_uuid=True)))
    op.create_foreign_key(
        "fk_spc_alarms_control_limit_snapshot",
        "spc_alarms",
        "control_limit_snapshots",
        ["control_limit_snapshot_id"],
        ["snapshot_id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_spc_alarms_control_limit_snapshot_id", "spc_alarms", ["control_limit_snapshot_id"])


def downgrade() -> None:
    op.drop_index("ix_spc_alarms_control_limit_snapshot_id", table_name="spc_alarms")
    op.drop_constraint("fk_spc_alarms_control_limit_snapshot", "spc_alarms", type_="foreignkey")
    op.drop_column("spc_alarms", "control_limit_snapshot_id")
