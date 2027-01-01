"""AG-06/07/10/11/12. Real Pi, isolated database, synthetic model only."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update

from app.core.deps import get_request_scope
from app.core.permissions import Module
from app.main import app
from app.models.agent_task import AgentTask
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier
from app.services.agent import assistant, assistant_lot, pi_agent, provider_adapter
from tests.services.agent_runtime.conftest import grant_task_start, sample_capa  # noqa: F401

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]
CHAT = "/api/agent/assistant"
CHECK = CHAT + "/lot/check"
QUESTION = {"question": "查一下 L1120 批次泄漏，看看来料、供应商历史和 PFMEA 有没有关联"}
CALL = {"id": "lot", "name": "investigate_lot", "arguments": {}}


@pytest.mark.parametrize("question", ["IQC 的 AQL 0.65 和 1.0 有什么区别？", "来料 IQC 如何满足 ISO9001 的要求？"])
async def test_quality_standards_stay_in_general_chat(admin_client, investigation, question):
    model = investigation[0]
    model.return_value = provider_adapter.AssistantTurn("请核对适用标准。", [])
    response = await admin_client.post(CHAT, json={"question": question})
    assert response.status_code == 200
    assert response.json()["answer"] == "请核对适用标准。"
    assert response.json()["investigation"] is None
    assert all(tool["function"]["name"] != "investigate_lot" for tool in model.await_args.args[2])


@pytest_asyncio.fixture
async def investigation(db, admin_user, sample_capa, monkeypatch):  # noqa: F811
    await grant_task_start(db, admin_user.role_id)
    client = provider_adapter.ProviderClient("openai", None, "synthetic")
    monkeypatch.setattr(provider_adapter, "build_client", AsyncMock(return_value=client))
    model = AsyncMock(return_value=provider_adapter.AssistantTurn("已保存根因", [CALL]))
    monkeypatch.setattr(provider_adapter, "chat_with_tools", model)
    factory = sample_capa.factory_id
    line = sample_capa.product_line_code
    coords = dict(factory_id=factory, product_line_code=line)
    supplier = Supplier(factory_id=factory, supplier_no="SUP-0028", name="内部供应商", short_name="供应商",
                        contact_phone="secret-phone", created_by=admin_user.user_id, product_scope=line)
    graph = {"nodes": [
        {"id": "m", "type": "FailureMode", "name": "密封失效"},
        {"id": "a", "type": "FailureCause", "name": "截面尺寸偏小"},
        {"id": "b", "type": "FailureCause", "name": "工装压伤"},
        {"id": "d", "type": "FailureCause", "name": "无失效链"},
    ], "edges": [{"source": k, "target": "m", "type": "CAUSE_OF"} for k in ("a", "b")]}
    doc = FMEADocument(**coords, document_no="PFMEA-PV42", version=5, status="approved",
                       title="泵体", graph_data=graph)
    other = FMEADocument(**coords, document_no="PFMEA-OTHER", status="approved", title="其他", graph_data=graph)
    db.add_all([supplier, doc, other])
    await db.flush()
    sample_capa.fmea_ref_id = doc.fmea_id
    cp = ControlPlan(**coords, document_no="CP-PV42", version=6, status="approved", title="泵体",
                     fmea_ref_id=doc.fmea_id, part_no="PV42")
    db.add_all([cp, ControlPlan(**coords, document_no="CP-OTHER", status="approved", title="其他",
                                fmea_ref_id=other.fmea_id, part_no="OTHER")])
    await db.flush()
    db.add(ControlPlanItem(cp_id=cp.cp_id, factory_id=factory, process_name="装配", control_method="逐件气密测试",
                           reaction_plan="隔离后复测"))
    def inspection(number, lot, days=0, part="SEAL", **kwargs):
        return IqcInspection(**coords, inspection_no=number, supplier_id=supplier.supplier_id, lot_no=lot,
                             part_no=part, part_name="密封圈", inspection_result="rejected", status="judged",
                             sample_qty=32, defect_qty=3, judged_by=admin_user.user_id,
                             judged_at=datetime.now(UTC) - timedelta(days=days), **kwargs)

    current = inspection("IQC-2026-0118", "L1120", linked_capa_id=sample_capa.report_id)
    db.add_all([current, inspection("IQC-A", "L1106", 14), inspection("IQC-B", "L1105", 20),
                inspection("IQC-OLD", "L1000", 93), inspection("IQC-OTHER", "L1001", 2, "OTHER")])
    await db.flush()
    item = IqcInspectionItem(inspection_id=current.inspection_id, factory_id=factory, category="尺寸",
                             item_name="截面直径", inspect_type="variable", spec_unit="mm", spec_lower=2.0)
    db.add_all([item, inspection("IQC-RE", "L1101", 1, parent_inspection_id=current.inspection_id)])
    await db.flush()
    for seq in range(1, 4):
        db.add(IqcItemMeasurement(item_id=item.item_id, factory_id=factory, sequence_no=seq,
                                   measured_value=1900, evidence={"normalized_value": 1.9, "remark": "secret-body"}))
    await db.flush()
    return model, current, doc, cp, supplier


async def revoke(db, user, module):
    await db.execute(delete(RolePermission).where(RolePermission.role_id == user.role_id,
                                                   RolePermission.module == module))


async def test_real_pi_lot_receipts_and_safe_followup(db, admin_client, investigation):
    model, current, doc, cp, _ = investigation
    before = await db.scalar(select(func.count()).select_from(AgentTask))
    response = await admin_client.post(CHAT, json=QUESTION | {"page": "/dashboard"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["actions"] == [] and "已保存" not in response.text
    for expected in ("32 件", "3 次低于下限", "1.9mm", "近 90 天同料号其他批次正式异常 2 单", "IQC-A",
                     "IQC-B", "SUP-0028", "PFMEA-PV42 v5", "截面尺寸偏小", "工装压伤", "CP-PV42 v6",
                     "逐件气密测试", "隔离后复测", "更换批次"):
        assert expected in response.text
    for excluded in ("IQC-OLD", "IQC-OTHER", "IQC-RE", "PFMEA-OTHER", "CP-OTHER", "无失效链", "secret-"):
        assert excluded not in response.text
    assert result["sources"][0]["entity_id"] == str(current.inspection_id)
    assert result["investigation"]["inspection_id"] == str(current.inspection_id)
    assert result["investigation"]["linked_report_id"] == str(current.linked_capa_id)
    receipt = result["investigation"]["receipt"]
    assert (await admin_client.post(CHECK, json={"receipt": receipt})).status_code == 204
    followup = {"question": "核对失效原因与控制方法", "lot_receipt": receipt}
    answer = await admin_client.post(CHAT, json=followup)
    assert answer.status_code == 200 and answer.json()["sources"][0]["entity_type"] in {"control_plan", "fmea"}
    assert model.await_count == 2
    for call in model.await_args_list:
        _, messages, tools = call.args
        assert [tool["function"]["name"] for tool in tools] == ["investigate_lot"]
        for private in ("工装压伤", "逐件气密测试", str(current.inspection_id), current.inspection_no, "L1120", receipt):
            assert private not in str((messages, tools))
    assert await db.scalar(select(func.count()).select_from(AgentTask)) == before
    assert (await db.scalar(select(AuditLog.new_values).where(AuditLog.action == "assistant_reply"))) == {
        "tools": ["investigate_lot"]}
    assert doc.version == 5 and cp.version == 6 and current.defect_qty == 3


async def test_lot_draft_followup_requires_a_separate_task_and_formal_handoff(db, admin_client, investigation):
    _, current, doc, cp, _ = investigation
    before = await db.scalar(select(func.count()).select_from(AgentTask))
    initial = (await admin_client.post(CHAT, json=QUESTION)).json()
    receipt = initial["investigation"]["receipt"]
    for question, expected in [
        ("帮我起草 SCAR 和 PFMEA 修订草稿", ("未写入草稿", "核对关联 8D", "按拒收记录起草", "控制计划影响")),
        ("直接发出 SCAR 并提交修订", ("只核对了来料记录", "有权人员")),
    ]:
        response = await admin_client.post(CHAT, json={"question": question, "lot_receipt": receipt})
        assert response.status_code == 200
        data = response.json()
        assert data["actions"] == [] and all(text in data["answer"] for text in expected)
        assert data["investigation"]["linked_report_id"] == str(current.linked_capa_id)
    other = (await admin_client.post(CHAT, json={"question": "为 L1106 生成 SCAR 草稿"})).json()
    assert other["investigation"]["linked_report_id"] is None
    assert "独立任务" not in other["answer"] and "未写入草稿" in other["answer"]
    assert await db.scalar(select(func.count()).select_from(AgentTask)) == before
    assert doc.version == 5 and cp.version == 6


@pytest.mark.parametrize("change", ["order", "material", "permission"])
async def test_lot_production_is_bound_to_inspection_and_rechecked(db, admin_user, admin_client, investigation, change):
    from app.models.mes import MESProductionOrder
    from tests.account_access_gates.production_sample import seed_trace

    model, current, *_ = investigation
    _, mes, _ = await seed_trace(db, current.factory_id, current.product_line_code, admin_user.user_id,
                                 inspection=current)
    response = await admin_client.post(CHAT, json=QUESTION)
    assert response.status_code == 200, response.text
    panel = response.json()["investigation"]
    assert panel["production"] is not None, response.text
    for expected in ("3 次低于下限", "工装压伤", "逐件气密测试", "PO-2026-0812", "P1123", "F-03", "12/240", "Rev.A",
                     "ECN-2026-0142", "Rev.B"):
        assert expected in response.text
    assert "PRIVATE" not in response.text and "unit_price" not in response.text
    question = {"question": panel["followups"][-1], "lot_receipt": panel["receipt"]}
    answer = await admin_client.post(CHAT, json=question)
    assert "P1123" in answer.json()["answer"]
    assert all("P1123" not in str(call.args) for call in model.await_args_list)
    if change == "order":
        await db.execute(update(MESProductionOrder).where(MESProductionOrder.connection_id == mes.connection_id)
                         .values(actual_qty=241))
    elif change == "material":
        current.part_no = "OTHER"
        await db.flush()
    else:
        await revoke(db, admin_user, Module.MES)
    assert (await admin_client.post(CHECK, json={"receipt": panel["receipt"]})).status_code == 403
    assert (await admin_client.post(CHAT, json=question)).status_code == 403
    fresh = await admin_client.post(CHAT, json=QUESTION)
    assert fresh.status_code == 200
    if change != "order":
        assert "P1123" not in fresh.text and "Rev.A" not in fresh.text


async def test_choice_is_bound_to_visible_matches_and_stale_receipt_fails(db, admin_client, investigation):
    model, current, _, _, supplier = investigation
    other = IqcInspection(factory_id=current.factory_id, product_line_code=current.product_line_code,
                          supplier_id=supplier.supplier_id, inspection_no="IQC-NEW", lot_no="Q-44/2", part_no="PV42")
    current.lot_no = "Q-44/2"
    db.add(other)
    await db.flush()
    question = {"question": "查一下批次 Q-44/2 的检验记录"}
    response = await admin_client.post(CHAT, json=question)
    panel = response.json()["investigation"]
    assert len(panel["choices"]) == 2 and not response.json()["sources"]
    select_body = {"question": "调查所选检验单", "lot_receipt": panel["receipt"]}
    assert (await admin_client.post(CHAT, json=select_body | {"lot_choice": str(uuid4())})).status_code == 403
    assert model.await_count == 1
    res = await admin_client.post(CHAT, json=select_body | {"lot_choice": str(other.inspection_id)})
    assert res.status_code == 200 and res.json()["sources"][0]["document_no"] == "IQC-NEW"
    assert "CP-PV42" in res.text and "PFMEA-PV42" in res.text and "工装压伤" in res.text
    assert "IQC-2026-0118" not in res.text
    await db.execute(update(IqcInspection).where(IqcInspection.inspection_id == other.inspection_id)
                     .values(part_no="CHANGED"))
    assert (await admin_client.post(CHECK, json={"receipt": panel["receipt"]})).status_code == 403
    assert (await admin_client.post(CHAT, json=select_body)).status_code == 403


@pytest.mark.parametrize("module", [Module.AGENT_TASK, Module.IQC, Module.CAPA, Module.FMEA,
                                    Module.PLANNING, Module.SUPPLIER])
async def test_revoke_after_tool_before_delivery(db, admin_user, admin_client, investigation, monkeypatch, module):
    audit = assistant.write_audit_raw
    async def revoke_then_audit(*args, **kwargs):
        await revoke(db, admin_user, module)
        return await audit(*args, **kwargs)
    monkeypatch.setattr(assistant, "write_audit_raw", revoke_then_audit)
    response = await admin_client.post(CHAT, json=QUESTION)
    assert response.status_code == 403 and "工装压伤" not in response.text


async def test_lot_missing_grants_no_disclosure_or_model_substitution(db, admin_user, admin_client, investigation):
    model, _, _, _, _ = investigation
    for module in (Module.SUPPLIER, Module.FMEA, Module.PLANNING):
        await revoke(db, admin_user, module)
    linked = (await admin_client.post(CHAT, json=QUESTION)).json()
    assert [s["entity_type"] for s in linked["sources"]] == ["iqc"]
    assert linked["investigation"]["linked_report_id"] == str(investigation[1].linked_capa_id)
    await revoke(db, admin_user, Module.CAPA)
    assert (await admin_client.post(CHECK, json={"receipt": linked["investigation"]["receipt"]})).status_code == 403
    res = await admin_client.post(CHAT, json=QUESTION)
    assert res.status_code == 200 and len(res.json()["sources"]) == 1
    assert res.json()["investigation"]["linked_report_id"] is None
    assert all(name not in res.text for name in ("SUP-0028", "IQC-B", "供应商", "控制方法", "PFMEA"))
    model.return_value = provider_adapter.AssistantTurn("伪造超差记录", [])
    res = await admin_client.post(CHAT, json=QUESTION)
    assert "伪造" not in res.text and res.json()["sources"] == []
    model.return_value = provider_adapter.AssistantTurn("", [CALL | {"arguments": {"factory": "elsewhere"}}])
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 403
    await revoke(db, admin_user, Module.IQC)
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 403
    assert model.await_count == 4


async def test_linked_report_loses_inherited_source_access(admin_client, investigation, monkeypatch):
    panel = (await admin_client.post(CHAT, json=QUESTION)).json()["investigation"]
    assert panel["linked_report_id"]
    monkeypatch.setattr(assistant_lot, "readable_capa", AsyncMock(return_value=False))
    assert (await admin_client.post(CHECK, json={"receipt": panel["receipt"]})).status_code == 403
    fresh = (await admin_client.post(CHAT, json=QUESTION)).json()
    assert fresh["investigation"]["linked_report_id"] is None
    assert all(s["entity_type"] != "capa" for s in fresh["sources"])


async def test_other_line_hidden_and_expired_receipt(db, admin_user, admin_client, investigation, monkeypatch):
    model, current, _, _, supplier = investigation
    await db.execute(update(RoleDefinition).where(RoleDefinition.id == admin_user.role_id)
                     .values(bypass_row_level_security=False))
    db.add(UserProductLine(user_id=admin_user.user_id, product_line_code=current.product_line_code))
    db.add(ProductLine(code="HIDDEN", factory_id=current.factory_id, name="HIDDEN"))
    await db.flush()
    db.add(IqcInspection(factory_id=current.factory_id, product_line_code="HIDDEN", supplier_id=supplier.supplier_id,
                         lot_no=current.lot_no, inspection_no="IQC-HIDDEN"))
    await db.flush()
    res = await admin_client.post(CHAT, json=QUESTION)
    assert res.status_code == 200 and "HIDDEN" not in res.text
    receipt = res.json()["investigation"]["receipt"]
    assert (await admin_client.post(CHECK, json={"receipt": receipt + "x"})).status_code == 403
    monkeypatch.setattr(assistant_lot, "_TTL", -1)
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 403
    monkeypatch.setattr(pi_agent.shutil, "which", lambda _: None)
    assert (await admin_client.post(CHAT, json=QUESTION)).status_code == 503
    assert model.await_count == 2


@pytest.mark.parametrize("changed", ["graph", "plan", "measurement", "supplier", "line"])
async def test_source_mutation_invalidates_checks_and_followups(db, admin_client, investigation, changed):
    model, current, doc, cp, supplier = investigation
    response = await admin_client.post(CHAT, json=QUESTION)
    receipt = response.json()["investigation"]["receipt"]
    if changed == "graph":
        doc.version += 1
    elif changed == "plan":
        await db.execute(update(ControlPlanItem).where(ControlPlanItem.cp_id == cp.cp_id)
                         .values(reaction_plan="新版反应计划"))
    elif changed == "measurement":
        await db.execute(update(IqcItemMeasurement).where(IqcItemMeasurement.item_id.in_(
            select(IqcInspectionItem.item_id).where(IqcInspectionItem.inspection_id == current.inspection_id)
        )).values(evidence={"normalized_value": 2.2}))
    elif changed == "supplier":
        supplier.product_scope = "OTHER"
    else:
        await db.execute(update(ProductLine).where(ProductLine.code == current.product_line_code)
                         .values(is_active=False))
    await db.flush()
    assert (await admin_client.post(CHECK, json={"receipt": receipt})).status_code == 403
    assert (await admin_client.post(CHAT, json={"question": "还有什么？", "lot_receipt": receipt})).status_code == 403
    assert model.await_count == 1


async def test_no_cross_factory_or_cross_line_inference(db, admin_client, investigation):
    from app.models.factory import Factory

    # Exercise the actual factory_id dependency instead of the fixture's fixed factory.
    app.dependency_overrides.pop(get_request_scope)
    _, current, doc, cp, supplier = investigation
    other = Factory(code="ALT", name="其他工厂")
    db.add(other)
    await db.flush()
    db.add(ProductLine(factory_id=other.id, code="ALT", name="其他线"))
    await db.flush()
    db.add(IqcInspection(factory_id=other.id, product_line_code="ALT", supplier_id=supplier.supplier_id,
                         lot_no=current.lot_no, inspection_no="IQC-HIDDEN"))
    supplier.product_scope = "ALT"
    doc.product_line_code = "ALT"
    cp.part_no = current.part_no
    await db.flush()
    res = await admin_client.post(f"{CHAT}?factory_id={current.factory_id}", json=QUESTION)
    assert res.status_code == 200 and [s["document_no"] for s in res.json()["sources"]] == [current.inspection_no]
    assert all(term not in res.text for term in ("IQC-HIDDEN", "SUP-0028", "CP-PV42", "PFMEA-PV42"))
    receipt = res.json()["investigation"]["receipt"]
    assert (await admin_client.post(f"{CHECK}?factory_id={other.id}", json={"receipt": receipt})).status_code == 403


async def test_unknown_lot_and_stale_plan_fail_closed(db, admin_client, investigation):
    _, _, doc, cp, _ = investigation
    cp.sync_pending = True
    await db.flush()
    res = await admin_client.post(CHAT, json=QUESTION)
    assert doc.document_no in res.text and cp.document_no not in res.text
    unknown = await admin_client.post(CHAT, json={"question": "查 L112 的来料异常"})
    assert unknown.status_code == 200 and unknown.json()["sources"] == []
    assert unknown.json()["investigation"] is None and "L1120" not in unknown.text


async def test_formal_amendments_invalidate_current_and_history_counts(db, admin_client, investigation):
    _, current, _, _, _ = investigation
    past = await db.scalar(select(IqcInspection).where(IqcInspection.inspection_no == "IQC-A"))
    for target in (current, past):
        original = (await admin_client.post(CHAT, json=QUESTION)).json()
        receipt = original["investigation"]["receipt"]
        result = await admin_client.post(f"/api/iqc/inspections/{target.inspection_id}/amendments", json={
            "reason": "复核量具校准后确认原读数抄录错误",
            "change": {"sample_defect_qty": {"before": 3, "after": 1}},
            "evidence_ref": f"CALIBRATION-{target.lot_no}", "affected_lot": target.lot_no,
        })
        assert result.is_success, result.text
        assert target.defect_qty == 3
        assert (await admin_client.post(CHECK, json={"receipt": receipt})).status_code == 403
        assert (await admin_client.post(CHAT, json={"question": "继续", "lot_receipt": receipt})).status_code == 403
        refreshed = (await admin_client.post(CHAT, json=QUESTION)).json()
        source = next(s for s in refreshed["sources"] if s["document_no"] == target.inspection_no)
        assert "记录不合格 1 件（更正 v1" in source["chunk_text"] and "记录不合格 3 件" not in source["chunk_text"]
        assert "记录不合格 1 件" in refreshed["answer"] and "记录不合格 3 件" not in refreshed["answer"]


async def test_new_approved_snapshot_even_with_identical_content_ages_out_plan(
    db, admin_client, admin_user, investigation,
):
    from app.services.version_service import create_fmea_version

    _, _, doc, cp, _ = investigation
    initial = await create_fmea_version(db, doc, "approve", "批准 V1", admin_user.user_id)
    cp.source_fmea_version_id = initial.version_id
    await db.flush()
    first = await admin_client.post(CHAT, json=QUESTION)
    assert "PFMEA-PV42 v1" in first.text and cp.document_no in first.text
    await create_fmea_version(db, doc, "approve", "批准 V2", admin_user.user_id)
    receipt = first.json()["investigation"]["receipt"]
    assert (await admin_client.post(CHECK, json={"receipt": receipt})).status_code == 403
    current = await admin_client.post(CHAT, json=QUESTION)
    assert "PFMEA-PV42 v2" in current.text and cp.document_no not in current.text


async def test_report_origin_and_principal_are_not_transferable(
    db, admin_client, admin_user, other_admin_user, investigation,
):
    _, current, _, _, _ = investigation
    context = {"report_id": str(current.linked_capa_id)}
    response = await admin_client.post(CHAT, json=QUESTION | context)
    assert response.status_code == 200
    check = {"receipt": response.json()["investigation"]["receipt"]}
    assert (await admin_client.post(CHECK, json=check)).status_code == 403
    assert (await admin_client.post(CHECK, json=check | context)).status_code == 204
    scope = app.dependency_overrides[get_request_scope]()
    scope.user = other_admin_user
    assert (await admin_client.post(CHECK, json=check | context)).status_code == 403
    scope.user = admin_user
    await revoke(db, admin_user, Module.CAPA)
    assert (await admin_client.post(CHECK, json=check | context)).status_code == 403
