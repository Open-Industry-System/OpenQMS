"""Enforce the same MES factory constraints in each locked tenant schema."""
from pathlib import Path
from runpy import run_path

revision = "tv028_mes_scope"
down_revision = "tv027_spc_window"
branch_labels = None
depends_on = None

_STEP = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "20261224_mes_scope.py"


def upgrade():
    run_path(str(_STEP))["upgrade"]()


def downgrade():
    run_path(str(_STEP))["downgrade"]()
