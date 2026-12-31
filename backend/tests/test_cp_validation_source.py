"""Live PFMEA provenance checks for control plan writes, validation and history."""
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update

from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.cp_validation import CPValidationFinding, CPValidationOccurrence, CPValidationRun
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.role import RolePermission
from app.services import control_plan_service
from app.services.cp_validation import CPValidationEngine

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]
PLANS = "/api/control-plans"


@pytest.fixture
async def sources(db, admin_user, default_factory, monkeypatch):
    monkeypatch.setattr(control_plan_service, "_run_validation_background", AsyncMock())
    other = Factory(code="SOURCE-B", name="Other")
    db.add(other)
    await db.flush()
    db.add_all([ProductLine(code="SOURCE-2", name="Other line", factory_id=default_factory.id),
                ProductLine(code="SOURCE-3", name="Other factory", factory_id=other.id)])
    await db.flush()
    docs = []
    for kind, factory, line in [
        ("PFMEA", default_factory, "DC-DC-100"), ("PFMEA", default_factory, "DC-DC-100"),
        ("DFMEA", default_factory, "DC-DC-100"), ("PFMEA", default_factory, "SOURCE-2"),
        ("PFMEA", other, "SOURCE-3"),
    ]:
        doc = FMEADocument(
            document_no=f"REF-{uuid.uuid4().hex}", title=line, fmea_type=kind,
            product_line_code=line, factory_id=factory.id, created_by=admin_user.user_id,
            graph_data={"nodes": [{"id": "op", "type": "ProcessStep", "name": "Source process"}], "edges": []},
        )
        db.add(doc)
        docs.append(doc)
    await db.flush()
    return docs


async def _create(client, ref):
    return await client.post(PLANS, json={
        "title": "Plan", "document_no": f"CP-{uuid.uuid4().hex}", "fmea_ref_id": str(ref),
    })


async def _validated_plan(db, client, source):
    created = await _create(client, source.fmea_id)
    assert created.status_code == 201, created.text
    cp = await db.get(ControlPlan, uuid.UUID(created.json()["cp_id"]))
    db.add(ControlPlanItem(cp_id=cp.cp_id, factory_id=cp.factory_id, step_no="10",
                           process_name="Plan process", source_fmea_node_id="op"))
    await db.flush()
    path = f"{PLANS}/{cp.cp_id}"
    run = await client.post(f"{path}/validate")
    assert run.status_code == 200, run.text
    listing = await client.get(f"{path}/validation-results")
    assert listing.status_code == 200, listing.text
    item = next(row for row in listing.json()["items"] if row["rule_id"] == "R003")
    assert "Source process" in item["description"]
    return cp, path, f"/api/validation-results/{item['finding_id']}"


@pytest.mark.parametrize("index", [2, 3, 4])
async def test_source_requires_same_line_factory_and_pfmea(db, admin_client, sources, index):
    bad = sources[index].fmea_id
    denied = await _create(admin_client, bad)
    assert denied.status_code in (400, 403, 404), denied.text
    assert not await db.scalar(select(ControlPlan.cp_id).where(ControlPlan.fmea_ref_id == bad))
    cp, path, _ = await _validated_plan(db, admin_client, sources[0])
    assert (await admin_client.put(path, json={"fmea_ref_id": str(bad)})).status_code in (400, 403, 404)
    await db.refresh(cp)
    assert cp.fmea_ref_id == sources[0].fmea_id


