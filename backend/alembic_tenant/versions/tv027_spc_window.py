"""Use the same reviewed SPC indexes in each locked tenant schema."""
from pathlib import Path
from runpy import run_path

revision = "tv027_spc_window"
down_revision = "tv026_security_scope"
branch_labels = None
depends_on = None

_STEP = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "20261223_spc_window.py"


def upgrade():
    run_path(str(_STEP))["upgrade"]()


def downgrade():
    run_path(str(_STEP))["downgrade"]()
