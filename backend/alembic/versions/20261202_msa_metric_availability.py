"""Store unavailable MSA statistics and attribute reference denominators."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_msa_metric_availability"
down_revision = "20261202_scar_effectiveness"
branch_labels = None
depends_on = None

_METRICS = {
    "grr_results": ("ndc", "grr_percent_tol", "grr_percent_tv"),
    "attribute_results": ("effectiveness", "miss_rate", "false_alarm_rate"),
}


def upgrade() -> None:
    for table, columns in _METRICS.items():
        for name in columns:
            op.alter_column(table, name, existing_type=sa.Float(), nullable=True)
    op.add_column("attribute_results", sa.Column("reference_accept_count", sa.Integer()))
    op.add_column("attribute_results", sa.Column("reference_reject_count", sa.Integer()))


def downgrade() -> None:
    for table, columns in _METRICS.items():
        missing = " OR ".join(f"{name} IS NULL" for name in columns)
        if op.get_bind().scalar(sa.text(f"SELECT EXISTS(SELECT 1 FROM {table} WHERE {missing})")):
            raise RuntimeError(f"Cannot downgrade {table}: the previous schema cannot represent unavailable MSA results")
        for name in columns:
            op.alter_column(table, name, existing_type=sa.Float(), nullable=False)
    op.drop_column("attribute_results", "reference_reject_count")
    op.drop_column("attribute_results", "reference_accept_count")
