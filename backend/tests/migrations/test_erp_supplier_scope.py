"""Exercise the supplier migration against isolated legacy rows."""
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_erp_supplier_migration_preserves_and_audits_existing_conflicts(db):
    migration = run_path(str(Path(__file__).resolve().parents[2] / "alembic/versions/20261223_erp_supplier_scope.py"))
    for ddl in (
        "CREATE TEMP TABLE suppliers (supplier_id int, factory_id int, product_scope text)",
        "CREATE TEMP TABLE erp_connections (connection_id int, factory_id int, product_line_code text)",
        "CREATE TEMP TABLE erp_suppliers (erp_supplier_id int, factory_id int, connection_id int, "
        "openqms_supplier_id int, product_line_code text)",
        "CREATE TEMP TABLE audit_logs (log_id uuid, table_name text, record_id int, "
        "action text, factory_id int, operated_at timestamptz)",
        "INSERT INTO suppliers VALUES (10, 1, 'A'), (11, 2, 'A'), (12, 1, 'B')",
        "INSERT INTO erp_connections VALUES (1, 1, 'A'), (2, 1, NULL)",
        "INSERT INTO erp_suppliers VALUES (1, 1, 1, 10, NULL), (2, 1, 1, 11, NULL), "
        "(3, 1, 1, 12, NULL), (4, 1, 1, NULL, NULL), (5, 1, 2, 10, 'A')",
    ):
        await db.execute(text(ddl))

    def run(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            migration[direction]()

    connection = await db.connection()
    await connection.run_sync(run, "upgrade")
    assert await db.scalar(text("""
        SELECT convalidated FROM pg_constraint WHERE conname = 'fk_erp_supplier_factory_target'
        AND conrelid = 'pg_temp.erp_suppliers'::regclass
    """)) is False
    assert list(await db.scalars(text(
        "SELECT openqms_supplier_id FROM pg_temp.erp_suppliers ORDER BY erp_supplier_id"
    ))) == [10, 11, 12, None, 10]
    await connection.run_sync(run, "downgrade")
    await connection.run_sync(run, "upgrade")
    assert list(await db.scalars(text(
        "SELECT record_id FROM pg_temp.audit_logs WHERE action = 'ERP_SUPPLIER_SCOPE_REVIEW' ORDER BY record_id"
    ))) == [2, 3, 5]
