"""AG-06/10/17. Employee API -> pinned process -> activity -> independent draft requests."""
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update

from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginGrant
from app.models.agent_runtime_event import AgentProjectionReceipt
from app.models.agent_task import AgentTaskGrant
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.role import RolePermission
from app.models.supplier import Supplier
from app.services.agent_runtime import iqc_evidence, readonly_delivery
from tests.e2e import agent_local_trial_harness as harness
from tests.e2e.agent_local_trial_harness import local_trial_server  # noqa: F401

pytestmark = pytest.mark.requires_db
BASE = "/api/agent/tasks/iqc-evidence"
READS = ["iqc.read_inspection", "supplier.read_quality", "fmea.read_failure_chain", "cp.read_characteristics"]
DRAFTS = ["scar.save_draft", "fmea.save_revision_draft"]


@pytest.fixture
async def owned_local_trial(monkeypatch, tmp_path):
    trial = harness.owned_local_trial.__wrapped__(monkeypatch, tmp_path, optional_capabilities=READS + DRAFTS)
    try:
        yield await anext(trial)
    finally:
        await trial.aclose()


@pytest.fixture
async def reviewed(local_trial_server):  # noqa: F811
    case = local_trial_server
    common = dict(factory_id=case.factory_id, product_line_code=case.line)
    async with case.session() as db:
        await db.execute(update(RolePermission).where(RolePermission.role_id == case.role_id,
            RolePermission.module.in_([Module.IQC, Module.SUPPLIER, Module.FMEA, Module.PLANNING, Module.SCAR])
        ).values(permission_level=PermissionLevel.EDIT))
        supplier = Supplier(supplier_no="SUP-28", name="PRIVATE", short_name="PRIVATE", status="approved",
                            product_scope=case.line, factory_id=case.factory_id, created_by=case.admin_user_id)
        fmea = FMEADocument(document_no="PF-42", title="PRIVATE", version=5, status="approved", **common)
        db.add_all([supplier, fmea])
        await db.flush()
        report = await db.get(CAPAEightD, case.report_id)
        report.fmea_ref_id, report.supplier_id = fmea.fmea_id, supplier.supplier_id
        cp = ControlPlan(document_no="CP-42", title="PRIVATE", version=6, status="approved",
                         fmea_ref_id=fmea.fmea_id, **common)
        unrelated = ControlPlan(document_no="UNRELATED", title="PRIVATE", status="approved", **common)
        facts = dict(lot_no="L1120", part_no="PV42", supplier_id=supplier.supplier_id, sample_qty=32,
                     defect_qty=3, inspection_result="rejected", status="judged",
                     judged_at=datetime.now(UTC), judged_by=case.admin_user_id, **common)
        inspection = IqcInspection(inspection_no="IQC-42", linked_capa_id=case.report_id, **facts)
        other = IqcInspection(inspection_no="UNRELATED", **facts)
        db.add_all([cp, unrelated, inspection, other])
        await db.commit()
        case.ids = [inspection.inspection_id, supplier.supplier_id, fmea.fmea_id, cp.cp_id]
        extras = {READS[0]: [str(other.inspection_id)], READS[3]: [str(unrelated.cp_id)]}
    await case.enable()
    for cap, key in zip(READS + DRAFTS, case.ids + case.ids[1:3], strict=True):
        grant = await case.admin.post(f"/api/admin/agent-plugins/{case.plugin_id}/grants",
            json=case.grant_body(capability_id=cap, object_ids=[str(key), *extras.get(cap, [])]))
        assert grant.status_code == 201, grant.text
    case.query = {"report_id": str(case.report_id), "installation_id": str(case.plugin_id)}
    response = await case.client.post(BASE + "/options", json=case.query)
    assert response.status_code == 200, response.text
    assert "PRIVATE" not in response.text and "UNRELATED" not in response.text
    option, = response.json()["items"]
    assert [item["kind"] for item in option["sources"]] == ["IQC", "供应商", "PFMEA", "控制计划"]
    case.body = dict(case.query, inspection_id=option["inspection_id"], request_key=str(uuid4()),
                     reviewed=[item["version"] for item in option["sources"]])
    return case


