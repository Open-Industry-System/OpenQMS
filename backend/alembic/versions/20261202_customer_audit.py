"""Persist customer audit identity, finding identity and evidence history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261202_customer_audit"
down_revision = "20261202_cq_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("audit_plans", sa.Column("customer_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_audit_plans_customer", "audit_plans", "customers", ["customer_id"], ["customer_id"], ondelete="RESTRICT"
    )
    op.add_column("audit_plans", sa.Column("customer_report_no", sa.String(100), nullable=True))
    op.add_column("audit_plans", sa.Column("customer_audit_data", postgresql.JSONB(), nullable=True))
    op.create_unique_constraint("uq_audit_plans_customer_report", "audit_plans", ["customer_id", "customer_report_no"])
    op.add_column("audit_findings", sa.Column("customer_finding_no", sa.String(100), nullable=True))
    op.add_column("audit_findings", sa.Column("customer_audit_data", postgresql.JSONB(), nullable=True))
    op.create_unique_constraint("uq_audit_findings_customer_number", "audit_findings", ["audit_id", "customer_finding_no"])


def downgrade():
    op.drop_constraint("uq_audit_findings_customer_number", "audit_findings", type_="unique")
    op.drop_column("audit_findings", "customer_audit_data")
    op.drop_column("audit_findings", "customer_finding_no")
    op.drop_constraint("uq_audit_plans_customer_report", "audit_plans", type_="unique")
    op.drop_column("audit_plans", "customer_audit_data")
    op.drop_column("audit_plans", "customer_report_no")
    op.drop_constraint("fk_audit_plans_customer", "audit_plans", type_="foreignkey")
    op.drop_column("audit_plans", "customer_id")
