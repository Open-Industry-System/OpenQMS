"""Explicit product gates for Agent evidence, data boundaries and audit."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update
from httpx import ASGITransport, AsyncClient

from app import database
from app.config import settings
from app.core.deps import RequestScope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.core.permissions import Module, PermissionLevel
from tests.session_tokens import employee_token
from app.main import app
from app.models.agent_plugin import AgentPluginGrant, AgentPluginInstallation
from app.models.agent_runtime_event import AgentProjectionReceipt, AgentResult
from app.models.agent_task import AgentRun, AgentTask
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSyncJob
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.mes import MESConnection, MESProductionOrder, MESSyncJob
from app.models.plm import PLMConnection, PLMPart, PLMSyncJob
from app.models.role import RolePermission
from app.models.supplier import Supplier, SupplierEvaluation, SupplierSCAR
from app.models.user import User
from app.schemas.agent_plugin import PluginGrantCreate
from app.services.agent_runtime import plugin_registry, run_dispatch, runtime_access, task_service
from app.services.agent_runtime.trial_policy import TrialEntry, TrialPolicy, WORKER_SHA256
from tests.services.agent_runtime.conftest import committed_runtime  # noqa: F401
from tests.services.agent_runtime.test_readonly_delivery import context
from tests.services.agent_runtime.test_readonly_delivery import context_delivery as _context_delivery
from tests.services.agent_runtime.test_readonly_outputs import event_body, read, write
from tests.services.agent_runtime.test_runtime_access import SUMMARY, direct_caps, ready_owned  # noqa: F401
from tests.services.agent_runtime.test_runtime_messages import delivery  # noqa: F401
from tests.services.agent_runtime.test_task_reads import activity

pytestmark = pytest.mark.requires_db
context_delivery = _context_delivery

# Each source requires a real object grant in the local metadata profile.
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


@pytest.fixture
async def cross_evidence(ready_owned, monkeypatch):
    case = ready_owned
    now = datetime.now(UTC)
    async with case.factory(binding=case.binding) as db:
        case.slug = await db.scalar(text("SELECT slug FROM public.tenants WHERE id=:id").bindparams(id=case.binding.tenant_id))
        existing = await db.get(AgentTask, case.task_id)
        run = await db.get(AgentRun, case.run_id)
        existing.status, run.status = "cancelled", "stopped"
        report = await db.get(CAPAEightD, existing.target_capa_id)
        actor = await db.get(User, case.user_id)
        installation = await db.get(AgentPluginInstallation, case.plugin_id)
        installation.plugin_key = "openqms.local-d4-metadata"
        installation.manifest = {**installation.manifest,
            "optional_capabilities": [*TRIAL_READS.values(), "fmea.save_revision_draft", "scar.save_draft"]}
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == actor.role_id, RolePermission.module == Module.AGENT_TASK,
        ).values(permission_level=PermissionLevel.CREATE))
        scope = RequestScope(FactoryScope([], None), None, ProductLineScope("NONE", []), actor)
        common = dict(factory_id=report.factory_id, product_line_code=report.product_line_code)
        actor_id = actor.user_id
        supplier = Supplier(supplier_no="SUP-L1120", name="Masked supplier", short_name="Supplier",
            status="approved", contact_email="SECRET", product_scope=report.product_line_code, factory_id=report.factory_id, created_by=actor_id)
        fmea = FMEADocument(document_no="PFMEA-PV42", title="SECRET", version=5, graph_data={
            "nodes": [{"id": "cause", "type": "FailureCause", "label": "SECRET"}, {"id": "mode", "type": "FailureMode"}],
            "edges": [{"type": "CAUSE_OF", "source": "cause", "target": "mode"}],
        }, **common)
        plan = ControlPlan(document_no="CP-PV42", title="SECRET", version=6, **common)
        erp, mes, plm = [model(name="SECRET", connector_type="mock", created_by=actor_id, **common)
                         for model in (ERPConnection, MESConnection, PLMConnection)]
        db.add_all([supplier, fmea, plan, erp, mes, plm])
        await db.flush()
        inspection = IqcInspection(inspection_no="IQC-L1120", supplier_id=supplier.supplier_id,
            part_no="PV42", lot_no="L1120", sample_qty=32, defect_qty=3, status="judged",
            inspection_result="rejected", judged_by=actor_id, judged_at=now, defect_description="SECRET", **common)
        db.add_all([
            inspection,
            ControlPlanItem(cp_id=plan.cp_id, factory_id=report.factory_id, product_characteristic="SECRET", characteristic_no="C42"),
            SupplierEvaluation(supplier_id=supplier.supplier_id, factory_id=report.factory_id,
                eval_period="2026-Q4", eval_type="regular", quality_score=83, delivery_score=90,
                service_score=90, total_score=86, grade="B", evaluated_by=actor_id, notes="SECRET"),
            ERPPurchaseOrder(connection_id=erp.connection_id, external_id="PO-42", po_number="PO-42",
                lot_no="L1120", received_quantity=32, actual_delivery_date=now.date(), erp_raw_data={"secret": "SECRET"}, **common),
            MESProductionOrder(connection_id=mes.connection_id, order_no="OTHER-ORDER", actual_qty=12, **common),
            PLMPart(connection_id=plm.connection_id, external_id="PART-A", part_number="P1123", revision="A",
                name="SECRET", specification="SECRET", **common),
        ])
        for connection, model, data_type, status, when in [
            (erp, ERPSyncJob, "purchase_orders", "completed", now),
            (mes, MESSyncJob, "production_orders", "failed", now),
            (plm, PLMSyncJob, "parts", "completed", now - timedelta(days=2)),
        ]:
            db.add(model(connection_id=connection.connection_id, factory_id=report.factory_id, data_type=data_type,
                status=status, completed_at=when, error_message="SECRET" if status == "failed" else None))
        await db.flush()
        objects = dict(zip(TRIAL_READS, (inspection.inspection_id, supplier.supplier_id, fmea.fmea_id, plan.cp_id,
            erp.connection_id, mes.connection_id, plm.connection_id), strict=True))
        policy = TrialPolicy((TrialEntry(case.binding.tenant_id, case.binding.generation, installation.installation_id,
            installation.credential_epoch, installation.plugin_key, installation.plugin_version, actor_id,
            report.report_id, report.factory_id, report.product_line_code, now + timedelta(hours=1), WORKER_SHA256,
            "b" * 64),), "TRIAL_READY")
        case.factory.configure(info={"agent_local_trial_policy": policy})
        db.info["agent_local_trial_policy"] = policy
        for name, object_id in objects.items():
            await plugin_registry.create_plugin_grant(db, actor, case.plugin_id, PluginGrantCreate(
                capability_id=TRIAL_READS[name], factory_ids=[report.factory_id],
                product_line_codes=[report.product_line_code], object_ids=[object_id],
                expires_at=now + timedelta(minutes=45), enabled=True,
            ))
        task = await task_service.create_task(db, scope, report.report_id, case.plugin_id, uuid4().hex, "查 L1120")
        case.task_id, case.report_id, case.factory_id, case.objects = task.task_id, report.report_id, report.factory_id, objects
    async with case.factory(binding=case.binding) as db:
        issued = await run_dispatch.claim_run(db, case.binding, case.plugin_id, case.secret, "evidence-gate")
        assert issued.task_id == case.task_id
        case.token, case.run_id = issued.token, issued.run_id
    monkeypatch.setattr(database, "tenant_async_session", case.factory)
    monkeypatch.setattr(database, "engine", case.engine)
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    monkeypatch.setattr(app.state, "agent_local_trial_policy", policy, raising=False)
    return case


async def _read_source(case, module, lookup=None):
    route = f"/api/agent/runtime/evidence/{TRIAL_READS[module]}"
    params = {"object_id": str(case.objects[module])}
    if lookup is not None:
        params["lookup"] = lookup
    async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 31000)), base_url="http://127.0.0.1",
                           headers={"Authorization": f"Bearer {case.token}", "X-Tenant-ID": case.slug}) as client:
        directory = await client.get(f"{route}/sources")
        assert directory.status_code == 200, directory.text
        assert directory.json()["object_ids"] == [params["object_id"]]
        blocked = await client.get(route, params={**params, "object_id": str(uuid4())})
        assert blocked.status_code == 403, blocked.text
        delivered = await client.get(route, params=params)
        assert delivered.status_code == 200, delivered.text
        return delivered.json()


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
async def test_ag_06_trial_directory_can_resolve_quality_evidence_sources(cross_evidence, module):
    catalog = await capability_directory(cross_evidence)
    assert catalog[SUMMARY].allowed
    assert catalog[TRIAL_READS[module]].allowed
    source = await _read_source(cross_evidence, module)
    assert source["state"] == "found" and len(source["records"]) == 1
    field, value = {"IQC": ("defect_qty", 3), "供应商": ("supplier_no", "SUP-L1120"),
                    "PFMEA": ("node_count", 2), "控制计划": ("characteristic_count", 1)}[module]
    assert source["records"][0][field] == value
    if module == "供应商":
        assert source["records"][0]["evaluations"][0]["quality_score"] == 83
    if module == "PFMEA":
        assert source["records"][0]["failure_links"] == [{"type": "CAUSE_OF", "source": "cause", "target": "mode"}]
    if module == "控制计划":
        assert source["records"][0]["characteristics"][0]["characteristic_no"] == "C42"
    assert "SECRET" not in json.dumps(source)
    output = await investigation_result(cross_evidence, [source["receipt_id"]])
    preserved = await read(cross_evidence, output["result_id"])
    assert preserved["sources"][0]["source_object_id"] == str(cross_evidence.objects[module])
    assert preserved["sources"][0]["projection_digest"] == source["projection_digest"]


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
async def test_ag_09_trial_can_discover_integration_read_capability(cross_evidence, module):
    catalog = await capability_directory(cross_evidence)
    assert catalog[SUMMARY].allowed
    assert catalog[TRIAL_READS[module]].allowed
    lookup, state = {"ERP": ("L1120", "found"), "MES": ("MISSING-ORDER", "unavailable"),
                     "PLM": ("P1123", "stale")}[module]
    source = await _read_source(cross_evidence, module, lookup)
    assert source["state"] == state and "SECRET" not in json.dumps(source)
    records = source["records"]
    if module == "ERP":
        assert records[0]["received_quantity"] == "32.0000"
        assert (await _read_source(cross_evidence, module, "UNMATCHED"))["state"] == "not_found"
    elif module == "MES":
        assert records == []
    else:
        assert records[0]["revision"] == "A"


async def test_ag_10_evidence_scope_cannot_expand_and_revoked_source_hides_saved_result(cross_evidence):
    case = cross_evidence
    source = await _read_source(case, "IQC")
    saved = await investigation_result(case, [source["receipt_id"]])
    async with case.factory(binding=case.binding) as db:
        report = await db.get(CAPAEightD, case.report_id)
        additional = IqcInspection(inspection_no="UNGROUPED-IQC", supplier_id=case.objects["供应商"],
            factory_id=report.factory_id, product_line_code=report.product_line_code)
        db.add(additional)
        await db.flush()
        ungranted_id = additional.inspection_id
        audit = await db.scalar(select(AuditLog).where(AuditLog.record_id == UUID(source["receipt_id"])))
        assert audit.action == "QUERY_AGENT_EVIDENCE"
        assert audit.changed_fields["source_object_id"] == source["source_object_id"]
        assert "SECRET" not in json.dumps(audit.changed_fields)
        await db.commit()
    async with case.factory(binding=case.binding) as db:
        identity = await runtime_access.verify_runtime_identity(db, case.token, case.binding)
        from app.services.agent_runtime import readonly_delivery
        with pytest.raises(PermissionError):
            await readonly_delivery.get_evidence_context(db, identity, TRIAL_READS["IQC"], ungranted_id)
        grant = await db.scalar(select(AgentPluginGrant).where(
            AgentPluginGrant.installation_id == case.plugin_id,
            AgentPluginGrant.capability_id == TRIAL_READS["IQC"],
        ))
        grant.enabled = False
        await db.commit()
        with pytest.raises(PermissionError):
            await readonly_delivery.get_evidence_context(db, identity, TRIAL_READS["IQC"], case.objects["IQC"])
        assert (await context(case))["receipt_id"]
        grant.enabled = True
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == case.role_id, RolePermission.module == Module.IQC,
        ).values(permission_level=PermissionLevel.NONE))
        await db.commit()
    with pytest.raises(PermissionError):
        await read(case, saved["result_id"])


async def test_ag_17_pfmea_title_revision_is_an_employee_draft_bound_to_current_source(cross_evidence):
    case = cross_evidence
    source = await _read_source(case, "PFMEA")
    saved = await investigation_result(case, [source["receipt_id"]])
    fmea_id = case.objects["PFMEA"]
    grant_expiry = datetime.now(UTC) + timedelta(minutes=15)
    employee = employee_token({"sub": str(case.user_id), "tenant_id": str(case.binding.tenant_id)})
    path = f"/api/agent/tasks/{case.task_id}/pfmea-revision-drafts"
    grant_path = f"/api/admin/agent-plugins/{case.plugin_id}/grants"
    body = {"fmea_id": str(fmea_id), "result_id": saved["result_id"],
            "proposed_title": "复核 PV42 的压伤控制", "idempotency_key": "revise-title"}
    async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 31000)), base_url="http://127.0.0.1",
                          headers={"Authorization": f"Bearer {employee}", "X-Tenant-ID": case.slug}) as client:
        assert (await client.post(path, json=body)).status_code == 403
        grant_response = await client.post(grant_path, json={
            "capability_id": "fmea.save_revision_draft", "factory_ids": [source["factory_id"]],
            "product_line_codes": [source["product_line_code"]], "object_ids": [str(fmea_id)],
            "expires_at": grant_expiry.isoformat(), "enabled": True,
        })
        assert grant_response.status_code == 201, grant_response.text
        grant_id = UUID(grant_response.json()["grant_id"])
        assert (await client.post(path, json={**body, "fmea_id": str(uuid4())})).status_code == 404
        assert (await client.post(path, json=body, headers={"Authorization": f"Bearer {case.token}"})).status_code == 401
        pending_response = await client.post(path, json=body)
        assert pending_response.status_code == 201, pending_response.text
        pending = pending_response.json()
        assert (pending["status"], pending["source_version"], pending["source_digest"]) == ("pending", 5, source["projection_digest"])
        decision = f"{path}/{pending['draft_id']}/decision"
        async with case.factory(binding=case.binding) as db:
            grant = await db.get(AgentPluginGrant, grant_id)
            grant.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()
        assert (await client.post(decision, json={"decision": "save"})).status_code == 403
        async with case.factory(binding=case.binding) as db:
            grant = await db.get(AgentPluginGrant, grant_id)
            grant.expires_at = grant_expiry
            await db.commit()
        confirmed = await client.post(decision, json={"decision": "save"})
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["status"] == "draft"
        assert (await client.post(decision, json={"decision": "save"})).json() == confirmed.json()
        alternate = await client.post(path, json={**body, "idempotency_key": "later", "proposed_title": "后续建议"})
        assert alternate.status_code == 201, alternate.text
        async with case.factory(binding=case.binding) as db:
            doc = await db.get(FMEADocument, fmea_id)
            assert (doc.version, doc.lock_version, doc.title) == (5, pending["source_lock_version"], pending["old_title"])
            audit = await db.scalar(select(AuditLog).where(
                AuditLog.record_id == UUID(pending["draft_id"]), AuditLog.action == "SAVE_AGENT_PFMEA_DRAFT",
            ))
            assert audit.operated_by == case.user_id
            doc.title = "业务用户更新的版本"
            doc.lock_version += 1
            await db.commit()
        expired = await client.post(f"{path}/{alternate.json()['draft_id']}/decision", json={"decision": "save"})
        assert expired.status_code == 409, expired.text
        listed = await client.get(path)
        assert listed.status_code == 200
        assert {item["status"] for item in listed.json()["items"]} == {"draft", "pending"}


async def test_ag_17_scar_employee_confirmation_saves_only_the_sourced_supplier_batch(cross_evidence):
    case = cross_evidence
    iqc = await _read_source(case, "IQC")
    supplier = await _read_source(case, "供应商")
    saved = await investigation_result(case, [iqc["receipt_id"], supplier["receipt_id"]])
    supplier_id, inspection_id = case.objects["供应商"], case.objects["IQC"]
    expiry = datetime.now(UTC) + timedelta(minutes=15)
    employee = employee_token({"sub": str(case.user_id), "tenant_id": str(case.binding.tenant_id)})
    path = f"/api/agent/tasks/{case.task_id}/scar-drafts"
    preview_path = f"{path}/preview"
    source = {"supplier_id": str(supplier_id), "inspection_id": str(inspection_id), "result_id": saved["result_id"]}
    grant_path = f"/api/admin/agent-plugins/{case.plugin_id}/grants"
    body = {"supplier_id": str(supplier_id), "inspection_id": str(inspection_id), "result_id": saved["result_id"],
            "description": "L1120 截面尺寸异常", "requested_action": "复核当批量具并反馈复测记录",
            "idempotency_key": "scar-l1120"}
    client_transport = ASGITransport(app=app, client=("127.0.0.1", 31000))
    async with AsyncClient(transport=client_transport, base_url="http://127.0.0.1",
                          headers={"Authorization": f"Bearer {employee}", "X-Tenant-ID": case.slug}) as client:
        assert (await client.post(path, json=body)).status_code == 403
        assert (await client.post(preview_path, json=source)).status_code == 403
        grant_body = {
            "capability_id": "scar.save_draft", "factory_ids": [iqc["factory_id"]],
            "product_line_codes": [iqc["product_line_code"]], "object_ids": [str(supplier_id)],
            "expires_at": expiry.isoformat(), "enabled": True,
        }
        assert (await client.post(grant_path, json={**grant_body, "product_line_codes": ["another-line"]})).status_code == 409
        granted = await client.post(grant_path, json=grant_body)
        assert granted.status_code == 201, granted.text
        assert (await client.post(path, json={**body, "supplier_id": str(uuid4())})).status_code == 404
        assert (await client.post(path, json={**body, "inspection_id": str(uuid4())})).status_code == 403
        assert (await client.post(preview_path, json={**source, "inspection_id": str(uuid4())})).status_code == 403
        assert (await client.post(preview_path, json={**source, "description": "override"})).status_code == 422
        preview = await client.post(preview_path, json=source)
        assert preview.status_code == 200, preview.text
        batches = await client.get(f"{path}/batches", params={"result_id": saved["result_id"]})
        assert batches.json() == [{**source, "lot_no": "L1120", "supplier_no": "SUP-L1120", "inspection_no": "IQC-L1120"}]
        assert (await client.get(f"{path}/batches", params={"result_id": str(uuid4())})).status_code == 404
        async with case.factory(binding=case.binding) as db:
            read_grant = await db.scalar(select(AgentPluginGrant).where(
                AgentPluginGrant.installation_id == case.plugin_id,
                AgentPluginGrant.capability_id == TRIAL_READS["IQC"],
            ))
            read_grant.enabled = False
            await db.commit()
            assert (await client.get(f"{path}/batches", params={"result_id": saved["result_id"]})).status_code == 403
            assert (await client.post(preview_path, json=source)).status_code == 403
            read_grant.enabled = True
            await db.commit()
        copy = preview.json()
        assert all(item in copy["description"] for item in ("IQC-L1120", "PV42", "L1120", "32 件", "3 件", "拒收"))
        assert "隔离" in copy["requested_action"] and "验证" in copy["requested_action"]
        assert "SECRET" not in preview.text
        assert (await client.get(path)).json()["items"] == []
        body.update(description=copy["description"], requested_action=copy["requested_action"] + "请补交复测记录。")
        assert (await client.post(path, json=body, headers={"Authorization": f"Bearer {case.token}"})).status_code == 401
        submitted = await client.post(path, json=body)
        assert submitted.status_code == 201, submitted.text
        pending = submitted.json()
        assert (pending["status"], pending["scar_id"], pending["lot_no"], pending["part_no"],
                pending["source_digest"]) == ("pending", None, "L1120", "PV42", iqc["projection_digest"])
        assert (await client.post(path, json=body)).json() == pending
        assert (await client.post(path, json={**body, "description": "不同问题"})).status_code == 409
        decision = f"{path}/{pending['draft_id']}/decision"
        grant_id = UUID(granted.json()["grant_id"])
        async with case.factory(binding=case.binding) as db:
            assert await db.scalar(select(SupplierSCAR.scar_id).where(SupplierSCAR.supplier_id == supplier_id)) is None
            grant = await db.get(AgentPluginGrant, grant_id)
            grant.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()
        assert (await client.post(decision, json={"decision": "save"})).status_code == 403
        assert (await client.post(preview_path, json=source)).status_code == 403
        async with case.factory(binding=case.binding) as db:
            grant = await db.get(AgentPluginGrant, grant_id)
            grant.expires_at = expiry
            await db.commit()
        confirmed = await client.post(decision, json={"decision": "save"})
        assert confirmed.status_code == 200, confirmed.text
        recorded = confirmed.json()
        assert recorded["status"] == "saved" and recorded["scar_id"] is not None
        assert (await client.post(decision, json={"decision": "save"})).json() == recorded
        native = await client.get(f"/api/scars/{recorded['scar_id']}")
        assert native.status_code == 200, native.text
        row = native.json()
        assert (row["status"], row["issued_by"], row["issued_date"], row["issued_versions"], row["deliveries"]) == (
            "draft", None, None, [], [],
        )
        assert row["source_id"] == body["inspection_id"] and row["lot_numbers"] == ["L1120"]
        assert row["description"] == body["description"] and row["requested_action"] == body["requested_action"]
        stale = (await client.post(path, json={**body, "idempotency_key": "source-must-stay-current"})).json()
        async with case.factory(binding=case.binding) as db:
            audits = (await db.scalars(select(AuditLog).where(
                AuditLog.action == "SAVE_AGENT_SCAR_DRAFT", AuditLog.record_id == UUID(pending["draft_id"]),
            ))).all()
            assert len(audits) == 1 and audits[0].operated_by == case.user_id
            inspection = await db.get(IqcInspection, inspection_id)
            inspection.lot_no = "CHANGED"
            await db.commit()
        assert (await client.post(f"{path}/{stale['draft_id']}/decision", json={"decision": "save"})).status_code == 409
        listed = await client.get(path)
        assert listed.status_code == 200, listed.text
        assert {item["status"] for item in listed.json()["items"]} == {"pending", "saved"}
        assert (await client.post(preview_path, json=source)).status_code == 409


async def test_scar_amendment_invalidates_original_quantities(cross_evidence):
    case = cross_evidence
    iqc = await _read_source(case, "IQC")
    supplier = await _read_source(case, "供应商")
    saved = await investigation_result(case, [iqc["receipt_id"], supplier["receipt_id"]])
    source = {"supplier_id": str(case.objects["供应商"]), "inspection_id": str(case.objects["IQC"]),
              "result_id": saved["result_id"]}
    employee = employee_token({"sub": str(case.user_id), "tenant_id": str(case.binding.tenant_id)})
    path = f"/api/agent/tasks/{case.task_id}/scar-drafts"
    async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 31000)), base_url="http://127.0.0.1",
                           headers={"Authorization": f"Bearer {employee}", "X-Tenant-ID": case.slug}) as client:
        grant = await client.post(f"/api/admin/agent-plugins/{case.plugin_id}/grants", json={
            "capability_id": "scar.save_draft", "factory_ids": [iqc["factory_id"]],
            "product_line_codes": [iqc["product_line_code"]], "object_ids": [source["supplier_id"]],
            "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(), "enabled": True,
        })
        assert grant.status_code == 201
        preview = await client.post(f"{path}/preview", json=source)
        assert preview.status_code == 200
        request = await client.post(path, json={**preview.json(), "idempotency_key": "before-correction"})
        assert request.status_code == 201
        async with case.factory(binding=case.binding) as db:
            db.add(IqcInventoryEvent(inspection_id=case.objects["IQC"], kind="amendment", sequence=1,
                event_key="correction", operated_by=case.user_id, payload={
                    "request": {"change": {"sample_defect_qty": {"before": 3, "after": 2}}}, "revision": 1,
                }))
            await db.commit()
        assert (await client.post(f"{path}/preview", json=source)).status_code == 409
        decision = f"{path}/{request.json()['draft_id']}/decision"
        assert (await client.post(decision, json={"decision": "save"})).status_code == 409
        assert (await client.get(path)).json()["items"][0]["status"] == "pending"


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


@pytest.fixture
async def control_case(cross_evidence):
    from app.services.version_service import create_fmea_version
    from tests.fmea.pfmea_contract_data import accepted_control, structured_pump_graph

    case = cross_evidence
    async with case.factory(binding=case.binding) as db:
        fmea = await db.get(FMEADocument, case.objects["PFMEA"])
        graph = structured_pump_graph(include_op30=True)
        for edge in graph["edges"]:
            if edge["target"] == "pc-b":
                edge["target"] = "pc-a"
        fmea.graph_data, fmea.status = graph, "approved"
        fmea.approved_by, fmea.approved_at = case.user_id, datetime.now(UTC)
        version = await create_fmea_version(db, fmea, "approve", "初版", case.user_id)
        plan = await db.get(ControlPlan, case.objects["控制计划"])
        plan.fmea_ref_id, plan.source_fmea_version_id = fmea.fmea_id, version.version_id
        for step in ("op20", "op30"):
            db.add(ControlPlanItem(cp_id=plan.cp_id, factory_id=plan.factory_id,
                control_method="确认后放行", reaction_plan="停线隔离，质量复核后恢复",
                **accepted_control(version, step, step + "-function")))
        await db.commit()
    source = await _read_source(case, "PFMEA")
    cp = await _read_source(case, "控制计划")
    iqc = await _read_source(case, "IQC")
    saved = await investigation_result(case, [s["receipt_id"] for s in (source, cp, iqc)])
    employee = employee_token({"sub": str(case.user_id), "tenant_id": str(case.binding.tenant_id)})
    path = f"/api/agent/tasks/{case.task_id}/pfmea-control-drafts"
    context = {"result_id": saved["result_id"], "fmea_id": str(fmea.fmea_id)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1",
            headers={"Authorization": f"Bearer {employee}", "X-Tenant-ID": case.slug}) as client:
        assert (await client.post(path + "/choices", json=context)).status_code == 403
        grant = await client.post(f"/api/admin/agent-plugins/{case.plugin_id}/grants", json={
            "capability_id": "fmea.save_revision_draft", "factory_ids": [source["factory_id"]],
            "product_line_codes": [source["product_line_code"]], "object_ids": [str(fmea.fmea_id)],
            "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(), "enabled": True,
        })
        assert grant.status_code == 201, grant.text
        choices = await client.post(path + "/choices", json=context)
        assert choices.status_code == 200, choices.text
        assert choices.json()["version"] == "v1.0"
        proposal = dict(**context, version_id=str(version.version_id), step_id="op20", cause_id="cause-a",
                        control_id="pc-a", proposed="换班复核导向间隙并记录", reason="复核密封装配风险")
        yield case, client, path, proposal, UUID(grant.json()["grant_id"])


async def preview_control(client, path, proposal):
    response = await client.post(path + "/preview", json=proposal)
    assert response.status_code == 200, response.text
    review = response.json()
    assert "SECRET" not in response.text
    assert any("L1120" in s and "不良 3" in s for s in review["evidence"])
    assert all("停线隔离" in i["reaction_plan"] for i in review["impacts"])
    decision = dict(**proposal, preview_token=review["preview_token"], expires_at=review["expires_at"],
                    confirm="save_revision")
    return review, decision


async def test_ag18_control_revision_is_atomic_and_forks_shared_node(control_case, monkeypatch):
    from app.services.agent_runtime import pfmea_control_drafts
    from app.services import fmea_service
    from app.models.cp_sync_outbox import CPSyncOutbox
    from app.models.fmea_version import FMEAVersion
    from tests.fmea.pfmea_contract_data import node

    case, client, path, proposal, _ = control_case
    review, decision = await preview_control(client, path, proposal)
    assert review["control"]["shared"] and review["control"]["name"] == "换班点检"
    assert [i["step_id"] for i in review["impacts"]] == ["op20"]
    for change in ({"step_id": "op10"}, {"control_id": "pc-b"}, {"proposed": "换班点检"},
                   {"version_id": str(uuid4())}):
        assert (await client.post(path + "/preview", json={**proposal, **change})).status_code == 409
    assert (await client.post(path + "/preview", json={**proposal, "fmea_id": str(uuid4())})).status_code == 403
    save = path + "/save"
    assert (await client.post(save, json=decision, headers={"Authorization": f"Bearer {case.token}"})).status_code == 401
    assert (await client.post(save, json={**decision, "graph_data": {}})).status_code == 422
    for change in ({"proposed": "另一项控制"}, {"expires_at": 1}, {"cause_id": "cause-b"}):
        assert (await client.post(save, json={**decision, **change})).status_code == 409
    async with case.factory(binding=case.binding) as db:
        assert (await db.get(FMEADocument, case.objects["PFMEA"])).status == "approved"
    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromtimestamp(decision["expires_at"] + 1, tz)

    with monkeypatch.context() as patch:
        patch.setattr(pfmea_control_drafts, "datetime", ExpiredClock)
        assert (await client.post(save, json=decision)).status_code == 409

    async def fail_graph_write(*args, **kwargs):
        raise ValueError("Graph failed after transition")

    with monkeypatch.context() as patch:
        patch.setattr(fmea_service, "_apply_fmea_update", fail_graph_write)
        assert (await client.post(save, json=decision)).status_code == 409
    async with case.factory(binding=case.binding) as db:
        assert (await db.get(FMEADocument, case.objects["PFMEA"])).status == "approved"
        assert not await db.scalar(select(AuditLog).where(AuditLog.action == "SAVE_AGENT_PFMEA_CONTROL"))

    saved = await client.post(save, json=decision)
    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == "v1.1"
    assert (await client.post(save, json=decision)).json() == saved.json()
    assert (await client.post(save, json={**decision, "reason": "其他原因"})).status_code == 409
    context = {k: proposal[k] for k in ("result_id", "fmea_id")}
    assert (await client.post(path + "/choices", json=context)).json()["saved"] == saved.json()
    async with case.factory(binding=case.binding) as db:
        doc = await db.get(FMEADocument, case.objects["PFMEA"])
        original = await db.get(FMEAVersion, UUID(proposal["version_id"]))
        revision = await db.get(FMEAVersion, UUID(saved.json()["version_id"]))
        assert doc.status == "rework" and doc.graph_data == revision.snapshot
        assert node(original.snapshot, "pc-a") == node(doc.graph_data, "pc-a")
        targets = {e["source"]: e["target"] for e in doc.graph_data["edges"] if e["type"] == "PREVENTED_BY"}
        assert targets["cause-b"] == "pc-a"
        assert node(doc.graph_data, targets["cause-a"])["name"] == proposal["proposed"]
        assert (await db.get(ControlPlan, case.objects["控制计划"])).sync_pending is False
        assert not await db.scalar(select(CPSyncOutbox).where(CPSyncOutbox.fmea_id == doc.fmea_id))
        audit = (await db.scalars(select(AuditLog).where(
            AuditLog.record_id == revision.version_id, AuditLog.action == "SAVE_AGENT_PFMEA_CONTROL"))).one()
        assert audit.correlation_id == case.task_id and audit.operated_by == case.user_id
        assert len(audit.changed_fields["receipt_ids"]) == 3
        assert proposal["proposed"] not in str(audit.changed_fields)


async def test_ag18_amended_iqc_blocks_preview_and_confirmation(control_case):
    from app.schemas.iqc import IqcAmendmentRequest
    from app.services.iqc_amendment_service import amend_inspection

    case, client, path, proposal, _ = control_case
    _, decision = await preview_control(client, path, proposal)
    async with case.factory(binding=case.binding) as db:
        inspection = await db.get(IqcInspection, case.objects["IQC"], with_for_update=True)
        amendment = IqcAmendmentRequest(
            reason="复核原始抽检记录", evidence_ref="IQC-RECHECK", affected_lot=inspection.lot_no,
            change={"sample_defect_qty": {"before": 3, "after": 4}},
        )
        await amend_inspection(db, inspection, amendment, case.user_id, None)
        await db.refresh(inspection)
        assert inspection.defect_qty == 3

    for endpoint, payload in (("/preview", proposal), ("/save", decision)):
        response = await client.post(path + endpoint, json=payload)
        assert response.status_code == 409, response.text
        assert "L1120" not in response.text and "不良 3" not in response.text
    async with case.factory(binding=case.binding) as db:
        assert (await db.get(FMEADocument, case.objects["PFMEA"])).status == "approved"
        assert not await db.scalar(select(AuditLog).where(AuditLog.action == "SAVE_AGENT_PFMEA_CONTROL"))


@pytest.mark.parametrize("changed", ["inspection", "reaction", "grant", "permission", "working_copy"])
async def test_ag18_detection_rechecks_sources_and_authority(control_case, changed):
    case, client, path, proposal, grant_id = control_case
    review, decision = await preview_control(client, path, {**proposal, "control_id": "dc-a"})
    assert {i["step_id"] for i in review["impacts"]} == {"op20", "op30"}
    async with case.factory(binding=case.binding) as db:
        if changed == "inspection":
            (await db.get(IqcInspection, case.objects["IQC"])).defect_qty = 4
        elif changed == "reaction":
            (await db.get(ControlPlanItem, UUID(review["impacts"][0]["item_id"]))).reaction_plan = "复核后申请恢复"
        elif changed == "grant":
            (await db.get(AgentPluginGrant, grant_id)).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif changed == "working_copy":
            (await db.get(FMEADocument, case.objects["PFMEA"])).status = "rework"
        else:
            actor = await db.get(User, case.user_id)
            await db.execute(update(RolePermission).where(
                RolePermission.role_id == actor.role_id, RolePermission.module == Module.PLANNING,
            ).values(permission_level=PermissionLevel.NONE))
        await db.commit()
    response = await client.post(path + "/save", json=decision)
    assert response.status_code == (403 if changed in {"permission", "grant"} else 409), response.text
    assert "隔离" not in response.text
    async with case.factory(binding=case.binding) as db:
        assert not await db.scalar(select(AuditLog).where(AuditLog.action == "SAVE_AGENT_PFMEA_CONTROL"))
        assert proposal["proposed"] not in str((await db.get(FMEADocument, case.objects["PFMEA"])).graph_data)


async def test_ag15_mixed_evidence_requires_every_live_object_and_version(cross_evidence):
    case = cross_evidence
    async with case.factory(binding=case.binding) as db:
        report = await db.get(CAPAEightD, case.report_id)
        report.status = "D4_ROOT_CAUSE"
        await db.commit()
    sources = [await context(case)]
    for module in ("IQC", "供应商", "PFMEA", "控制计划"):
        sources.append(await _read_source(case, module))
    result = await investigation_result(case, [source["receipt_id"] for source in sources])
    employee = employee_token({"sub": str(case.user_id), "tenant_id": str(case.binding.tenant_id)})
    url = f"/api/agent/tasks/{case.task_id}/investigation-drafts"
    body = dict(result_id=result["result_id"], expected_mode="manual", idempotency_key=str(uuid4()))
    async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 31000)), base_url="http://127.0.0.1",
                           headers={"Authorization": f"Bearer {employee}", "X-Tenant-ID": case.slug}) as client:
        request = await client.post(url, json=body)
        assert request.status_code == 201, request.text
        assert "SECRET" not in request.text and "L1120" in request.text
        assert any("抽检 32" in s and "不良 3" in s for s in request.json()["references"])
        assert any("PFMEA-PV42 v5" in s for s in request.json()["references"])
        endpoint = f"{url}/{request.json()['draft_id']}/decision"
        async with case.factory(binding=case.binding) as db:
            inspection = await db.get(IqcInspection, case.objects["IQC"])
            inspection.sample_qty = 33
            await db.commit()
        assert (await client.post(endpoint, json={"decision": "save"})).status_code == 409
        assert (await client.get(url)).json()["items"] == []
        async with case.factory(binding=case.binding) as db:
            await db.execute(update(RolePermission).where(
                RolePermission.role_id == case.role_id, RolePermission.module == Module.IQC,
            ).values(permission_level=PermissionLevel.NONE))
            await db.commit()
        hidden = await client.get(url)
        assert hidden.status_code == 403
        assert "L1120" not in hidden.text and "IQC" not in hidden.text
