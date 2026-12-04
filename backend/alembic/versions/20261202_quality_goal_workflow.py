"""Preserve submitted goal definitions, approved versions and period evidence."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261202_quality_goal_workflow"
down_revision = "20261202_supplier_admission"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("quality_goals", sa.Column("goal_data", JSONB(), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM quality_goals WHERE goal_data IS NOT NULL)")).scalar():
        raise RuntimeError("质量目标已留存版本和周期证据，降级会丢失正式记录")
    op.drop_column("quality_goals", "goal_data")
