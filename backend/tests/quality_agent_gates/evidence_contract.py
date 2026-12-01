"""Explicit product gates for Agent evidence, data boundaries and audit."""

import json
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_runtime_event import AgentProjectionReceipt, AgentResult
from app.models.agent_task import AgentRun
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.services.agent_runtime import runtime_access
from tests.services.agent_runtime.conftest import committed_runtime  # noqa: F401
from tests.services.agent_runtime.test_readonly_delivery import context
from tests.services.agent_runtime.test_readonly_delivery import context_delivery as _context_delivery
from tests.services.agent_runtime.test_readonly_outputs import event_body, read, write
from tests.services.agent_runtime.test_runtime_access import SUMMARY, direct_caps, ready_owned  # noqa: F401
from tests.services.agent_runtime.test_runtime_messages import delivery  # noqa: F401
from tests.services.agent_runtime.test_task_reads import activity

pytestmark = pytest.mark.requires_db
context_delivery = _context_delivery

# These are the example capability identifiers from the OpenQMS Agent prototype.
# Requesting them as optional lets the actual capability directory report omissions.
TRIAL_READS = {
    "IQC": "iqc.read_inspection",
    "供应商": "supplier.read_quality",
    "PFMEA": "fmea.read_failure_chain",
    "控制计划": "cp.read_characteristics",
    "ERP": "erp.read_receipt",
    "MES": "mes.read_production",
    "PLM": "plm.read_revision",
}


@pytest.fixture
async def investigation(context_delivery):
    case = context_delivery
    async with case.factory(binding=case.binding) as db:
        installation = await db.get(AgentPluginInstallation, case.plugin_id)
        installation.manifest = {
            **installation.manifest, "optional_capabilities": list(TRIAL_READS.values()),
        }
        await db.commit()
    return case


async def capability_directory(case):
    async with case.factory(binding=case.binding) as db:
        identity = await runtime_access.verify_runtime_identity(db, case.token, case.binding)
        directory = await runtime_access.get_capabilities(db, identity)
    return {item.id: item for item in directory.capabilities}


async def report_snapshot(case):
    async with case.factory(binding=case.binding) as db:
        report = await db.get(CAPAEightD, case.report_id)
        return (report.status, report.d4_root_cause, report.updated_at)


async def investigation_result(case, receipts):
    return await write(case, {
        "idempotency_key": "l1120-investigation",
        "receipt_ids": receipts,
        "payload": {
            "explanations": ["L1120 需要核对生产时的图纸版本，当前根因仍待验证。"],
            "support": ["现有 8D 记录中有一项已完成验证。"],
            "opposition": ["仍有一项验证待完成，工装压伤尚待排查。"],
            "missing_information": ["MES 工单及受影响数量待核实。"],
            "conditional_recommendations": ["确认批次关联后，再划定影响范围。"],
        },
    })


async def test_ag_06_capa_turn_records_two_distinct_calls_and_source_receipts(investigation):
    case = investigation
    before = await report_snapshot(case)
    parent = await context(case)
    verification = await context(case, UUID(parent["report_id"]), "verifications")
    receipts = [parent["receipt_id"], verification["receipt_id"]]
    assert len(set(receipts)) == 2
    event = await write(case, event_body(receipts, key="l1120-read-evidence"), event=True)
    result = await investigation_result(case, receipts)
    timeline = await activity(case)
    for kind, key, saved in (("event", "event_id", event), ("result", "result_id", result)):
        record = next(item["data"] for item in timeline["items"]
                      if item["kind"] == kind and item["data"][key] == saved[key])
        assert record["task_id"] == str(case.task_id)
        assert {source["receipt_id"] for source in record["sources"]} == set(receipts)
        assert all(source["source_capa_id"] == str(case.report_id) for source in record["sources"])
    assert await report_snapshot(case) == before


@pytest.mark.parametrize("module", ["IQC", "供应商", "PFMEA", "控制计划"])
async def test_ag_06_trial_directory_can_resolve_quality_evidence_sources(investigation, module):
    catalog = await capability_directory(investigation)
    assert catalog[SUMMARY].allowed
    prefix = TRIAL_READS[module].split(".", 1)[0] + "."
    assert any(capability.startswith(prefix) for capability in catalog), (
        f"当前试点目录没有 {module} 的已登记读取能力，Harness 无法进入该来源取证"
    )


