"""CA-18 authorization through real role records, tenant routing and public operations."""

import pytest
from sqlalchemy import select

from app.models.role import RoleDefinition
from app.models.user import User

pytestmark = pytest.mark.requires_db


async def test_ca18_customer_quality_engineer_uses_the_customer_audit_grant(ca_case):
    role = await ca_case.db.scalar(select(RoleDefinition).where(RoleDefinition.role_key == "customer_qe"))
    assert role is not None, "Apply the project role migrations before running this test"
    engineer = await ca_case.db.get(User, ca_case.engineer_id)
    engineer.role_id = role.id
    await ca_case.db.flush()
    plan = await ca_case.add_plan()
    finding = await ca_case.add_finding(plan, status="in_progress")
    path = f"/api/audit-findings/{finding.finding_id}"
    action = "换模放行前记录首件外径并由当班负责人复核"

    response = await ca_case.api.put(path, headers=ca_case.engineer, json={"corrective_action": action})
    assert response.is_success, response.text
    detail = await ca_case.api.get(path, headers=ca_case.viewer)
    assert detail.status_code == 200 and detail.json()["corrective_action"] == action


async def test_ca18_cannot_close_by_setting_confirmation_flag_in_transition(ca_case):
    plan = await ca_case.add_plan()
    finding = await ca_case.add_finding(
        plan, status="in_progress", root_cause="换模检查表漏列首件外径", corrective_action="更新首件检查表",
    )
    path = f"/api/audit-findings/{finding.finding_id}"
    response = await ca_case.api.post(f"{path}/transition", headers=ca_case.manager, json={
        "action": "close", "customer_confirmed": True,
        "customer_confirmation_date": "2026-11-28", "customer_confirmation_attachments": [],
    })
    reread = await ca_case.api.get(path, headers=ca_case.viewer)
    assert reread.status_code == 200, reread.text
    assert (reread.json()["status"], reread.json()["customer_confirmed"]) == ("in_progress", False)
    assert response.status_code in {400, 409, 422}, response.text


async def test_ca18_other_tenant_cannot_read_or_confirm_audit_findings(ca_tenant_records):
    (owner, plan, finding), (other, other_plan, _) = ca_tenant_records
    plan_path = f"/api/audit-plans/{plan.audit_id}"
    finding_path = f"/api/audit-findings/{finding.finding_id}"
    for case, own_plan in ((owner, plan), (other, other_plan)):
        own = await case.api.get(f"/api/audit-plans/{own_plan.audit_id}", headers=case.viewer)
        assert own.status_code == 200, own.text
        assert own.json()["audit_id"] == str(own_plan.audit_id)
    for path in (plan_path, finding_path):
        denied = await other.api.get(path, headers=other.manager)
        assert denied.status_code in {403, 404}, denied.text

    attempted = await other.api.post(f"{finding_path}/customer-confirm", headers=other.manager, json={
        "confirmation_date": "2026-11-28",
        "attachments": [{"file_name": "F01-confirm.pdf", "file_url": "/attachments/F01-confirm.pdf"}],
    })
    assert attempted.status_code in {403, 404}, attempted.text
    verified = await owner.api.get(finding_path, headers=owner.viewer)
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "in_progress"
    assert verified.json()["customer_confirmed"] is False
