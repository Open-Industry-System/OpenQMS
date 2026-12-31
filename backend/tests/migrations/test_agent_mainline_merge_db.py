"""Real PostgreSQL upgrades from both published heads and an empty database."""
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

MAIN_HEAD = "20261202_agent_scar_drafts"
R6_HEAD = "20261118_r6_security_merge"
R6_PREVIEW_HEAD = "20261116_r6_local_capa_sources"
MERGED_HEAD = "20261231_investigation_draft"


def _config(url):
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    config.set_main_option("sqlalchemy.url", url)
    return config


@pytest.mark.parametrize(
    "predecessor",
    [
        None, "20260929_agent_read_task", "20261009_agent_task_attachments",
        "20261202_iqc_workflow", MAIN_HEAD, R6_HEAD, R6_PREVIEW_HEAD,
    ],
    ids=[
        "empty", "read-task-head", "runtime-head", "module-gates-head",
        "main-head", "r6-head", "r6-preview-head",
    ],
)
def test_merge_upgrade_preserves_both_agent_table_families(mig_db_url, predecessor):
    from tests.migrations.test_agent_readonly_controls_delta import _seed_history
    from tests.migrations.test_r6_entry_contracts import _seed_r6

    config = _config(mig_db_url)
    if predecessor is not None:
        command.upgrade(config, predecessor)
    engine = sa.create_engine(mig_db_url.replace("postgresql+asyncpg://", "postgresql+psycopg://"))
    query = None
    try:
        with engine.begin() as connection:
            if predecessor == MAIN_HEAD:
                ids = _seed_history(connection)
                connection.execute(sa.text("""
                    UPDATE capa_eightd SET gate_evidence = '{"release":{"evidence":"existing"}}'::jsonb
                    WHERE report_id = :capa
                """), ids)
                connection.execute(sa.text("""
                    UPDATE agent_tasks SET approval_mode = 'full' WHERE task_id = :task
                """), ids)
                query = sa.text("""
                    SELECT jsonb_build_array(c.gate_evidence, t.approval_mode)
                    FROM capa_eightd c JOIN agent_tasks t ON t.target_capa_id = c.report_id
                    WHERE c.report_id = :capa AND t.task_id = :task
                """)
            elif predecessor in {R6_HEAD, R6_PREVIEW_HEAD}:
                ids = _seed_r6(connection)
                query = sa.text("""
                    SELECT to_jsonb(s) FROM capa_r6_source_origins s WHERE source_id = :source_id
                """)
            if query is not None:
                before = connection.execute(query, ids).scalar_one()
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.scalars(sa.text("SELECT version_num FROM public.alembic_version")).all() == [MERGED_HEAD]
            if query is not None:
                assert connection.execute(query, ids).scalar_one() == before
            inspector = sa.inspect(connection)
            tables = set(inspector.get_table_names(schema="public"))
            assert {
                "agent_read_tasks", "agent_tasks", "agent_runs", "agent_task_grants",
                "agent_task_messages", "agent_plugin_installations", "agent_plugin_grants",
                "agent_task_attachments", "tenant_attachment_storage_disposals",
                "agent_draft_requests", "agent_result_shares", "agent_pfmea_revision_drafts",
                "agent_scar_drafts", "agent_investigation_drafts", "iqc_inventory_events",
                "capa_r6_source_origins", "capa_r6_legacy_captures", "capa_r6_local_sources",
            } <= tables
            assert any(
                fk["constrained_columns"] == ["capa_id", "factory_id"]
                and fk["referred_table"] == "capa_eightd"
                and fk["referred_columns"] == ["report_id", "factory_id"]
                for fk in inspector.get_foreign_keys("agent_read_tasks", schema="public")
            )
            assert {item["name"] for item in inspector.get_indexes("agent_read_tasks", schema="public")} == {
                "ix_agent_read_tasks_initiator_status", "ix_agent_read_tasks_expires_at",
            }
            assert {item["name"] for item in inspector.get_check_constraints("agent_read_tasks", schema="public")} == {
                "ck_agent_read_task_status", "ck_agent_read_task_capability", "ck_agent_read_task_expiry",
            }
    finally:
        engine.dispose()
