"""IQC-19, through real tenant schemas, employee APIs and the local Pi process."""
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.agent_task import AgentTask
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.role import RoleDefinition, RolePermission
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.schemas.platform import TenantCreateRequest
from app.services import tenant_migrator
from app.services.agent import pi_agent, provider_adapter
from tests.ci.owned_resources import verify_owned_database, verify_owned_instance
from tests.iqc_gates.conftest import seed_case

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest.fixture
async def investigation_tenants(sessionmaker, monkeypatch):
    verify_owned_database(verify_owned_instance(os.environ))
    engine = sessionmaker.kw["bind"]
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_R7_IQC_INVESTIGATION_ENABLED", False)
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(tenant_migrator, "engine", engine)
    tenants = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://iqc-investigation") as client:
            scenarios = []
            for _ in range(2):
                slug = f"iqcinvestigation{uuid4().hex[:10]}"
                tenant = await tenant_migrator.provision_new(TenantCreateRequest(
                    slug=slug, name=slug, admin_email="bootstrap@example.test",
                    admin_password="Synthetic-local-fixture-123",
                ))
                tenants.append(tenant)
                binding = database._business_binding(tenant)
                async with database.tenant_async_session(binding=binding) as db:
                    case = await seed_case(db, client, tenant)
                    roles = (await db.scalars(select(RoleDefinition.id).where(
                        RoleDefinition.role_key.like("iqc-gate-%"),
                        RoleDefinition.name_en.in_(["engineer", "manager", "other-line", "other-factory"]),
                    ))).all()
                    assert len(roles) == 4
                    for role in roles:
                        db.add(RolePermission(role_id=role, module=Module.AGENT_TASK,
                                              permission_level=PermissionLevel.CREATE))
                    row = await case.add_inspection(status="judged", inspection_result="rejected",
                        judged_by=case.manager_id, judged_at=datetime.now(UTC), defect_description="合成凭证：表面黑点")
                    await db.commit()
                    scenarios.append((binding, case, row.inspection_id))
            yield scenarios
    finally:
        for tenant in tenants:
            async with engine.begin() as cleanup:
                assert tenant.slug.startswith("iqcinvestigation")
                await cleanup.execute(text(f'DROP SCHEMA "{tenant.schema_name}" CASCADE'))
                await cleanup.execute(text("DELETE FROM public.tenants WHERE id = :tenant"), {"tenant": tenant.id})


@pytest.fixture
def model(monkeypatch):
    # Keep the actual Pi process. The configured model adapter uses a synthetic answer.
    monkeypatch.setattr(provider_adapter, "build_client", AsyncMock(return_value=object()))
    call = AsyncMock(return_value={"next_step": "check_existing"})
    monkeypatch.setattr(provider_adapter, "complete_json", call)
    return call


