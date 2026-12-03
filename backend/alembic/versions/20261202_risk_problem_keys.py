"""Allow independent risk problems and same-day recurrences."""

from alembic import op

revision = "20261202_risk_problem_keys"
down_revision = "20261202_capa_gate_evidence"
branch_labels = None
depends_on = None


def _recreate_indexes(parts: str) -> None:
    op.execute("DROP INDEX idx_risk_alert_unique_pl")
    op.execute("DROP INDEX idx_risk_alert_unique_global")
    op.execute(f"""
        CREATE UNIQUE INDEX idx_risk_alert_unique_pl ON supplier_risk_alerts
        (supplier_id, product_line_code, snapshot_date{parts}) WHERE product_line_code IS NOT NULL
    """)
    op.execute(f"""
        CREATE UNIQUE INDEX idx_risk_alert_unique_global ON supplier_risk_alerts
        (supplier_id, snapshot_date{parts}) WHERE product_line_code IS NULL
    """)


def upgrade() -> None:
    _recreate_indexes(", (coalesce(workflow_data->>'problem_identity', 'supplier_quality'))")


def downgrade() -> None:
    _recreate_indexes("")