async def run_worker(case, tmp_path, body, *, retry=False):
    response = await case.client.post(BASE, json=body)
    assert response.status_code == 201, response.text
    task_id = response.json()["task_id"]
    assert (await case.client.post(BASE, json=body)).json()["task_id"] == task_id
    case.task_id = UUID(task_id)
    before = await harness.business_snapshot(case)
    code, output, error = await harness.execute_cli(case, tmp_path, checkpoint="save",
                                                   finish="off" if retry else "completed")
    assert code == 0, (error, [(p, s) for _, p, _, s, _ in case.witness.calls])
    if retry:
        headers = {"Authorization": f"Bearer {case.witness.tokens[-1]}"}
        saved, = [call[4] for call in case.witness.calls if call[1].endswith("/results")]
        response = await case.client.post("/api/agent/runtime/results", headers=headers, json={
            "idempotency_key": "readonly-8d-result-v1", "payload": saved["payload"],
            "receipt_ids": [s["receipt_id"] for s in saved["sources"]],
        })
        assert response.status_code == 200 and response.json() == saved
        assert (await case.client.post("/api/agent/runtime/finish", headers=headers,
                                      json={"status": "completed"})).status_code == 200
    assert before == await harness.business_snapshot(case)
    path = f"/api/agent/tasks/{task_id}"
    activity = await case.client.get(path + "/activity")
    assert activity.status_code == 200, activity.text
    assert "PRIVATE" not in activity.text
    first, last = [i["data"] for i in activity.json()["items"] if i["kind"] == "result"]
    assert first["result_id"] == json.loads(output)["result_id"] and len(first["sources"]) == 2
    assert first["run_id"] == last["run_id"] == json.loads(output)["run_id"]
    events = [i["data"] for i in activity.json()["items"] if i["kind"] == "event"]
    assert events[0]["sources"] == first["sources"]
    if retry:
        assert len(events) == 2 and events[1]["event_type"] == "query_completed"
        assert len(last["sources"]) == len(first["sources"]) + len(events[1]["sources"])
        assert {s["receipt_id"] for s in last["sources"]} == {
            s["receipt_id"] for s in first["sources"] + events[1]["sources"]}
    else:
        assert len(events) == 1
    return path, last


