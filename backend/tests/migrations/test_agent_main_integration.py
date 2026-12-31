"""No-DB contracts for reconciling the two already-shipped Agent foundations."""
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.services import tenant_migrator, tenant_schema_diff

PUBLIC_HEAD = "20261231_qms_prototype_merge"
TENANT_HEAD = "tv033_qms_prototype_merge"
ROOT = Path(__file__).resolve().parents[2]


def test_integrated_public_head_retains_both_existing_branches():
    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == [PUBLIC_HEAD]
    assert set(script.get_revision(PUBLIC_HEAD).down_revision) == {"20261231_impact_mappings", "20261231_investigation_draft"}
    assert script.get_revision("20261231_investigation_draft").down_revision == "20261230_d3_history"
    assert script.get_revision("20261231_impact_mappings").down_revision == "20261231_r7_d3_merge"
    assert set(script.get_revision("20261231_r7_d3_merge").down_revision) == {"20261228_fmea_decisions", "20261230_d3_history"}
    assert script.get_revision("20261230_d3_history").down_revision == "20261224_mes_scope"
    assert script.get_revision("20261228_fmea_decisions").down_revision == "20261227_r7_security_merge"
    assert set(script.get_revision("20261227_r7_security_merge").down_revision) == {
        "20261224_mes_scope", "20261225_r7_pfmea_impact",
    }
    assert script.get_revision("20261224_mes_scope").down_revision == "20261223_spc_window"
    assert script.get_revision("20261225_r7_pfmea_impact").down_revision == "20261205_r6_main_merge"
    assert script.get_revision("20261223_spc_window").down_revision == "20261223_attachment_budget"
    assert script.get_revision("20261223_attachment_budget").down_revision == "20261223_erp_supplier_scope"
    assert script.get_revision("20261223_erp_supplier_scope").down_revision == "20261223_iqc_aql_scope"
    assert script.get_revision("20261223_iqc_aql_scope").down_revision == "20261205_r6_main_merge"
    assert set(script.get_revision("20261205_r6_main_merge").down_revision) == {
        "20261118_r6_security_merge", "20261202_agent_scar_drafts",
    }
    revisions = {rev.revision for rev in script.walk_revisions()}
    assert {"20260929_agent_read_task", "20261009_agent_task_attachments"} <= revisions
    assert set(script.get_revision("20261114_r4b_main_merge").down_revision) == {
        "20261108_merge_characteristics", "20261113_d4_recovery",
    }


def test_integrated_tenant_head_is_reviewed_and_preserves_frozen_chain():
    from alembic_tenant import REVIEWED_REVISIONS

    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "alembic_tenant"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_heads() == [TENANT_HEAD]
    assert set(script.get_revision(TENANT_HEAD).down_revision) == {"tv032_impact_mappings", "tv030_investigation_draft"}
    assert script.get_revision("tv030_investigation_draft").down_revision == "tv029_d3_history"
    assert script.get_revision("tv032_impact_mappings").down_revision == "tv031_r7_d3_merge"
    assert set(script.get_revision("tv031_r7_d3_merge").down_revision) == {"tv030_fmea_decisions", "tv029_d3_history"}
    assert script.get_revision("tv029_d3_history").down_revision == "tv028_mes_scope"
    assert script.get_revision("tv030_fmea_decisions").down_revision == "tv029_r7_security_merge"
    assert set(script.get_revision("tv029_r7_security_merge").down_revision) == {
        "tv028_mes_scope", "tv026_r7_pfmea_impact",
    }
    assert script.get_revision("tv028_mes_scope").down_revision == "tv027_spc_window"
    assert script.get_revision("tv026_r7_pfmea_impact").down_revision == "tv025_r6_main_merge"
    assert script.get_revision("tv027_spc_window").down_revision == "tv026_security_scope"
    assert script.get_revision("tv026_security_scope").down_revision == "tv025_r6_main_merge"
    assert set(script.get_revision("tv025_r6_main_merge").down_revision) == {
        "tv024_r6_local_capa_sources", "tv016_agent_product_gates",
    }
    assert REVIEWED_REVISIONS == (
        "tv001_business_snapshot", "tv002_agent_task_core", "tv003_agent_readonly_delivery",
        "tv004_agent_readonly_controls", "tv005_agent_task_attachments", "tv006_agent_read_tasks",
        "tv007_characteristic_refs", "tv007_d4_text_delivery", "tv008_d4_recovery", "tv009_r4b_main_merge",
        "tv010_refresh_sessions", "tv010_r5_d5_proposals", "tv011_r5_d5_basis", "tv012_r5_models",
        "tv013_r5_main_merge", "tv014_r5_responses",
        "tv015_r6_entry_contracts", "tv016_r6_source_epoch", "tv017_r6_d4_inputs", "tv018_r6_d4_withdraw",
        "tv019_r6_verify_origins", "tv020_r6_local_closure", "tv021_r6_manual_receipts",
        "tv022_r6_local_snapshot", "tv023_r6_legacy_capture", "tv024_r6_local_capa_sources",
        "tv015_module_gate_evidence", "tv016_agent_product_gates", "tv025_r6_main_merge",
        "tv026_security_scope", "tv027_spc_window", "tv028_mes_scope",
        "tv026_r7_pfmea_impact", "tv029_r7_security_merge", "tv030_fmea_decisions",
        "tv029_d3_history", "tv031_r7_d3_merge", "tv032_impact_mappings", "tv030_investigation_draft", TENANT_HEAD,
    )
    assert tenant_migrator.REVISION == TENANT_HEAD


