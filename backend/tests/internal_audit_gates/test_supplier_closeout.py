"""Supplier audit closeout through authenticated API and real audit grants."""

import pytest
from sqlalchemy import select, update

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.role import RolePermission
from app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
REMEDIATION = {
    "root_cause": "首检工序缺防错",
    "correction": "补检受影响批次",
    "corrective_action": "首检通过前锁定放行",
}
PROOF = {"effectiveness_evidence": "复核记录 VFY-18，连续三次换模均已阻止提前放行"}


async def close(case, finding, path, actor, proof=PROOF):
    params = {"action": "close"} if path == "transition" else {}
    return await case.api.post(
        f"/api/audit-findings/{finding.finding_id}/{path}", headers=actor, json=params | proof,
    )


async def complete(case, plan, actor):
    return await case.api.post(f"/api/audit-plans/{plan.audit_id}/complete", headers=actor)


@pytest.mark.parametrize("path", ["close", "transition"])
async def test_supplier_approval_required_and_evidence_retained(ia_case, path):
    case = ia_case
    plan = await case.add_plan(audit_category="supplier")
    finding = await case.add_finding(plan, status="open", **REMEDIATION)
    await case.db.execute(update(RolePermission).where(
        RolePermission.role_id == select(User.role_id).where(User.user_id == case.engineer_id).scalar_subquery(),
        RolePermission.module == Module.AUDIT,
    ).values(permission_level=PermissionLevel.CREATE))
    for actor in [case.engineer, case.rectifier, case.other_line, case.other_factory]:
        assert (await close(case, finding, path, actor)).status_code in {403, 404}
        assert (await complete(case, plan, actor)).status_code in {403, 404}
    assert (await complete(case, plan, case.manager)).status_code == 400
    assert (await close(case, finding, path, case.manager, {})).status_code == 400
    assert (await close(case, finding, path, case.manager, {"effectiveness_evidence": " "})).status_code == 400
    await case.db.refresh(finding)
    await case.db.refresh(plan)
    assert (finding.status, plan.status) == ("open", "in_progress")
    events = select(AuditLog).where(
        AuditLog.record_id.in_([finding.finding_id, plan.audit_id]), AuditLog.action == "TRANSITION",
    )
    assert not await case.db.scalar(events)
    response = await close(case, finding, path, case.manager)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "closed"
    event = (await case.db.scalars(events)).one()
    assert event.operated_by == case.manager_id and event.factory_id == plan.factory_id
    assert event.changed_fields["effectiveness_evidence"] == PROOF["effectiveness_evidence"]
    assert (await close(case, finding, path, case.manager)).status_code == 400
    url = f"/api/audit-findings/{finding.finding_id}"
    assert (await case.api.put(url, json={"root_cause": "改写"}, headers=case.manager)).status_code == 400
    assert (await case.api.post(url + "/create-capa", headers=case.manager)).status_code == 400
    assert (await complete(case, plan, case.engineer)).status_code == 403
    assert (await complete(case, plan, case.manager)).status_code == 200
    await case.db.refresh(plan)
    assert plan.status == "completed"
    late = await case.api.post("/api/audit-findings", headers=case.manager, json={
        "audit_id": str(plan.audit_id), "finding_type": "minor_nc", "description": "补录",
    })
    assert late.status_code == 400


@pytest.mark.parametrize("field", list(REMEDIATION))
async def test_supplier_closure_needs_complete_remediation(ia_case, field):
    plan = await ia_case.add_plan(audit_category="supplier")
    finding = await ia_case.add_finding(plan, status="open", **(REMEDIATION | {field: " "}))
    assert (await close(ia_case, finding, "close", ia_case.manager)).status_code == 400
    await ia_case.db.refresh(finding)
    assert finding.status == "open"


@pytest.mark.parametrize("state", ["active", "outside", "closed"])
async def test_supplier_approval_checks_linked_capa(ia_case, state):
    case = ia_case
    plan = await case.add_plan(audit_category="supplier")
    capa = await case.add_capa(
        status="D8_CLOSURE" if state != "active" else "D3_INTERIM",
        product_line_code=case.other_line_code if state == "outside" else plan.product_line_code,
    )
    finding = await case.add_finding(plan, capa_ref_id=capa.report_id, **REMEDIATION)
    expected = 200 if state == "closed" else 400
    response = await close(case, finding, "transition", case.manager)
    assert response.status_code == expected, response.text
    assert (await complete(case, plan, case.manager)).status_code == expected


@pytest.mark.parametrize("action", ["close", "complete"])
async def test_supplier_rechecks_approval_after_lock(ia_case, monkeypatch, action):
    from app.services import audit_service

    case = ia_case
    plan = await case.add_plan(audit_category="supplier")
    finding = await case.add_finding(plan, **REMEDIATION) if action == "close" else None
    original = audit_service.lock_supplier_plan

    async def revoke_approval(db, target):
        locked = await original(db, target)
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == select(User.role_id).where(User.user_id == case.manager_id).scalar_subquery(),
            RolePermission.module == Module.AUDIT,
        ).values(permission_level=PermissionLevel.EDIT))
        return locked

    monkeypatch.setattr(audit_service, "lock_supplier_plan", revoke_approval)
    if finding:
        response = await close(case, finding, "close", case.manager)
        await case.db.refresh(finding)
        assert finding.status == "in_progress"
    else:
        response = await complete(case, plan, case.manager)
    assert response.status_code == 403
    await case.db.refresh(plan)
    assert plan.status == "in_progress"