async def test_ag_07_analysis_preserves_evidence_version_and_distinct_conclusion_fields(context_delivery):
    case = context_delivery
    before = await report_snapshot(case)
    source = await context(case, view="verifications")
    assert {item["conclusion"] for item in source["verifications"]} == {"passed", "pending"}
    result = await investigation_result(case, [source["receipt_id"]])
    reopened = await read(case, result["result_id"])
    assert reopened["payload"] == result["payload"]
    assert reopened["payload"]["support"] and reopened["payload"]["opposition"]
    assert reopened["payload"]["missing_information"] and reopened["payload"]["conditional_recommendations"]
    assert [item["projection_digest"] for item in reopened["sources"]] == [source["projection_digest"]]
    assert await report_snapshot(case) == before


@pytest.mark.parametrize("module", ["ERP", "MES", "PLM"])
async def test_ag_09_trial_can_discover_integration_read_capability(investigation, module):
    catalog = await capability_directory(investigation)
    assert catalog[SUMMARY].allowed
    prefix = TRIAL_READS[module].split(".", 1)[0] + "."
    assert any(capability.startswith(prefix) for capability in catalog), (
        f"当前试点目录没有 {module} 的记录读取能力，暂无法实测该来源的部分失败"
    )


async def test_ag_09_partial_investigation_keeps_known_evidence_and_missing_information(context_delivery):
    case = context_delivery
    source = await context(case)
    result = await investigation_result(case, [source["receipt_id"]])
    saved = await read(case, result["result_id"])
    assert saved["payload"]["support"] == ["现有 8D 记录中有一项已完成验证。"]
    assert saved["payload"]["missing_information"] == ["MES 工单及受影响数量待核实。"]
    assert "待核实" in saved["payload"]["missing_information"][0]
    assert saved["sources"][0]["source_capa_id"] == str(case.report_id)


async def test_ag_12_delivered_projection_keeps_sensitive_text_out_of_evidence_and_audit(context_delivery):
    case = context_delivery
    source = await context(case, view="verifications")
    assert {item["conclusion"] for item in source["verifications"]} == {"passed", "pending"}
    assert all(set(item) == {"verification_id", "conclusion", "is_verified"} for item in source["verifications"])
    assert "SECRET" not in json.dumps(source)
    async with case.factory(binding=case.binding) as db:
        audit = await db.scalar(select(AuditLog).where(AuditLog.record_id == UUID(source["receipt_id"])))
        assert audit is not None
        assert audit.action == "QUERY_AGENT_CAPA_CONTEXT"
        assert audit.changed_fields["projection_digest"] == source["projection_digest"]
        assert "SECRET" not in json.dumps(audit.changed_fields)
        assert audit.old_values is None and audit.new_values is None


async def test_ag_24_saved_result_actor_run_and_source_reconcile_to_audit(context_delivery):
    case = context_delivery
    source = await context(case)
    result = await investigation_result(case, [source["receipt_id"]])
    source_id, result_id = UUID(source["receipt_id"]), UUID(result["result_id"])
    async with case.factory(binding=case.binding) as db:
        receipt = await db.get(AgentProjectionReceipt, source_id)
        stored = await db.get(AgentResult, result_id)
        run = await db.get(AgentRun, case.run_id)
        logs = {
            entry.record_id: entry for entry in (await db.scalars(
                select(AuditLog).where(AuditLog.record_id.in_([source_id, result_id]))
            )).all()
        }
        assert receipt.task_id == stored.task_id == run.task_id == case.task_id
        assert receipt.run_id == stored.run_id == run.run_id
        assert receipt.source_capa_id == case.report_id and receipt.projection_digest == source["projection_digest"]
        assert run.plugin_version == "1.0.0"
        assert logs[source_id].action == "QUERY_AGENT_CAPA_CONTEXT"
        assert logs[result_id].action == "SAVE_AGENT_RESULT"
        assert all(entry.operated_by == case.user_id and entry.correlation_id == case.run_id
                   for entry in logs.values())
        assert all(entry.operated_at is not None for entry in logs.values())