@pytest.mark.asyncio
async def test_tv005_upgrade_rechecks_predecessor_and_uses_owned_delta():
    calls = []

    class Maintenance:
        async def schema_state(self):
            return "latest_predecessor"

        async def compare_schema(self, reference, manifest, **kwargs):
            calls.append(("compare", reference, kwargs))
            return []

        async def run_migration(self, revision):
            calls.append(("upgrade", revision))

    await tenant_migrator.migrate_if_needed(Maintenance(), None)
    assert calls == [
        ("compare", "public", {"predecessor": "tv005_agent_task_attachments"}),
        ("upgrade", TENANT_HEAD),
    ]


@pytest.mark.asyncio
async def test_tv005_parity_excludes_only_reviewed_reference_addition(monkeypatch):
    read_task = ("table", "agent_read_tasks")
    existing = ("table", "agent_tasks")
    objects = {"public": {existing: "existing", read_task: "new"},
               "tenant_contract": {existing: "existing"}}

    async def load(connection, schema):
        return objects[schema]

    monkeypatch.setattr(tenant_schema_diff, "_objects", load)
    compare = tenant_schema_diff.compare_business_schema
    kwargs = dict(predecessor="tv005_agent_task_attachments")
    assert await compare(None, "public", "tenant_contract", tenant_schema_diff.load_snapshot_manifest(), **kwargs) == []
    # A partially applied tenant delta must never be hidden by filtering both sides.
    objects["tenant_contract"][read_task] = "partial"
    assert await compare(None, "public", "tenant_contract", tenant_schema_diff.load_snapshot_manifest(), **kwargs)


def test_model_registry_includes_both_foundations_without_duplicate_exports():
    import app.models as models
    from app.database import TenantBase

    expected = {"agent_read_tasks", "agent_tasks", "agent_runs", "agent_plugin_installations",
                "agent_task_attachments", "agent_readonly_checkpoints"}
    assert expected <= set(TenantBase.metadata.tables)
    assert "AgentReadTask" in models.__all__
    assert len(models.__all__) == len(set(models.__all__))


def test_tenant_read_task_ddl_and_downgrade_equal_main_contract():
    import io
    import runpy
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    def ddl(path, action):
        output = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
        migration = runpy.run_path(str(path))
        with Operations.context(context):
            migration[action]()
        return output.getvalue()

    public = ROOT / "alembic/versions/20260929_agent_read_task.py"
    tenant = ROOT / "alembic_tenant/versions/tv006_agent_read_tasks.py"
    for action in ("upgrade", "downgrade"):
        assert ddl(tenant, action) == ddl(public, action)
    rollback = ddl(tenant, "downgrade")
    assert "DROP TABLE agent_read_tasks" in rollback
    assert "DROP TABLE agent_tasks" not in rollback


