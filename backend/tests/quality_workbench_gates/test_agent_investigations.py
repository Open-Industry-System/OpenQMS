"""WB-07/08/09/10/13: authenticated task projections, isolated from employee messages."""
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_runtime_event import AgentProjectionReceipt, AgentResult, AgentResultReceipt, AgentResultShare
from app.models.agent_task import AgentRun, AgentTask
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.models.user import User
from tests.quality_workbench_gates.test_metrics_contract import add_inspection, add_scar
from tests.quality_workbench_gates.test_tasks_contract import add_output, add_review, checked, listed_tasks, summary

pytestmark = pytest.mark.requires_db


@pytest.fixture
async def investigation(wb, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    plugin = AgentPluginInstallation(installation_id=uuid4(), plugin_key=f"wb-{uuid4().hex}",
        plugin_version="1", manifest={}, secret_hash="fixture", created_by=wb.admin_id)
    wb.db.add(plugin)
    await wb.db.flush()

    async def create(report, status="ready", owner=None):
        actor = owner or wb.engineer_id
        task = AgentTask(initiator_id=actor, executor_user_id=actor, target_capa_id=report.report_id,
            factory_id=report.factory_id, status=status, preferred_installation_id=plugin.installation_id,
            request_key=uuid4().hex)
        wb.db.add(task)
        await wb.db.flush()
        return task
    return create


async def test_workbench_authorizes_by_owner_target_and_switch_before_counting(wb, investigation, monkeypatch):
    output = await add_output(wb, await add_review(wb))
    report = await wb.add_capa()
    mine = await investigation(report)
    paused = await investigation(report, "paused")
    paused.updated_at = mine.updated_at + timedelta(minutes=1)
    done = await investigation(report, "completed")
    await investigation(report, owner=wb.manager_id)
    await investigation(await wb.add_capa(product_line_code=wb.other_line_code))
    expected = {str(mine.task_id), str(paused.task_id)}
    data = await summary(wb, "engineer")
    assert data["my_task_count"] == 3
    assert data["my_tasks"][0]["task_id"] == str(output.output_id)
    assert [row["task_id"] for row in data["my_tasks"][1:]] == [str(paused.task_id), str(mine.task_id)]
    assert (await listed_tasks(wb, "engineer", page_size=1))["total"] == 3
    assert [row["task_id"] for row in (await listed_tasks(wb, "engineer", view="history"))["items"]] == [str(done.task_id)]
    assert not any(row["task_kind"] == "agent_investigation" for row in
                   (await listed_tasks(wb, "manager", view="team"))["items"])
    for row in data["my_tasks"][1:]:
        assert row["owner_id"] == str(wb.engineer_id) and row["owner_name"] and row["next_action"]
        assert row["record_url"] == f"/capa/{report.report_id}" and row["due_state"] == "unscheduled"
    widgets = checked(await wb.api.get("/api/dashboard/widgets", headers=wb.engineer))
    assert {row["task_id"] for row in widgets["my_tasks"][1:]} == expected
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", False)
    assert (await summary(wb, "engineer"))["my_task_count"] == 1
    assert not (await listed_tasks(wb, "engineer", view="history"))["items"]


async def test_links_are_current_scoped_records_without_duplicates(wb, investigation):
    engineer = await wb.db.get(User, wb.engineer_id)
    wb.db.add(RolePermission(role_id=engineer.role_id, module=Module.FMEA, permission_level=PermissionLevel.VIEW))
    fmea = FMEADocument(factory_id=wb.factory_id, product_line_code=wb.line, document_no=uuid4().hex,
                        title="PFMEA", version=5)
    wb.db.add(fmea)
    await wb.db.flush()
    report = await wb.add_capa(fmea_ref_id=fmea.fmea_id)
    scar = await add_scar(wb, capa_ref_id=report.report_id)
    report.scar_ref_id = scar.scar_id
    iqc = await add_inspection(wb, linked_capa_id=report.report_id)
    report.gate_evidence = {"sources": [{"kind": "iqc_inspection", "record_id": str(iqc.inspection_id),
                                          "document_no": iqc.inspection_no}]}
    await add_inspection(wb, line=wb.other_line_code, linked_capa_id=report.report_id)
    await investigation(report)
    row, = (await listed_tasks(wb, "engineer"))["items"]
    assert row["related_records"] == [
        {"module": "iqc", "number": iqc.inspection_no, "url": f"/iqc/inspections/{iqc.inspection_id}"},
        {"module": "fmea", "number": fmea.document_no, "url": f"/fmea/{fmea.fmea_id}", "version": 5},
        {"module": "scar", "number": scar.scar_no, "url": f"/scars/{scar.scar_id}"},
    ]
    iqc.linked_capa_id = None
    await wb.db.flush()
    origin_only, = (await listed_tasks(wb, "engineer"))["items"]
    assert origin_only["related_records"] == row["related_records"]
    report.gate_evidence = None
    iqc.linked_capa_id = report.report_id
    await wb.db.flush()
    reverse_only, = (await listed_tasks(wb, "engineer"))["items"]
    assert reverse_only["related_records"] == row["related_records"]
    fmea.product_line_code = wb.other_line_code
    await wb.db.execute(delete(RolePermission).where(RolePermission.role_id == engineer.role_id,
        RolePermission.module.in_([Module.SCAR, Module.IQC])))
    await wb.db.flush()
    row, = (await listed_tasks(wb, "engineer"))["items"]
    assert row["related_records"] == []
    await wb.db.execute(delete(RolePermission).where(RolePermission.role_id == engineer.role_id,
        RolePermission.module == Module.CAPA))
    assert not (await listed_tasks(wb, "engineer"))["items"]


async def test_shared_result_rechecks_actual_receipt_and_revocation(wb, investigation):
    report = await wb.add_capa()
    task = await investigation(report)
    inspection = await add_inspection(wb)
    run = AgentRun(task_id=task.task_id, installation_id=task.preferred_installation_id,
                   plugin_version="1", status="completed")
    wb.db.add(run)
    await wb.db.flush()
    result = AgentResult(task_id=task.task_id, run_id=run.run_id, idempotency_key=uuid4().hex,
                         payload={"explanations": ["仅在共享详情显示"]})
    receipt = AgentProjectionReceipt(task_id=task.task_id, run_id=run.run_id, lease_epoch=1, tenant_generation=1,
        source_capa_id=report.report_id, source_object_id=inspection.inspection_id,
        projection_id="iqc.read_inspection", projection_digest="a" * 64, data_class="internal")
    wb.db.add_all([result, receipt])
    await wb.db.flush()
    share = AgentResultShare(result_id=result.result_id, recipient_id=wb.manager_id)
    wb.db.add_all([share, AgentResultReceipt(result_id=result.result_id, receipt_id=receipt.receipt_id)])
    await wb.db.flush()
    row, = (await listed_tasks(wb, "manager", view="shared"))["items"]
    assert row["record_url"] == f"/agent/shared-results/{share.share_id}"
    assert str(task.task_id) not in str(row) and report.title not in str(row) and "仅在共享详情显示" not in str(row)
    assert not (await listed_tasks(wb, "admin", view="shared"))["items"]
    inspection.product_line_code = wb.other_line_code
    await wb.db.flush()
    assert not (await listed_tasks(wb, "manager", view="shared"))["items"]
    inspection.product_line_code = wb.line
    share.revoked_at = share.created_at
    await wb.db.flush()
    assert not (await listed_tasks(wb, "manager", view="shared"))["items"]
