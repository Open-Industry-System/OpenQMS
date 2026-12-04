"""Apply the Agent product schema inside the locked tenant migration."""
from pathlib import Path
from runpy import run_path

revision = "tv016_agent_product_gates"
down_revision = "tv015_module_gate_evidence"
branch_labels = None
depends_on = None

_AGENT_PRODUCT_STEPS = (
    "20261202_agent_task_start.py",
    "20261202_agent_draft_approval.py",
    "20261202_agent_evidence_sources.py",
    "20261202_agent_result_shares.py",
    "20261202_agent_pfmea_drafts.py",
    "20261202_agent_scar_drafts.py",
)


def _apply(steps, operation):
    directory = Path(__file__).resolve().parents[2] / "alembic" / "versions"
    for filename in steps:
        run_path(str(directory / filename))[operation]()


def upgrade():
    _apply(_AGENT_PRODUCT_STEPS, "upgrade")


def downgrade():
    _apply(reversed(_AGENT_PRODUCT_STEPS), "downgrade")
