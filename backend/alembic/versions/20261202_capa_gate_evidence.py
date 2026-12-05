"""Keep verified corrective actions and release evidence with the CAPA record."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261202_capa_gate_evidence"
down_revision = "20261202_factory_grant_history"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("capa_eightd", sa.Column("gate_evidence", JSONB(), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM capa_eightd WHERE gate_evidence IS NOT NULL)")).scalar():
        raise RuntimeError("CAPA 已保存更正、验证或放行证据，降级会丢失正式记录")
    op.drop_column("capa_eightd", "gate_evidence")
