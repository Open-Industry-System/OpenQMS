"""Index D3 import history in each locked tenant schema."""
from pathlib import Path
from runpy import run_path

revision = "tv029_d3_history"
down_revision = "tv028_mes_scope"
branch_labels = None
depends_on = None

_STEP = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "20261230_d3_history.py"


def upgrade():
    run_path(str(_STEP))["upgrade"]()


def downgrade():
    run_path(str(_STEP))["downgrade"]()
