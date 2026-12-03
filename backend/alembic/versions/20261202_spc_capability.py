"""Keep SPC configuration, alarm series and frozen baseline evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261202_spc_capability"
down_revision = "20261202_iqc_measure_evidence"
branch_labels = None
depends_on = None

LIMIT_COLUMNS = ("ucl", "lcl", "cl", "r_ucl", "r_lcl", "r_cl")


def upgrade() -> None:
    for name in ("spec_upper", "spec_lower"):
        op.alter_column("inspection_characteristics", name, existing_type=sa.Numeric(12, 4), nullable=True)
    for name in ("spec_version", "rules_version", "product_no"):
        op.add_column("inspection_characteristics", sa.Column(name, sa.String(100)))
    op.add_column("inspection_characteristics", sa.Column("capability_criterion", postgresql.JSONB()))
    op.add_column("control_limit_snapshots", sa.Column("baseline_evidence", postgresql.JSONB()))
    for name in LIMIT_COLUMNS:
        op.alter_column("control_limit_snapshots", name, type_=sa.Numeric(20, 8), existing_type=sa.Numeric(12, 4))
    op.add_column("spc_alarms", sa.Column("series", sa.String(12)))
    op.add_column("spc_alarms", sa.Column("rules_version", sa.String(100)))
    op.create_check_constraint("ck_spc_alarm_series", "spc_alarms", "series IN ('main', 'range')")


def downgrade() -> None:
    conn = op.get_bind()
    if conn.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM inspection_characteristics WHERE spec_upper IS NULL OR spec_lower IS NULL)")) or (
        conn.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM control_limit_snapshots WHERE baseline_evidence IS NOT NULL)"))
    ) or conn.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM spc_alarms WHERE series = 'range')")):
        raise RuntimeError("Downgrade would discard single-sided specifications or documented SPC evidence")
    op.drop_constraint("ck_spc_alarm_series", "spc_alarms", type_="check")
    op.drop_column("spc_alarms", "rules_version")
    op.drop_column("spc_alarms", "series")
    for name in LIMIT_COLUMNS:
        op.alter_column("control_limit_snapshots", name, type_=sa.Numeric(12, 4), existing_type=sa.Numeric(20, 8))
    op.drop_column("control_limit_snapshots", "baseline_evidence")
    for name in ("capability_criterion", "product_no", "rules_version", "spec_version"):
        op.drop_column("inspection_characteristics", name)
    for name in ("spec_upper", "spec_lower"):
        op.alter_column("inspection_characteristics", name, existing_type=sa.Numeric(12, 4), nullable=False)