async def test_iqc19_preview_and_repeated_confirm_are_scoped_and_read_only(investigation_tenants, monkeypatch, model):
    (binding, owner, inspection_id), (_, other_tenant, _) = investigation_tenants
    base = f"/api/iqc/inspections/{inspection_id}"
    preview_url = f"{base}/investigations/preview"
    confirm_url = f"{base}/investigations/confirm"
    api = owner.api
    assert not (await api.get(base, headers=owner.engineer)).json()["investigation_available"]
    assert (await api.post(preview_url, headers=owner.engineer)).status_code == 404
    assert (await api.post(confirm_url, headers=owner.engineer, json={"version": "a" * 64})).status_code == 404
    assert model.await_count == 0

    monkeypatch.setattr(settings, "AGENT_R7_IQC_INVESTIGATION_ENABLED", True)
    assert (await api.get(base, headers=owner.engineer)).json()["investigation_available"]
    assert not (await api.get(base, headers=owner.viewer)).json()["investigation_available"]
    for denied in (owner.viewer, owner.other_line, owner.other_factory, other_tenant.engineer):
        assert (await api.post(preview_url, headers=denied)).status_code == 404
    assert model.await_count == 0

    async def business_state():
        async with database.tenant_async_session(binding=binding) as db:
            inspection = await db.get(IqcInspection, inspection_id)
            counts = [await db.scalar(select(func.count()).select_from(model))
                      for model in (AgentTask, CAPAEightD, SupplierSCAR)]
            return inspection.status, inspection.updated_at, inspection.linked_capa_id, inspection.linked_scar_id, counts

    before = await business_state()
    preview = await api.post(preview_url, headers=owner.engineer)
    assert preview.status_code == 200, preview.text
    assert preview.headers["Cache-Control"] == "no-store"
    result = preview.json()
    assert result["next_step"] == "check_existing" and result["gaps"] == []
    assert not result["can_handoff"]
    handoff = {"version": result["version"], "lot_no": result["facts"]["lot"], "reason": "普通单次异常"}
    assert (await api.post(f"{base}/investigations/handoff", headers=owner.engineer, json=handoff)).status_code == 409
    assert "表面黑点" in result["d2_draft"]
    assert "表面黑点" not in model.await_args.args[1] and str(inspection_id) not in model.await_args.args[1]
    repeated = await api.post(preview_url, headers=owner.engineer)
    assert repeated.json() == result
    assert (await api.post(confirm_url, headers=other_tenant.engineer, json={"version": result["version"]})).status_code == 404
    assert (await api.post(confirm_url, headers=owner.manager, json={"version": result["version"]})).status_code == 409
    for _ in range(2):
        copied = await api.post(confirm_url, headers=owner.engineer, json={"version": result["version"]})
        assert copied.status_code == 200 and copied.json() == {"d2_draft": result["d2_draft"]}
    assert await business_state() == before

    async with database.tenant_async_session(binding=binding) as db:
        row = await db.get(IqcInspection, inspection_id)
        row.defect_description = None
        await db.commit()
    stale = await api.post(confirm_url, headers=owner.engineer, json={"version": result["version"]})
    assert stale.status_code == 409 and "表面黑点" not in stale.text
    missing = await api.post(preview_url, headers=owner.engineer)
    assert missing.status_code == 200 and missing.json()["gaps"] == ["observation"]
    assert missing.json()["d2_draft"] is None

    async with database.tenant_async_session(binding=binding) as db:
        row = await db.get(IqcInspection, inspection_id)
        scar = SupplierSCAR(scar_no="SCAR-IQC-19", supplier_id=row.supplier_id, factory_id=row.factory_id,
            product_line_code=row.product_line_code, source_type="iqc", source_id=row.inspection_id,
            description="已有调查的内部正文不随建议交付")
        db.add(scar)
        await db.flush()
        row.linked_scar_id = scar.scar_id
        await db.commit()
    model.return_value = {"next_step": "review_existing"}
    linked = await api.post(preview_url, headers=owner.engineer)
    assert linked.status_code == 200, linked.text
    assert linked.json()["investigations"] == [{"number": scar.scar_no, "href": f"/scars/{scar.scar_id}"}]
    assert "已有调查的内部正文" not in linked.text

    async with database.tenant_async_session(binding=binding) as db:
        row = await db.get(IqcInspection, inspection_id)
        row.defect_description = "合成凭证：表面黑点"
        child = IqcInspection(
            inspection_no="IQC-IQC19-R1", supplier_id=row.supplier_id, factory_id=row.factory_id,
            product_line_code=row.product_line_code, parent_inspection_id=inspection_id, re_inspection=True,
            status="judged", inspection_result="rejected", judged_by=owner.manager_id, judged_at=datetime.now(UTC),
        )
        db.add(child)
        await db.flush()
        db.add(IqcInspection(
            inspection_no="IQC-IQC19-R2", supplier_id=row.supplier_id, factory_id=row.factory_id,
            product_line_code=row.product_line_code, parent_inspection_id=child.inspection_id, re_inspection=True,
        ))
        await db.commit()
    model.return_value = {"next_step": "verify_reinspection"}
    reviews = await api.post(preview_url, headers=owner.engineer)
    assert reviews.status_code == 200, reviews.text
    assert reviews.json()["gaps"] == ["reinspection"] and reviews.json()["d2_draft"] is None
    assert {record["number"] for record in reviews.json()["records"]} >= {"IQC-IQC19-R1", "IQC-IQC19-R2"}

    async with database.tenant_async_session(binding=binding) as db:
        db.add(IqcInventoryEvent(
            inspection_id=child.inspection_id, kind="amendment", sequence=1,
            event_key="correction", payload={}, operated_by=owner.manager_id,
        ))
        await db.commit()
    amended = await api.post(preview_url, headers=owner.engineer)
    assert amended.json()["gaps"] == ["reinspection", "amendment"]
    assert not amended.json()["can_handoff"] and amended.json()["d2_draft"] is None


