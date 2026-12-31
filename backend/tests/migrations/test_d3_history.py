"""The D3 cap must include old generations without scanning unrelated CAPAs."""
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("path", [
    "alembic/versions/20261230_d3_history.py", "alembic_tenant/versions/tv029_d3_history.py",
])
async def test_d3_history_index_preserves_all_generations(db, path):
    migration = run_path(str(Path(__file__).resolve().parents[2] / path))
    conn = await db.connection()
    await conn.execute(text("""CREATE TEMP TABLE capa_d3_import_run
        (capa_id int, created_at timestamptz, run_id int, is_current boolean)"""))
    await conn.execute(text("""INSERT INTO capa_d3_import_run VALUES
        (1, now(), 1, false), (1, now(), 2, true)"""))

    def run(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            migration[direction]()

    for direction in ("upgrade", "downgrade", "upgrade"):
        await conn.run_sync(run, direction)
        definition = await conn.scalar(text(
            "SELECT pg_get_indexdef(to_regclass('pg_temp.ix_d3_run_history'))"
        ))
        if direction == "upgrade":
            assert definition.endswith("(capa_id, created_at, run_id)")
        else:
            assert definition is None
        assert (await conn.execute(text(
            "SELECT run_id, is_current FROM capa_d3_import_run ORDER BY run_id"
        ))).all() == [(1, False), (2, True)]
