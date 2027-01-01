"""No-DB contract tests for the reviewed tenant read-task delta."""
from unittest.mock import AsyncMock

import pytest

from app.core.tenant_transaction import TenantUnavailable
from app.services import tenant_migrator, tenant_schema_diff

TARGET = "tv033_qms_prototype_merge"


def test_read_tasks_are_reviewed_current_target():
    from alembic_tenant import REVIEWED_REVISIONS

    assert tenant_migrator.REVISION == TARGET
    assert tenant_migrator.LATEST_PREDECESSOR_REVISION == "tv005_agent_task_attachments"
    assert tenant_migrator.PREDECESSOR_REVISION == "tv004_agent_readonly_controls"
    assert tenant_migrator.DELIVERY_PREDECESSOR_REVISION == "tv006_agent_read_tasks"
    assert tenant_migrator.RECOVERY_PREDECESSOR_REVISION == "tv007_d4_text_delivery"
    assert REVIEWED_REVISIONS[-34:] == ("tv007_characteristic_refs", "tv007_d4_text_delivery",
        "tv008_d4_recovery", "tv009_r4b_main_merge", "tv010_refresh_sessions", "tv010_r5_d5_proposals", "tv011_r5_d5_basis", "tv012_r5_models", "tv013_r5_main_merge", "tv014_r5_responses", "tv015_r6_entry_contracts", "tv016_r6_source_epoch", "tv017_r6_d4_inputs",
        "tv018_r6_d4_withdraw", "tv019_r6_verify_origins", "tv020_r6_local_closure",
        "tv021_r6_manual_receipts", "tv022_r6_local_snapshot", "tv023_r6_legacy_capture",
        "tv024_r6_local_capa_sources", "tv015_module_gate_evidence", "tv016_agent_product_gates", "tv025_r6_main_merge", "tv026_security_scope", "tv027_spc_window",
        "tv028_mes_scope", "tv026_r7_pfmea_impact", "tv029_r7_security_merge",
        "tv030_fmea_decisions", "tv029_d3_history", "tv031_r7_d3_merge", "tv032_impact_mappings", "tv030_investigation_draft", TARGET)


@pytest.mark.asyncio
@pytest.mark.parametrize("state,predecessor", [
    ("impact_mappings_head", "tv032_impact_mappings"),
    ("investigation_draft_head", "tv030_investigation_draft"),
    ("r7_d3_head", "tv031_r7_d3_merge"),
    ("d3_history_head", "tv029_d3_history"),
    ("fmea_decisions_head", "tv030_fmea_decisions"),
    ("r7_merged_head", "tv029_r7_security_merge"),
    ("mes_scope_head", "tv028_mes_scope"),
    ("r7_impact_head", "tv026_r7_pfmea_impact"),
    ("spc_window_head", "tv027_spc_window"),
    ("security_scope_head", "tv026_security_scope"),
    ("r6_merged_head", "tv025_r6_main_merge"),
    ("empty", None),
    ("agent_product_predecessor", "tv015_module_gate_evidence"),
    ("agent_product_head", "tv016_agent_product_gates"),
    ("r6_head", "tv024_r6_local_capa_sources"),
    ("r5_responses_predecessor", "tv014_r5_responses"),
    ("r5_predecessor", "tv009_r4b_main_merge"),
    ("r5_head", "tv012_r5_models"),
    ("r5_merge_predecessor", "tv013_r5_main_merge"),
    ("refresh_head", "tv010_refresh_sessions"),
    ("characteristic_predecessor", "tv007_characteristic_refs"),
    ("recovery_head", "tv008_d4_recovery"),
    ("recovery_predecessor", "tv007_d4_text_delivery"),
    ("delivery_predecessor", "tv006_agent_read_tasks"),
    ("latest_predecessor", "tv005_agent_task_attachments"),
    ("predecessor", "tv004_agent_readonly_controls"),
    ("earlier_predecessor", "tv003_agent_readonly_delivery"),
    ("earliest_predecessor", "tv002_agent_task_core"),
    ("ancestor", None),
])
async def test_fresh_and_reviewed_existing_tenants_upgrade_to_read_tasks(state, predecessor):
    maintenance = AsyncMock()
    maintenance.schema_state.return_value = state
    maintenance.compare_schema.return_value = []
    await tenant_migrator.create_schema_if_absent(maintenance, None)
    await tenant_migrator.migrate_if_needed(maintenance, None)
    maintenance.run_migration.assert_awaited_once_with(TARGET)
    if state == "empty":
        maintenance.compare_schema.assert_not_awaited()
    elif state == "ancestor":
        assert maintenance.compare_schema.await_args.kwargs == {"baseline_only": True}
    else:
        assert maintenance.compare_schema.await_args.kwargs == {"predecessor": predecessor}


