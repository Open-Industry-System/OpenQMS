"""Check the public and tenant migration against isolated pre-guard tables."""
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("path", ["alembic/versions/20261224_mes_scope.py", "alembic_tenant/versions/tv028_mes_scope.py"])
async def test_mes_scope_upgrade_preserves_reviewable_history(db, path):
    migration = run_path(str(Path(__file__).resolve().parents[2] / path))
    ids = {"mes_connections": "connection_id", "mes_production_orders": "order_id",
           "mes_equipment_status": "record_id", "mes_scrap_records": "scrap_id",
           "mes_measurement_ingestions": "ingestion_id"}
    conn = await db.connection()
    await conn.execute(text("CREATE TEMP TABLE product_lines (code text PRIMARY KEY, factory_id int)"))
    await conn.execute(text("INSERT INTO product_lines VALUES ('A', 1), ('B', 2)"))
    await conn.execute(text("""CREATE TEMP TABLE audit_logs (log_id uuid, table_name text, record_id int,
                          action text, factory_id int, operated_at timestamptz)"""))
    for table, key in ids.items():
        await conn.execute(text(f"""CREATE TEMP TABLE {table} ({key} int PRIMARY KEY, product_line_code text,
                              factory_id int, is_active bool DEFAULT true, updated_at timestamptz)"""))
        await conn.execute(text(f"INSERT INTO {table} ({key}, product_line_code, factory_id) VALUES (1,'A',1),(2,'B',1)"))

    def run(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            migration[direction]()

    await conn.run_sync(run, "upgrade")
    assert await conn.scalar(text("SELECT bool_and(is_active = (connection_id = 1)) FROM mes_connections"))
    assert await conn.scalar(text("SELECT count(*) FROM audit_logs WHERE action='MES_SCOPE_REVIEW' AND record_id=2")) == 5
    for table, key in ids.items():
        assert await conn.scalar(text(f"SELECT product_line_code FROM {table} WHERE {key}=2")) == "B"
        with pytest.raises(IntegrityError, match=f"fk_{table}_factory_line"):
            async with conn.begin_nested():
                await conn.execute(text(f"UPDATE {table} SET product_line_code='B' WHERE {key}=1"))

    await conn.run_sync(run, "downgrade")
    assert not await conn.scalar(text("SELECT is_active FROM mes_connections WHERE connection_id=2"))
    await conn.run_sync(run, "upgrade")
    assert await conn.scalar(text("SELECT count(*) FROM audit_logs")) == 5
    for table in ids:
        await conn.execute(text(f"UPDATE {table} SET product_line_code='A' WHERE factory_id=1"))
        await conn.execute(text(f"ALTER TABLE {table} VALIDATE CONSTRAINT fk_{table}_factory_line"))