async def test_iqc19_missing_pi_or_authority_never_delivers_a_preview(investigation_tenants, monkeypatch, model):
    (binding, owner, inspection_id), _ = investigation_tenants
    url = f"/api/iqc/inspections/{inspection_id}/investigations/preview"
    monkeypatch.setattr(settings, "AGENT_R7_IQC_INVESTIGATION_ENABLED", True)
    find_node = pi_agent.shutil.which
    with monkeypatch.context() as patch:
        patch.setattr(pi_agent.shutil, "which", lambda name: None if name == "node" else find_node(name))
        assert (await owner.api.post(url, headers=owner.engineer)).status_code == 503
    assert model.await_count == 0
    model.return_value = {"next_step": "check_existing", "d2_draft": "绕过员工确认"}
    invalid = await owner.api.post(url, headers=owner.engineer)
    assert invalid.status_code == 503 and "绕过员工确认" not in invalid.text
    model.reset_mock()

    async def revoke_during_turn(*_):
        async with database.tenant_async_session(binding=binding) as db:
            user = await db.get(User, owner.engineer_id)
            permission = await db.scalar(select(RolePermission).where(
                RolePermission.role_id == user.role_id, RolePermission.module == Module.AGENT_TASK))
            await db.delete(permission)
            await db.commit()
        return {"next_step": "check_existing"}

    model.side_effect = revoke_during_turn
    reply = await owner.api.post(url, headers=owner.engineer)
    assert reply.status_code == 404 and "表面黑点" not in reply.text
    assert model.await_count == 1


