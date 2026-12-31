"""Pure graph checks: no application imports or database fixtures."""
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[2]
MERGE = "20261102_agent_mainline_merge"
PARENTS = {"20260929_agent_read_task", "20261009_agent_task_attachments"}


def _scripts(directory):
    config = Config()
    config.set_main_option("script_location", str(ROOT / directory))
    return ScriptDirectory.from_config(config)


def test_public_head_merges_both_published_agent_branches():
    scripts = _scripts("alembic")
    assert scripts.get_heads() == ["20261231_qms_prototype_merge"]
    assert scripts.get_revision("20261113_d4_recovery").down_revision == "20261109_d4_text_delivery"
    assert scripts.get_revision("20261109_d4_text_delivery").down_revision == MERGE
    merge = scripts.get_revision(MERGE)
    assert set(merge.down_revision) == PARENTS
    ancestors = {item.revision for item in scripts.walk_revisions()}
    assert PARENTS <= ancestors
    assert len(MERGE) <= 32


def test_tenant_head_adds_read_tasks_without_replaying_public_history():
    scripts = _scripts("alembic_tenant")
    assert scripts.get_heads() == ["tv033_qms_prototype_merge"]
    assert scripts.get_revision("tv008_d4_recovery").down_revision == "tv007_d4_text_delivery"
    assert scripts.get_revision("tv007_d4_text_delivery").down_revision == "tv006_agent_read_tasks"
    assert scripts.get_revision("tv006_agent_read_tasks").down_revision == "tv005_agent_task_attachments"
    assert {item.revision for item in scripts.walk_revisions()} == {
        "tv033_qms_prototype_merge", "tv032_impact_mappings", "tv030_investigation_draft", "tv031_r7_d3_merge", "tv029_d3_history", "tv030_fmea_decisions",
        "tv029_r7_security_merge", "tv026_r7_pfmea_impact",
        "tv028_mes_scope", "tv027_spc_window", "tv026_security_scope", "tv025_r6_main_merge", "tv015_module_gate_evidence", "tv016_agent_product_gates",
        "tv024_r6_local_capa_sources", "tv023_r6_legacy_capture", "tv022_r6_local_snapshot", "tv021_r6_manual_receipts", "tv020_r6_local_closure", "tv019_r6_verify_origins", "tv018_r6_d4_withdraw", "tv017_r6_d4_inputs", "tv016_r6_source_epoch", "tv015_r6_entry_contracts", "tv014_r5_responses", "tv013_r5_main_merge", "tv010_refresh_sessions", "tv012_r5_models", "tv011_r5_d5_basis", "tv010_r5_d5_proposals", "tv009_r4b_main_merge", "tv007_characteristic_refs", "tv008_d4_recovery", "tv007_d4_text_delivery", "tv006_agent_read_tasks", "tv005_agent_task_attachments",
        "tv004_agent_readonly_controls", "tv003_agent_readonly_delivery",
        "tv002_agent_task_core", "tv001_business_snapshot",
    }
    assert len("tv006_agent_read_tasks") <= 32


def test_tenant_read_task_delta_matches_published_public_ddl():
    import ast

    public = ast.parse((ROOT / "alembic/versions/20260929_agent_read_task.py").read_text())
    tenant_path = ROOT / "alembic_tenant/versions/tv006_agent_read_tasks.py"
    assert tenant_path.exists(), "reviewed tenant read-task delta is required"
    tenant = ast.parse(tenant_path.read_text())
    for name in ("upgrade", "downgrade"):
        original = next(node for node in public.body if isinstance(node, ast.FunctionDef) and node.name == name)
        delta = next(node for node in tenant.body if isinstance(node, ast.FunctionDef) and node.name == name)
        assert ast.dump(original, include_attributes=False) == ast.dump(delta, include_attributes=False)
    merge = _scripts("alembic").get_revision(MERGE).module
    assert merge.upgrade() is None
    assert merge.downgrade() is None
    assert not any(isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app")
                   for node in tenant.body)
    assert not any(isinstance(node, ast.Import) and any(alias.name.startswith("app") for alias in node.names)
                   for node in tenant.body)
