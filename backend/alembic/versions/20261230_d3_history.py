"""Support bounded D3 history checks across current and superseded imports."""
from alembic import op

revision = "20261230_d3_history"
down_revision = "20261224_mes_scope"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_d3_run_history", "capa_d3_import_run", ["capa_id", "created_at", "run_id"])


def downgrade():
    op.drop_index("ix_d3_run_history", table_name="capa_d3_import_run")
