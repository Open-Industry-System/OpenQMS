"""Exercise public and tenant SPC upgrades against isolated legacy alarms."""
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("path", ["alembic/versions/20261223_spc_window.py", "alembic_tenant/versions/tv027_spc_window.py"])
async def test_spc_upgrade_preserves_alarm_identity_and_history(db, path):
    migration = run_path(str(Path(__file__).resolve().parents[2] / path))
    for ddl in (
        "CREATE TEMP TABLE spc_alarms (ic_id int, batch_id int, rule_no int, series varchar(12), status text)",
        "CREATE TEMP TABLE sample_batches (ic_id int, sampled_at timestamptz, batch_id int, is_locked bool, "
        "created_at timestamptz, inspected_count int)",
        "CREATE TEMP TABLE sample_values (batch_id int, sequence_no int)",
        "INSERT INTO spc_alarms VALUES (1,1,1,NULL,'closed'), (1,1,1,'range','open'), (1,NULL,1,'main','closed')",
    ):
        await db.execute(text(ddl))

    def run(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            migration[direction]()

    conn = await db.connection()
    duplicate = text("INSERT INTO spc_alarms VALUES (1,1,1,'main','open')")
    async with conn.begin_nested() as legacy:
        await conn.execute(duplicate)
        with pytest.raises(DBAPIError, match="Review duplicate SPC alarms"):
            async with conn.begin_nested():
                await conn.run_sync(run, "upgrade")
        assert await conn.scalar(text("SELECT count(*) FROM spc_alarms")) == 4
        await legacy.rollback()
    await conn.run_sync(run, "upgrade")
    with pytest.raises(IntegrityError):
        async with conn.begin_nested():
            await conn.execute(duplicate)
    await conn.execute(text("INSERT INTO spc_alarms VALUES (1,1,2,'main','open'), (1,NULL,1,'main','closed')"))
    assert await conn.scalar(text("""
        SELECT count(*) FROM pg_index WHERE indrelid IN
        ('pg_temp.spc_alarms'::regclass, 'pg_temp.sample_batches'::regclass, 'pg_temp.sample_values'::regclass)
    """)) == 5
    await conn.run_sync(run, "downgrade")
    await conn.execute(duplicate)
    assert await conn.scalar(text("SELECT count(*) FROM spc_alarms")) == 6
