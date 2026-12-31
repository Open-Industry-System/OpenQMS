"""Task-private investigation drafts for the locked tenant schema."""
from pathlib import Path
from runpy import run_path

revision = "tv030_investigation_draft"
down_revision = "tv029_d3_history"
branch_labels = None
depends_on = None

_STEP = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "20261231_investigation_draft.py"


def upgrade():
    run_path(str(_STEP))["upgrade"]()


def downgrade():
    run_path(str(_STEP))["downgrade"]()
