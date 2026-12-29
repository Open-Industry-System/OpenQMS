"""IQC-19, through real tenant schemas, employee APIs and the local Pi process."""
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.agent_task import AgentTask
from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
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


async def test_iqc19_missing_pi_or_authority_never_delivers_a_preview(investigation_tenants, monkeypatch, model):
    (binding, owner, inspection_id), _ = investigation_tenants
    url = f"/api/iqc/inspections/{inspection_id}/investigations/preview"
    monkeypatch.setattr(settings, "AGENT_R7_IQC_INVESTIGATION_ENABLED", True)
    find_node = pi_agent.shutil.which
    with monkeypatch.context() as patch:
        patch.setattr(pi_agent.shutil, "which", lambda name: None if name == "node" else find_node(name))
        assert (await owner.api.post(url, headers=owner.engineer)).status_code == 503
    assert model.await_count == 0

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
