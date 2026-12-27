"""Guard new ERP supplier mappings and flag existing scope conflicts for review."""

from alembic import op

revision = "20261223_erp_supplier_scope"
down_revision = "20261223_iqc_aql_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_supplier_factory_id", "suppliers", ["factory_id", "supplier_id"])
    # Preserve legacy rows and the existing single-column ON DELETE SET NULL.
    op.create_foreign_key(
        "fk_erp_supplier_factory_target", "erp_suppliers", "suppliers",
        ["factory_id", "openqms_supplier_id"], ["factory_id", "supplier_id"],
        postgresql_not_valid=True,
    )
    # Audit the local row only. Never expose a foreign supplier's identity.
    op.execute("""
        INSERT INTO audit_logs (log_id, table_name, record_id, action, factory_id, operated_at)
        SELECT gen_random_uuid(), 'erp_suppliers', es.erp_supplier_id,
               'ERP_SUPPLIER_SCOPE_REVIEW', es.factory_id, now()
        FROM erp_suppliers es
        LEFT JOIN erp_connections ec ON ec.connection_id = es.connection_id
        LEFT JOIN suppliers s ON s.supplier_id = es.openqms_supplier_id
        WHERE es.openqms_supplier_id IS NOT NULL AND (
            es.factory_id IS DISTINCT FROM ec.factory_id
            OR es.factory_id IS DISTINCT FROM s.factory_id
            OR (es.product_line_code IS NOT NULL AND es.product_line_code IS DISTINCT FROM ec.product_line_code)
            OR s.product_scope IS DISTINCT FROM ec.product_line_code
        ) AND NOT EXISTS (
            SELECT 1 FROM audit_logs a WHERE a.record_id = es.erp_supplier_id
            AND a.table_name = 'erp_suppliers' AND a.action = 'ERP_SUPPLIER_SCOPE_REVIEW'
        )
    """)


def downgrade() -> None:
    op.drop_constraint("fk_erp_supplier_factory_target", "erp_suppliers", type_="foreignkey")
    op.drop_constraint("uq_supplier_factory_id", "suppliers", type_="unique")