async def test_iqc19_handoff_binds_review_replays_receipt_and_never_updates_report(
    investigation_tenants, monkeypatch, model,
):
    (binding, case, inspection_id), (_, other, _) = investigation_tenants
    monkeypatch.setattr(settings, "AGENT_R7_IQC_INVESTIGATION_ENABLED", True)
    url = f"/api/iqc/inspections/{inspection_id}/investigations"

    async def preview():
        response = await case.api.post(f"{url}/preview", headers=case.engineer)
        assert response.status_code == 200, response.text
        return response.json()

    async with database.tenant_async_session(binding=binding) as db:
        row = await db.get(IqcInspection, inspection_id)
        row.has_safety_defect = True
        row.part_revision = "B"
        row.sample_qty = 32
        row.defect_qty = 3
        row.defect_description = "3 件密封圈截面直径低于下限"
        await db.commit()

    review = await preview()
    assert review["can_handoff"] and "3 件密封圈" in review["d2_draft"]
    body = {"lot_no": row.lot_no, "reason": "核实装配后泄漏与尺寸异常的关系", "version": review["version"]}

    async def submit(headers=case.engineer, **changes):
        return await case.api.post(f"{url}/handoff", headers=headers, json=body | changes)

    assert (await submit(lot_no="WRONG")).status_code == 409
    assert (await submit(version="0" * 64)).status_code == 409
    assert (await submit(d2_draft="未经核对的事实")).status_code == 422
    assert (await submit(case.manager)).status_code == 409
    for denied in (case.viewer, case.other_line, case.other_factory, other.engineer):
        assert (await submit(denied)).status_code == 404
    async with database.tenant_async_session(binding=binding) as db:
        current = await db.get(IqcInspection, inspection_id)
        current.part_revision = "C"
        await db.commit()
    assert (await submit()).status_code == 409
    review = await preview()
    body["version"] = review["version"]
    assert "版本 C" in review["d2_draft"] and "抽样量 32，样本中不合格 3 件" in review["d2_draft"]
    async with database.tenant_async_session(binding=binding) as db:
        assert not await db.scalar(select(func.count()).select_from(CAPAEightD))
        user = await db.get(User, case.engineer_id)
        permission = await db.scalar(select(RolePermission).where(
            RolePermission.role_id == user.role_id, RolePermission.module == Module.CAPA))
        permission.permission_level = PermissionLevel.VIEW
        await db.commit()
    denied = await submit()
    assert denied.status_code == 404 and "密封圈" not in denied.text
    async with database.tenant_async_session(binding=binding) as db:
        assert not await db.scalar(select(func.count()).select_from(CAPAEightD))
        grant = await db.get(RolePermission, permission.id)
        grant.permission_level = PermissionLevel.EDIT
        await db.commit()

    first = await submit()
    assert first.status_code == 200, first.text
    assert first.headers["Cache-Control"] == "no-store"
    report_id = UUID(first.json()["report_id"])
    assert (await submit()).json() == first.json()
    assert (await submit(reason="另一次请求")).status_code == 409
    detail = await case.api.get(f"/api/capa/{report_id}", headers=case.engineer)
    assert detail.status_code == 200, detail.text
    assert detail.json()["d2_description"] == review["d2_draft"]
    assert detail.json()["status"] == "D1_TEAM"
    assert body["reason"] not in detail.json()["d2_description"]
    advance = await case.api.post(f"/api/capa/{report_id}/advance", headers=case.engineer,
                                  json={"target_state": "D2_DESCRIPTION"})
    assert advance.status_code in (400, 403, 409, 422)
    async with database.tenant_async_session(binding=binding) as db:
        linked = await db.get(IqcInspection, inspection_id)
        assert linked.linked_capa_id == report_id and linked.inspection_result == "rejected"
        report = (await db.scalars(select(CAPAEightD))).one()
        assert report.gate_evidence == {
            "part_no": row.part_no, "part_revision": "C", "lot_no": row.lot_no,
            "sources": [{"kind": "iqc_inspection", "record_id": str(inspection_id), "document_no": row.inspection_no}],
        }
        audit = (await db.scalars(select(AuditLog).where(AuditLog.record_id == inspection_id))).one()
        assert audit.changed_fields["investigation_version"] == body["version"]
        assert audit.changed_fields["reason"] == body["reason"] and audit.operated_by == case.engineer_id
        # Simulate a downstream report that has already advanced beyond D2.
        report.status = "D3_INTERIM"
        report.d2_description = "已由工程师确认"
        await db.commit()
    model.return_value = {"next_step": "review_existing"}
    linked_review = await preview()
    assert not linked_review["can_handoff"]
    assert linked_review["investigations"] == [{"number": report.document_no, "href": f"/capa/{report_id}"}]
    assert (await submit()).json() == first.json()
    assert (await submit(version=linked_review["version"])).status_code == 409
    inspection_url = f"/api/iqc/inspections/{inspection_id}"
    assert (await case.api.get(inspection_url, headers=case.engineer)).json()["linked_capa_id"] == str(report_id)
    manual = await case.api.post(f"{inspection_url}/trigger-capa", headers=case.engineer,
                                 json={"reason": "重新办理", "lot_no": row.lot_no})
    assert manual.json()["linked_capa_id"] == str(report_id)
    async with database.tenant_async_session(binding=binding) as db:
        saved = (await db.scalars(select(CAPAEightD))).one()
        assert (saved.status, saved.d2_description) == ("D3_INTERIM", "已由工程师确认")
        user = await db.get(User, case.engineer_id)
        permission = await db.scalar(select(RolePermission).where(
            RolePermission.role_id == user.role_id, RolePermission.module == Module.CAPA))
        await db.delete(permission)
        await db.commit()
    denied = await submit()
    assert denied.status_code == 404 and str(report_id) not in denied.text
    assert (await case.api.get(inspection_url, headers=case.engineer)).json()["linked_capa_id"] is None
    model.return_value = {"next_step": "check_existing"}
    restricted = await preview()
    assert not restricted["can_handoff"] and restricted["investigations"] == [] and restricted["gaps"] == []
