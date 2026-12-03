"""Apply the fixed module-evidence delta inside the caller's locked tenant transaction."""
from pathlib import Path
from runpy import run_path

revision = "tv015_module_gate_evidence"
down_revision = "tv014_r5_responses"
branch_labels = None
depends_on = None

# Reuse the same schema-relative operations for both histories. The tenant
# environment still owns its search path, lock, transaction, and revision table.
_MODULE_GATE_STEPS = (
    '20261202_ppap_customer_export.py',
    '20261202_scar_reply_versions.py',
    '20261202_scar_effectiveness.py',
    '20261202_msa_metric_availability.py',
    '20261202_scar_issuance.py',
    '20261202_iqc_inventory.py',
    '20261202_iqc_part_revision.py',
    '20261202_spc_alarm_limit.py',
    '20261202_spc_sample_reaction.py',
    '20261202_iqc_measure_evidence.py',
    '20261202_spc_capability.py',
    '20261202_spc_plan_binding.py',
    '20261202_apqp_gate_evidence.py',
    '20261202_cq_evidence.py',
    '20261202_customer_audit.py',
    '20261202_supplier_review.py',
    '20261202_rma_receipts.py',
    '20261202_internal_audit.py',
    '20261202_ppap_review_evidence.py',
    '20261202_ppap_archive.py',
    '20261202_ppap_disposition.py',
    '20261202_supplier_admission.py',
    '20261202_quality_goal_workflow.py',
    '20261202_management_review.py',
    '20261202_supplier_risk_evidence.py',
    '20261202_factory_grant_history.py',
    '20261202_capa_gate_evidence.py',
    '20261202_risk_problem_keys.py',
    '20261202_iqc_workflow.py',
)


def _apply(steps, operation):
    directory = Path(__file__).resolve().parents[2] / "alembic" / "versions"
    for filename in steps:
        run_path(str(directory / filename))[operation]()


def upgrade():
    _apply(_MODULE_GATE_STEPS, "upgrade")


def downgrade():
    _apply(reversed(_MODULE_GATE_STEPS), "downgrade")
