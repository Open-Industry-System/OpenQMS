"""Enforce MES factory / product line pairs without guessing historical ownership."""
from alembic import op

revision = "20261224_mes_scope"
down_revision = "20261223_spc_window"
branch_labels = None
depends_on = None

_TABLES = {
    "mes_connections": "connection_id",
    "mes_production_orders": "order_id",
    "mes_equipment_status": "record_id",
    "mes_scrap_records": "scrap_id",
    "mes_measurement_ingestions": "ingestion_id",
}


def upgrade():
    op.create_unique_constraint("uq_product_lines_factory_code", "product_lines", ["factory_id", "code"])
    # Quarantine first: a NOT VALID constraint checks even a non-key
    # update to a row created earlier in this same migration transaction.
    op.execute("LOCK TABLE mes_connections IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        UPDATE mes_connections c SET is_active = false, updated_at = now()
        WHERE c.is_active AND NOT EXISTS (
            SELECT 1 FROM product_lines p
            WHERE p.code = c.product_line_code AND p.factory_id = c.factory_id
        )
    """)
    for table, key in _TABLES.items():
        # New writes are checked immediately. Retain historical mismatches for
        # human review rather than changing the ownership of production data.
        op.create_foreign_key(
            f"fk_{table}_factory_line", table, "product_lines",
            ["factory_id", "product_line_code"], ["factory_id", "code"], postgresql_not_valid=True,
        )
        op.execute(f"""
            INSERT INTO audit_logs (log_id, table_name, record_id, action, factory_id, operated_at)
            SELECT gen_random_uuid(), '{table}', m.{key}, 'MES_SCOPE_REVIEW', m.factory_id, now()
            FROM {table} m
            WHERE m.product_line_code IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM product_lines p
                              WHERE p.code = m.product_line_code AND p.factory_id = m.factory_id)
              AND NOT EXISTS (SELECT 1 FROM audit_logs a WHERE a.table_name = '{table}'
                              AND a.record_id = m.{key} AND a.action = 'MES_SCOPE_REVIEW')
        """)


def downgrade():
    # Never re-enable a quarantined feed or erase its review trail on rollback.
    for table in reversed(_TABLES):
        op.drop_constraint(f"fk_{table}_factory_line", table, type_="foreignkey")
    op.drop_constraint("uq_product_lines_factory_code", "product_lines", type_="unique")