async def test_ag_06_fixed_worker_delivers_one_reviewed_result_for_both_drafts(reviewed, tmp_path):
    case = reviewed
    for changes in ({"payload": {"support": ["invented"]}}, {"reviewed": ["0" * 64]},
                    {"inspection_id": str(uuid4())}, {"reviewed": case.body["reviewed"][1:]}):
        assert (await case.client.post(BASE, json=case.body | changes)).status_code in (409, 422)
    path, result = await run_worker(case, tmp_path, case.body, retry=True)
    async with case.session() as db:
        ids = (await db.scalars(select(AgentProjectionReceipt.receipt_id).where(
            AgentProjectionReceipt.task_id == case.task_id))).all()
        assert len(ids) == 6
    assert (await case.client.post(BASE, json=case.body | {"reviewed": case.body["reviewed"][:1]})).status_code == 409
    objects = {s["projection_id"]: s["source_object_id"] for s in result["sources"] if s["projection_id"] in READS}
    assert objects == dict(zip(READS, map(str, case.ids), strict=True))
    draft = await case.client.post(f"{path}/investigation-drafts", json=dict(
        result_id=result["result_id"], expected_mode="manual", idempotency_key=str(uuid4())))
    assert draft.status_code == 201, draft.text
    assert draft.json()["status"] == "pending"
    assert set(draft.json()["receipts"]) == {s["receipt_id"] for s in result["sources"]}
    assert "L1120" in str(result["payload"]["support"])
    inspection, supplier, fmea, _ = map(str, case.ids)
    for route, fields in [
        ("pfmea-revision-drafts", dict(fmea_id=fmea, proposed_title="需复核的 PFMEA 标题")),
        ("scar-drafts", dict(supplier_id=supplier, inspection_id=inspection,
                             description="来料批次异常", requested_action="请复核检验记录")),
    ]:
        response = await case.client.post(f"{path}/{route}", json=dict(fields,
            result_id=result["result_id"], idempotency_key=uuid4().hex))
        assert response.status_code == 201, response.text
        assert response.json()["status"] == "pending"
    async with case.engine.begin() as conn:
        await conn.execute(text("UPDATE public.tenants SET generation=generation+1 WHERE id=:id"),
                           {"id": case.binding.tenant_id})
    try:
        current = replace(case.binding, generation=case.binding.generation + 1)
        async with case.factory(binding=current) as db:
            scope = SimpleNamespace(user=SimpleNamespace(user_id=case.user_id))
            with pytest.raises(PermissionError):
                await readonly_delivery.get_result_for_view(db, scope, case.task_id, UUID(result["result_id"]))
    finally:
        async with case.engine.begin() as conn:
            await conn.execute(text("UPDATE public.tenants SET generation=:gen WHERE id=:id"),
                               {"gen": case.binding.generation, "id": case.binding.tenant_id})
    async with case.session() as db:
        await db.execute(update(RolePermission).where(RolePermission.role_id == case.role_id,
            RolePermission.module == Module.IQC).values(permission_level=PermissionLevel.NONE))
        await db.commit()
    assert (await case.client.get(path + "/activity")).status_code == 403
    assert (await case.client.post(BASE + "/options", json=case.query)).json() == {"items": []}
    async with case.session() as db:
        await db.execute(update(RolePermission).where(RolePermission.role_id == case.role_id,
            RolePermission.module == Module.IQC).values(permission_level=PermissionLevel.EDIT))
        db.add(IqcInventoryEvent(inspection_id=case.ids[0], sequence=1, kind="amendment", event_key="amendment:1",
                                 payload={"revision": 1}, operated_by=case.admin_user_id))
        await db.commit()
    assert (await case.client.get(path + "/activity")).status_code == 403
    assert (await case.client.post(BASE + "/options", json=case.query)).json() == {"items": []}


async def test_ag_10_changed_review_and_expired_grant_do_not_read_other_objects(reviewed, tmp_path):
    case = reviewed
    async with case.session() as db:
        fmea = await db.get(FMEADocument, case.ids[2])
        fmea.version += 1
        await db.commit()
    assert (await case.client.post(BASE, json=case.body)).status_code == 409
    async def expire():
        async with case.session() as db:
            await db.execute(update(AgentPluginGrant).where(AgentPluginGrant.installation_id == case.plugin_id,
                AgentPluginGrant.capability_id == READS[1]).values(expires_at=datetime.now(UTC)))
            await db.commit()
    case.witness.after_first = expire
    _, result = await run_worker(case, tmp_path, case.body | {"reviewed": case.body["reviewed"][:2]})
    assert "未完成来料取证" in str(result["payload"])
    async with case.session() as db:
        assert await db.scalar(select(AgentProjectionReceipt.receipt_id).where(
            AgentProjectionReceipt.source_object_id.is_not(None))) is None
        grants = (await db.scalars(select(AgentTaskGrant).where(AgentTaskGrant.task_id == case.task_id))).all()
        assert {g.capability_id: g.object_ids for g in grants if g.capability_id in READS} == {
            READS[i]: [str(case.ids[i])] for i in (0, 1)}

    # Identical free text in a normal task must not activate the supplement.
    case.witness.after_first = None
    ordinary = await case.client.post("/api/agent/tasks", json=case.query | {
        "request_key": uuid4().hex, "initial_text": iqc_evidence.INSTRUCTION})
    assert ordinary.status_code == 201
    code, _, _ = await harness.execute_cli(case, tmp_path, finish="completed", key=uuid4().hex)
    assert code == 0
    activity = await case.client.get(f'/api/agent/tasks/{ordinary.json()["task_id"]}/activity')
    result, = [i["data"] for i in activity.json()["items"] if i["kind"] == "result"]
    assert len(result["sources"]) == 2
    assert all(s["projection_id"] == harness.SUMMARY for s in result["sources"])
