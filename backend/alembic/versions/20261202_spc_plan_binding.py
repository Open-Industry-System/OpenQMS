"""Keep a chart's approved control-plan measurement binding."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261202_spc_plan_binding"
down_revision = "20261202_spc_capability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("inspection_characteristics", sa.Column("plan_binding", postgresql.JSONB()))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM inspection_characteristics WHERE plan_binding IS NOT NULL)")):
        raise RuntimeError("Downgrade would lose chart measurement bindings")
    op.drop_column("inspection_characteristics", "plan_binding")
