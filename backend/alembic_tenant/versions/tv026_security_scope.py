"""Replay the two business deltas on the maintenance owner's locked tenant schema."""
from pathlib import Path
from runpy import run_path

revision = "tv026_security_scope"
down_revision = "tv025_r6_main_merge"
branch_labels = None
depends_on = None

_STEPS = ("20261223_iqc_aql_scope.py", "20261223_erp_supplier_scope.py")
_DIRECTORY = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def upgrade():
    for filename in _STEPS:
        run_path(str(_DIRECTORY / filename))["upgrade"]()


def downgrade():
    for filename in reversed(_STEPS):
        run_path(str(_DIRECTORY / filename))["downgrade"]()