@pytest.mark.asyncio
async def test_tv005_damage_refuses_before_running_any_delta():
    from app.core.tenant_transaction import TenantUnavailable

    class Damaged:
        async def schema_state(self):
            return "latest_predecessor"

        async def compare_schema(self, *args, **kwargs):
            return ["unexpected object"]

        async def run_migration(self, revision):
            pytest.fail("damaged predecessor must not run a migration")

    with pytest.raises(TenantUnavailable, match="partial or unknown"):
        await tenant_migrator.migrate_if_needed(Damaged(), None)


@pytest.mark.requires_db
@pytest.mark.parametrize("source", [None, "20260929_agent_read_task", "20261009_agent_task_attachments", "20261108_merge_characteristics", "20261113_d4_recovery"])
def test_each_existing_public_branch_upgrades_to_integrated_head(mig_db_url, source):
    import sqlalchemy as sa
    from alembic import command

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", mig_db_url)
    if source is not None:
        command.upgrade(cfg, source)
    command.upgrade(cfg, PUBLIC_HEAD)
    engine = sa.create_engine(mig_db_url.replace("postgresql+asyncpg://", "postgresql+psycopg://"))
    try:
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == PUBLIC_HEAD
            assert {"agent_read_tasks", "agent_tasks", "agent_task_attachments"} <= set(sa.inspect(connection).get_table_names())
    finally:
        engine.dispose()


@pytest.mark.requires_db
@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor,public_predecessor", [("tv005_agent_task_attachments", "20261009_agent_task_attachments"), ("tv006_agent_read_tasks", "20261103_merge_agent_foundations"), ("tv007_characteristic_refs", "20261108_merge_characteristics"), ("tv008_d4_recovery", "20261113_d4_recovery")])
async def test_owned_upgrade_parity_and_roundtrip_preserve_existing_history(mig_db_url, monkeypatch, predecessor, public_predecessor):
    import asyncio
    from uuid import uuid4
    import sqlalchemy as sa
    from alembic import command
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool
    from app.schemas.platform import TenantCreateRequest
    from tests.migrations.test_agent_readonly_controls_delta import _seed_history, _history_rows

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", mig_db_url)
    await asyncio.to_thread(command.upgrade, cfg, public_predecessor)
    engine = create_async_engine(mig_db_url, poolclass=NullPool)
    monkeypatch.setattr(tenant_migrator, "engine", engine)
    monkeypatch.setattr(tenant_migrator, "REVISION", predecessor)
    try:
        tenant = await tenant_migrator.provision_new(TenantCreateRequest(
            name="Integrated upgrade", slug="integration-" + uuid4().hex[:12],
            admin_email="integration@example.test", admin_password="IntegrationTest123!",
        ))
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync: _seed_history(sync, tenant.schema_name, True, True))
            before = await connection.run_sync(lambda sync: _history_rows(sync, tenant.schema_name, True, True))
        await asyncio.to_thread(command.upgrade, cfg, PUBLIC_HEAD)
        monkeypatch.setattr(tenant_migrator, "REVISION", TENANT_HEAD)
        tenant = await tenant_migrator.resume_tenant(tenant.id)
        async with tenant_migrator.maintenance_connection(engine, tenant.id) as maintenance:
            assert await maintenance.compare_schema("public", tenant_schema_diff.load_snapshot_manifest()) == []
            rollback_target = ("tv006_agent_read_tasks" if predecessor in {
                "tv007_characteristic_refs", "tv008_d4_recovery"} else predecessor)
            await maintenance.run_downgrade(rollback_target)
            assert await maintenance.compare_schema("public", tenant_schema_diff.load_snapshot_manifest(),
                                                     predecessor=rollback_target) == []
            await maintenance.run_migration(TENANT_HEAD)
            assert await maintenance.compare_schema("public", tenant_schema_diff.load_snapshot_manifest()) == []
        async with engine.connect() as connection:
            assert await connection.scalar(sa.text(f'SELECT version_num FROM "{tenant.schema_name}".tenant_schema_version')) == TENANT_HEAD
            modes = (await connection.execute(sa.text(
                f'SELECT initial_approval_mode, approval_mode FROM "{tenant.schema_name}".agent_tasks'
            ))).one()
            assert modes == ("manual", "manual")
            assert await connection.scalar(sa.text(
                f'SELECT source_object_id FROM "{tenant.schema_name}".agent_projection_receipts'
            )) is None
            assert await connection.run_sync(lambda sync: _history_rows(sync, tenant.schema_name, True, True)) == before
    finally:
        await engine.dispose()