async def test_revocation_blocks_source_writes_validation_and_saved_text(db, admin_client, admin_user, sources):
    cp, path, action = await _validated_plan(db, admin_client, sources[0])
    assert (await admin_client.post(f"{action}/reject")).status_code == 200
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == admin_user.role_id, RolePermission.module == "fmea",
    ).values(permission_level=0))
    assert (await _create(admin_client, sources[0].fmea_id)).status_code in (400, 403, 404)
    assert (await admin_client.put(path, json={"fmea_ref_id": str(sources[1].fmea_id)})).status_code in (400, 403, 404)
    assert (await admin_client.post(f"{path}/validate")).status_code in (403, 404)
    for suffix in ("validation-results", "validation-summary", "validation-runs"):
        assert (await admin_client.get(f"{path}/{suffix}")).status_code in (403, 404)
    batch = await admin_client.post(f"{PLANS}/validation-summaries", json={"cp_ids": [str(cp.cp_id)]})
    assert batch.json()["summaries"] == {}
    for verb in ("resolve", "reject", "reopen"):
        assert (await admin_client.post(f"{action}/{verb}")).status_code in (403, 404)
    with pytest.raises(ValueError):
        await CPValidationEngine().validate(db, cp.cp_id, admin_user.user_id, trigger="auto_on_save")
    assert await db.scalar(select(func.count()).select_from(CPValidationRun).where(CPValidationRun.cp_id == cp.cp_id)) == 1
    assert await db.scalar(select(CPValidationFinding.status).where(
        CPValidationFinding.cp_id == cp.cp_id, CPValidationFinding.rule_id == "R003",
    )) == "rejected"


@pytest.mark.parametrize("change", ["legacy", "unlink", "replace", "invalid"])
async def test_prior_source_must_be_provable_before_return_or_mutation(db, admin_client, sources, change):
    cp, path, action = await _validated_plan(db, admin_client, sources[0])
    if change == "legacy":
        await db.execute(update(CPValidationOccurrence).where(
            CPValidationOccurrence.cp_id == cp.cp_id,
        ).values(suggestion_data=None))
    elif change == "replace":
        result = await admin_client.put(path, json={"fmea_ref_id": str(sources[1].fmea_id)})
        assert result.status_code == 200, result.text
    else:
        cp.fmea_ref_id = sources[3].fmea_id if change == "invalid" else None
        await db.flush()
    listing = await admin_client.get(f"{path}/validation-results")
    assert listing.status_code in (200, 403, 404) and "Source process" not in listing.text
    assert (await admin_client.post(f"{action}/resolve")).status_code in (403, 404)
    assert await db.scalar(select(CPValidationFinding.status).where(
        CPValidationFinding.cp_id == cp.cp_id, CPValidationFinding.rule_id == "R003",
    )) == "open"
    if change == "invalid":
        assert (await admin_client.post(f"{path}/validate")).status_code in (403, 404)
    else:
        assert (await admin_client.post(f"{path}/validate")).status_code == 200


async def test_create_with_view_permission_then_validate_as_editor(db, admin_client, admin_user, sources):
    for module, level in (("planning", 2), ("fmea", 1)):
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == module,
        ).values(permission_level=level))
    created = await _create(admin_client, sources[0].fmea_id)
    assert created.status_code == 201, created.text
    path = f"{PLANS}/{created.json()['cp_id']}"
    assert (await admin_client.post(f"{path}/validate")).status_code == 403
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == admin_user.role_id, RolePermission.module == "planning",
    ).values(permission_level=3))
    assert (await admin_client.post(f"{path}/validate")).status_code == 200


async def test_revoke_during_disposition_does_not_release_or_modify(db, admin_client, admin_user, sources, monkeypatch):
    from app.api import cp_validation

    cp, _, action = await _validated_plan(db, admin_client, sources[0])
    original = cp_validation._get_latest_occurrence

    async def revoke_on_read(*args):
        occurrence = await original(*args)
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == admin_user.role_id, RolePermission.module == "fmea",
        ).values(permission_level=0))
        return occurrence

    monkeypatch.setattr(cp_validation, "_get_latest_occurrence", revoke_on_read)
    result = await admin_client.post(f"{action}/resolve")
    assert result.status_code == 404 and "Source process" not in result.text
    assert await db.scalar(select(CPValidationFinding.status).where(
        CPValidationFinding.cp_id == cp.cp_id, CPValidationFinding.rule_id == "R003",
    )) == "open"