@pytest.mark.asyncio
async def test_tv005_parity_failure_does_not_migrate():
    maintenance = AsyncMock()
    maintenance.schema_state.return_value = "latest_predecessor"
    maintenance.compare_schema.return_value = ["unexpected object"]
    with pytest.raises(TenantUnavailable, match="partial or unknown"):
        await tenant_migrator.migrate_if_needed(maintenance, None)
    maintenance.run_migration.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor", [
    "tv002_agent_task_core", "tv003_agent_readonly_delivery",
    "tv004_agent_readonly_controls", "tv005_agent_task_attachments",
])
async def test_predecessor_parity_filters_read_tasks_only_on_reference(monkeypatch, predecessor):
    objects = {("table", "agent_read_tasks"): "r",
               ("column", "agent_read_tasks.task_id"): "uuid",
               ("constraint", "agent_read_tasks.ck_agent_read_task_status"): "check",
               ("index", "agent_read_tasks.ix_agent_read_tasks_expires_at"): "index"}
    read = AsyncMock(side_effect=[objects, {}])
    monkeypatch.setattr(tenant_schema_diff, "_objects", read)
    assert await tenant_schema_diff.compare_business_schema(
        None, "public", "tenant_delta", tenant_schema_diff.load_snapshot_manifest(),
        predecessor=predecessor,
    ) == []
    # An unreviewed tenant-side object is never hidden by predecessor filtering.
    read.side_effect = [objects, objects]
    differences = await tenant_schema_diff.compare_business_schema(
        None, "public", "tenant_delta", tenant_schema_diff.load_snapshot_manifest(),
        predecessor=predecessor,
    )
    assert len(differences) == len(objects)


@pytest.mark.asyncio
async def test_tv005_parity_keeps_existing_attachment_objects(monkeypatch):
    objects = {("table", "agent_task_attachments"): "r"}
    monkeypatch.setattr(tenant_schema_diff, "_objects", AsyncMock(side_effect=[objects, {}]))
    differences = await tenant_schema_diff.compare_business_schema(
        None, "public", "tenant_delta", tenant_schema_diff.load_snapshot_manifest(),
        predecessor="tv005_agent_task_attachments",
    )
    assert [(diff.object_type, diff.object_key) for diff in differences] == [
        ("table", "agent_task_attachments")]


@pytest.mark.asyncio
async def test_refresh_predecessor_only_filters_new_public_table(monkeypatch):
    existing = ("column", "control_plan_items.source_characteristic_ref")
    added = {("table", "user_refresh_sessions"): "table",
             ("column", "user_refresh_sessions.token_hash"): "varchar64",
             ("constraint", "user_refresh_sessions.user_refresh_sessions_user_id_fkey"): "tenant fk",
             ("index", "user_refresh_sessions.ix_user_refresh_sessions_user_id"): "index"}
    objects = {"public": {existing: "jsonb", **added}, "tenant_delta": {existing: "jsonb"}}
    async def load(connection, schema):
        return objects[schema]
    monkeypatch.setattr(tenant_schema_diff, "_objects", load)
    compare = tenant_schema_diff.compare_business_schema
    manifest = tenant_schema_diff.load_snapshot_manifest()
    assert await compare(None, "public", "tenant_delta", manifest, predecessor="tv009_r4b_main_merge") == []
    assert await compare(None, "public", "tenant_delta", manifest)
    objects["tenant_delta"][("table", "user_refresh_sessions")] = "partial"
    assert await compare(None, "public", "tenant_delta", manifest, predecessor="tv009_r4b_main_merge")
