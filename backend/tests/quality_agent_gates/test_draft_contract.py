"""AG-13–19/21 draft approval and employee handoff acceptance gates.

The metadata runtime can persist a receipt-linked analysis. Product gates for
draft modes and module adapters exercise existing public requests. The proposed
approval_mode field and adapter identifiers are provisional until wired.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import database
from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.core.tenant_transaction import TenantBinding
from app.main import app
from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_runtime_event import AgentResult
from app.models.audit import AuditLog
from app.models.capa import CapaAIAdoption, CAPAEightD, CapaRootCauseVerification
from app.models.factory import UserFactory
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierSCAR
from app.models.user import User
from app.services.agent.permissions.review import can_employee_approve
from app.services.agent.permissions.types import ApprovalFloor, CapabilitySpec
from app.services.agent_runtime import task_updates
from tests.fmea.pfmea_contract_data import pump_graph
from tests.services.agent_runtime.conftest import committed_runtime  # noqa: F401
from tests.services.agent_runtime.test_readonly_delivery import context_delivery  # noqa: F401
from tests.services.agent_runtime.test_runtime_access import direct_caps, ready_owned  # noqa: F401
from tests.services.agent_runtime.test_runtime_messages import delivery  # noqa: F401
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
TASK_URL = "/api/agent/tasks"
RUNTIME_URL = "/api/agent/runtime"
CANDIDATE = "capa.d4.candidate.propose.v1"
SCAR_DRAFT = "scar.save_draft"
PFMEA_DRAFT = "fmea.save_revision_draft"
CANDIDATE_TEXT = "L1120：复测密封圈截面直径，并检查工装是否压伤。"


@dataclass
class DraftCase:
    factory: async_sessionmaker[AsyncSession]
    binding: TenantBinding
    runtime: AsyncClient
    owner: AsyncClient
    engineer: AsyncClient
    other_engineer: AsyncClient
    manager: AsyncClient
    owner_id: UUID
    engineer_id: UUID
    manager_id: UUID
    task_id: UUID
    report_id: UUID
    plugin_id: UUID
    line: str
    factory_id: UUID

    def session(self):
        return self.factory(binding=self.binding)

    def request(self, **overrides):
        return {
            "report_id": str(self.report_id),
            "installation_id": str(self.plugin_id),
            "request_key": uuid4().hex,
            "initial_text": "核对 L1120 密封圈截面尺寸",
            **overrides,
        }


@pytest_asyncio.fixture
async def draft_case(context_delivery, monkeypatch):  # noqa: F811
    owned = context_delivery
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    monkeypatch.setattr(database, "tenant_async_session", owned.factory)
    assert not app.dependency_overrides

    async with owned.factory(binding=owned.binding) as db:
        report = await db.get(CAPAEightD, owned.report_id)
        report.status = "D4_ROOT_CAUSE"
        line = report.product_line_code
        owner = await db.get(User, owned.user_id)
        start_permission = await db.scalar(select(RolePermission).where(
            RolePermission.role_id == owner.role_id, RolePermission.module == Module.AGENT_TASK,
        ))
        if start_permission is None:
            db.add(RolePermission(role_id=owner.role_id, module=Module.AGENT_TASK,
                                  permission_level=PermissionLevel.CREATE))
        else:
            start_permission.permission_level = PermissionLevel.CREATE
        role = RoleDefinition(role_key="qa-draft-engineer", name_zh="试验工程师", name_en="Draft engineer")
        db.add(role)
        await db.flush()
        db.add_all(
            RolePermission(role_id=role.id, module=module, permission_level=PermissionLevel.EDIT)
            for module in (Module.CAPA, Module.SCAR, Module.FMEA)
        )
        reviewer = RoleDefinition(role_key="qa-draft-manager", name_zh="试验经理", name_en="Draft manager")
        db.add(reviewer)
        await db.flush()
        db.add_all(
            RolePermission(role_id=reviewer.id, module=module, permission_level=PermissionLevel.APPROVE)
            for module in (Module.CAPA, Module.SCAR, Module.FMEA)
        )
        staff = []
        for username, role_id, legacy_role in (
            ("draft-engineer", role.id, "field_qe"),
            ("draft-peer", role.id, "field_qe"),
            ("draft-manager", reviewer.id, "manager"),
        ):
            user = User(username=username, password_hash="fixture", role_id=role_id,
                        legacy_role=legacy_role, factory_id=owned.factory_id)
            db.add(user)
            await db.flush()
            await seed_employee_session(db, user)
            db.add_all([
                UserFactory(user_id=user.user_id, factory_id=owned.factory_id),
                UserProductLine(user_id=user.user_id, product_line_code=line),
            ])
            staff.append(user.user_id)
        await db.commit()

    def token_for(actor):
        return employee_token({"sub": str(actor), "tenant_id": str(owned.binding.tenant_id)})

    def client(token):
        return AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://quality-agent-tests",
            headers={"Authorization": f"Bearer {token}"},
        )

    async with (
        client(owned.token) as runtime,
        client(token_for(owned.user_id)) as owner,
        client(token_for(staff[0])) as engineer,
        client(token_for(staff[1])) as other_engineer,
        client(token_for(staff[2])) as manager,
    ):
        yield DraftCase(
            owned.factory, owned.binding, runtime, owner, engineer, other_engineer, manager,
            owned.user_id, staff[0], staff[2], owned.task_id, owned.report_id, owned.plugin_id, line, owned.factory_id,
        )


async def _result_request(case):
    context = await case.runtime.get(
        RUNTIME_URL + "/capa/context", params={"report_id": str(case.report_id), "view": "report"},
    )
    assert context.status_code == 200, context.text
    return {
        "idempotency_key": "L1120-analysis",
        "receipt_ids": [context.json()["receipt_id"]],
        "payload": {
            "support": ["存在来料尺寸异常，仍需对照测量"],
            "missing_information": ["待补齐工装压伤检查"],
            "conditional_recommendations": [CANDIDATE_TEXT],
        },
    }


async def _capa_snapshot(case):
    async with case.session() as db:
        row = await db.get(CAPAEightD, case.report_id)
        adopted = await db.scalar(select(func.count()).select_from(CapaAIAdoption).where(
            CapaAIAdoption.capa_id == case.report_id,
        ))
        return row.status, row.d4_root_cause, row.d5_correction, adopted


async def _output_counts(case):
    async with case.session() as db:
        results = await db.scalar(select(func.count()).select_from(AgentResult).where(AgentResult.task_id == case.task_id))
        audits = await db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "SAVE_AGENT_RESULT"))
        return results, audits


async def test_ag14_human_review_requires_the_correct_employee_and_target():
    spec = CapabilitySpec(
        CANDIDATE, Module.CAPA, "command", PermissionLevel.EDIT, ApprovalFloor.HUMAN, "none",
    )
    requester, reviewer = uuid4(), uuid4()
    capa_review = {Module.CAPA: PermissionLevel.APPROVE}
    assert can_employee_approve(spec, requester, reviewer, capa_review, True, True, True, True)
    assert not can_employee_approve(spec, requester, reviewer, capa_review, True, False, True, True)
    assert not can_employee_approve(spec, requester, requester, capa_review, True, True, True, True)
    assert not can_employee_approve(
        spec, requester, reviewer, {Module.SCAR: PermissionLevel.APPROVE}, True, True, True, True,
    )


async def test_ag14_employee_may_confirm_low_risk_own_draft_when_module_explicitly_allows():
    permit = CapabilitySpec(
        CANDIDATE, Module.CAPA, "command", PermissionLevel.EDIT, ApprovalFloor.HUMAN, "none",
        approver_level=PermissionLevel.EDIT, self_approval_allowed=True,
    )
    author = uuid4()
    assert can_employee_approve(
        permit, author, author, {Module.CAPA: PermissionLevel.EDIT}, True, True, True, True,
        requester_id=author,
    ), "普通草稿应可由有编辑权限且模块显式允许的发起者确认"


@pytest.mark.parametrize(
    ("mode", "expected"), [("auto", "auto"), (None, "manual"), ("manual", "manual"), ("full", "full")],
    ids=["ag13-classifier", "ag14-default-manual", "ag14-explicit-manual", "ag15-all-authorized-drafts"],
)
async def test_draft_mode_is_stored_on_its_own_task(draft_case, mode, expected):
    payload = draft_case.request(**({} if mode is None else {"approval_mode": mode}))
    created = await draft_case.owner.post(TASK_URL, json=payload)
    assert created.status_code == 201, f"任务应接受 {expected} 草稿模式: {created.status_code} {created.text}"
    task = created.json()
    loaded = await draft_case.owner.get(f"{TASK_URL}/{task['task_id']}")
    assert loaded.status_code == 200, loaded.text
    assert loaded.json().get("approval_mode") == expected, "任务应回读保存后的草稿审批模式"
    assert loaded.json()["target_capa_id"] == str(draft_case.report_id)


async def test_ag15_current_runtime_has_no_business_approval_rights(draft_case):
    cap = await draft_case.runtime.get(RUNTIME_URL + "/capabilities")
    assert cap.status_code == 200 and any(item["allowed"] for item in cap.json()["capabilities"])
    assert not any(item["id"] == CANDIDATE and item["allowed"] for item in cap.json()["capabilities"])
    before = await _capa_snapshot(draft_case)
    response = await draft_case.runtime.post(f"/api/capa/{draft_case.report_id}/adopt-recommendation", json={
        "d_step": "d4", "adopted_text": CANDIDATE_TEXT, "source": "rule",
    })
    assert response.status_code in {400, 401, 403}, response.text
    assert await _capa_snapshot(draft_case) == before


async def test_ag16_replaying_task_creation_cannot_change_pending_mode(draft_case):
    payload = draft_case.request(approval_mode="manual")
    created = await draft_case.owner.post(TASK_URL, json=payload)
    assert created.status_code == 201, f"需有按任务持久化的人工批准模式: {created.text}"
    response = await draft_case.owner.post(TASK_URL, json={**payload, "approval_mode": "full"})
    assert response.status_code == 409, response.text
    task_id = created.json()["task_id"]
    loaded = await draft_case.owner.get(f"{TASK_URL}/{task_id}")
    assert loaded.status_code == 200 and loaded.json()["approval_mode"] == "manual"
    assert loaded.json()["target_capa_id"] == str(draft_case.report_id)


async def test_ag16_mode_changes_preserve_pending_draft_and_only_employee_can_save(draft_case):
    case = draft_case
    other_candidate = "复测密封圈外径，记录装配后形貌。"
    result_body = await _result_request(case)
    result_body["payload"]["conditional_recommendations"].append(other_candidate)
    response = await case.runtime.post(RUNTIME_URL + "/results", json=result_body)
    assert response.status_code == 200, response.text
    result_id = response.json()["result_id"]
    task_url = f"{TASK_URL}/{case.task_id}"
    drafts_url = f"{task_url}/draft-requests"
    checkpoint = await case.runtime.post(RUNTIME_URL + "/checkpoints", json={
        "idempotency_key": "before-employee-draft", "receipt_ids": result_body["receipt_ids"],
    })
    assert checkpoint.status_code == 200, checkpoint.text
    initial = await case.owner.get(task_url)
    assert initial.json().get("approval_mode") == "manual"
    first_body = {"result_id": result_id, "recommendation_index": 0, "idempotency_key": uuid4().hex}
    denied = await case.runtime.post(drafts_url, json=first_body)
    assert denied.status_code in {400, 401, 403}, denied.text
    first = await case.owner.post(drafts_url, json=first_body)
    assert first.status_code == 201, first.text
    first_id = first.json()["request_id"]
    assert (first.json()["approval_mode"], first.json()["status"]) == ("manual", "pending")

    revision = await case.owner.put(f"{task_url}/approval-mode", json={"approval_mode": "full"})
    assert revision.status_code == 200 and revision.json()["approval_mode"] == "full"
    replay = await case.owner.post(drafts_url, json=first_body)
    assert replay.status_code == 201 and replay.json() == first.json()
    second = await case.owner.post(drafts_url, json={
        **first_body, "recommendation_index": 1, "idempotency_key": uuid4().hex,
    })
    assert second.status_code == 201, second.text
    assert (second.json()["approval_mode"], second.json()["status"]) == ("full", "pending")

    decision_url = f"{drafts_url}/{first_id}/decision"
    assert (await case.other_engineer.post(decision_url, json={"decision": "save"})).status_code == 404
    assert (await case.runtime.post(decision_url, json={"decision": "save"})).status_code in {400, 401, 403}
    before = await _capa_snapshot(case)
    async with case.session() as db:
        assert await db.scalar(select(func.count()).select_from(CapaRootCauseVerification).where(
            CapaRootCauseVerification.root_cause_text == CANDIDATE_TEXT,
        )) == 0
        owner = await db.get(User, case.owner_id)
        capa_permission = await db.scalar(select(RolePermission).where(
            RolePermission.role_id == owner.role_id, RolePermission.module == Module.CAPA,
        ))
        prior_level = capa_permission.permission_level
        permission_id = capa_permission.id
        capa_permission.permission_level = PermissionLevel.VIEW
        await db.commit()
    assert (await case.owner.post(decision_url, json={"decision": "save"})).status_code == 403
    async with case.session() as db:
        capa_permission = await db.get(RolePermission, permission_id)
        capa_permission.permission_level = prior_level
        await db.commit()
    report_url = f"/api/capa/{case.report_id}"
    prior_material = (await case.owner.get(report_url)).json()["material_version"]
    confirmed = await case.owner.post(decision_url, json={"decision": "save"})
    assert confirmed.status_code == 200, confirmed.text
    assert (confirmed.json()["approval_mode"], confirmed.json()["status"]) == ("manual", "saved")
    confirmed_material = (await case.owner.get(report_url)).json()["material_version"]
    assert confirmed_material != prior_material
    assert (await case.owner.post(decision_url, json={"decision": "save"})).json() == confirmed.json()
    assert (await case.owner.get(report_url)).json()["material_version"] == confirmed_material
    preview = await case.owner.get(f"{task_url}/checkpoints/{checkpoint.json()['checkpoint_id']}")
    assert preview.status_code == 200, preview.text
    assert preview.json()["business_compensation"] == [{
        "request_id": first_id, "verification_id": confirmed.json()["verification_id"], "state": "employee_review",
    }]
    stale_request = await case.owner.post(
        f"{drafts_url}/{second.json()['request_id']}/decision", json={"decision": "save"},
    )
    assert stale_request.status_code == 409, stale_request.text
    assert await _capa_snapshot(case) == before
    async with case.session() as db:
        verification = await db.get(CapaRootCauseVerification, UUID(confirmed.json()["verification_id"]))
        assert (verification.capa_id, verification.root_cause_text) == (case.report_id, CANDIDATE_TEXT)
        assert verification.conclusion == "pending" and not verification.is_verified
        audits = (await db.scalars(select(AuditLog).where(
            AuditLog.record_id == UUID(first_id), AuditLog.action == "SAVE_AGENT_D4_DRAFT",
        ))).all()
        assert len(audits) == 1 and audits[0].operated_by == case.owner_id


async def _supplier(case):
    async with case.session() as db:
        supplier = Supplier(
            supplier_no="SUP-L1120", name="L1120 密封圈供方", short_name="密封圈供方",
            contact_name="供方质量负责人", contact_email="quality@example.test",
            factory_id=case.factory_id, product_scope=case.line, status="approved",
            created_by=case.engineer_id,
        )
        db.add(supplier)
        await db.commit()
        return supplier.supplier_id


async def _pfmea(case, *, wizard_complete=False):
    graph = pump_graph() if wizard_complete else {"nodes": [], "edges": [], "wizardScope": {"wizard_completed": False}}
    async with case.session() as db:
        document = FMEADocument(
            document_no="PFMEA-PV42", title="PV42 密封装配", fmea_type="PFMEA", status="draft",
            version=5, factory_id=case.factory_id, product_line_code=case.line, created_by=case.engineer_id,
            graph_data=graph,
        )
        db.add(document)
        await db.commit()
        return document.fmea_id


@pytest.mark.parametrize("capability", [SCAR_DRAFT, PFMEA_DRAFT], ids=["scar", "pfmea"])
async def test_ag17_cross_module_draft_adapter_accepts_independent_object_grant(draft_case, capability):
    case = draft_case
    if capability == SCAR_DRAFT:
        target = await _supplier(case)
    else:
        target = await _pfmea(case)
    async with case.session() as db:
        plugin = await db.get(AgentPluginInstallation, case.plugin_id)
        plugin.manifest = {**plugin.manifest, "optional_capabilities": [capability]}
        await db.commit()
    url = f"/api/admin/agent-plugins/{case.plugin_id}/grants"
    before = await case.owner.get(url)
    assert before.status_code == 200, before.text
    assert all(item["capability_id"] != capability for item in before.json()["items"])
    granted = await case.owner.post(url, json={
        "capability_id": capability, "factory_ids": [str(case.factory_id)],
        "product_line_codes": [case.line], "object_ids": [str(target)], "enabled": True,
    })
    assert granted.status_code == 201, f"{capability} 尚无可单独授权的草稿适配器: {granted.status_code} {granted.text}"
    assert granted.json()["object_ids"] == [str(target)]
    assert granted.json()["product_line_codes"] == [case.line]


async def test_ag18_employee_pfmea_rejects_stale_material_and_preserves_current_version(draft_case):
    case = draft_case
    fmea_id = await _pfmea(case)
    url = f"/api/fmea/{fmea_id}"
    read = await case.engineer.get(url)
    assert read.status_code == 200, read.text
    base = read.json()
    existing_title = "PV42 密封装配 · 人工补充测量位置"
    current = await case.other_engineer.put(url, json={"title": existing_title, "lock_version": base["lock_version"]})
    assert current.status_code == 200, current.text
    assert current.json()["lock_version"] > base["lock_version"]
    stale = await case.engineer.put(url, json={
        "title": "旧版建议：仅查工装", "lock_version": base["lock_version"],
    })
    assert stale.status_code == 409, stale.text
    fresh = (await case.engineer.get(url)).json()
    assert fresh["version"] == base["version"] == 5
    assert fresh["title"] == existing_title and fresh["lock_version"] == current.json()["lock_version"]


async def test_ag19_analysis_save_keeps_business_unchanged_until_employee_action(draft_case):
    case = draft_case
    before = await _capa_snapshot(case)
    result_request = await _result_request(case)
    result = await case.runtime.post(RUNTIME_URL + "/results", json=result_request)
    assert result.status_code == 200, result.text
    assert result.json()["payload"]["conditional_recommendations"] == [CANDIDATE_TEXT]
    assert await _capa_snapshot(case) == before

    report_url = f"/api/capa/{case.report_id}"
    unbound = await case.engineer.post(f"{report_url}/adopt-recommendation", json={
        "d_step": "d4", "adopted_text": CANDIDATE_TEXT, "source": "rule",
        "item_ref": {"task_result_id": result.json()["result_id"]},
    })
    assert unbound.status_code == 409, unbound.text
    assert unbound.json()["detail"] == "LEGACY_CANDIDATE_REGENERATE_REQUIRED"
    assert await _capa_snapshot(case) == before

    report = await case.engineer.get(report_url)
    assert report.status_code == 200, report.text
    employee_root = "工程师复核留样后确认装配偏差"
    saved = await case.engineer.put(report_url, json={
        "d4_root_cause": employee_root,
        "expected_entry_epoch": report.json()["entry_epoch"],
        "expected_material_version": report.json()["material_version"],
    })
    assert saved.status_code == 200, saved.text
    assert await _capa_snapshot(case) == (before[0], employee_root, before[2], before[3])

    async with case.session() as db:
        entry = await db.scalar(select(AuditLog).where(
            AuditLog.table_name == "capa_eightd", AuditLog.record_id == case.report_id,
            AuditLog.action == "UPDATE", AuditLog.operated_by == case.engineer_id,
        ))
        assert entry is not None


async def test_ag19_pfmea_final_submission_and_approval_require_employee_roles(draft_case):
    case = draft_case
    fmea_id = await _pfmea(case, wizard_complete=True)
    url = f"/api/fmea/{fmea_id}"
    submitted = {"target_status": "in_review"}
    approved = {"target_status": "approved"}

    refused = await case.runtime.post(f"{url}/transition", json=submitted)
    assert refused.status_code in {400, 401, 403}, refused.text
    assert (await case.engineer.get(url)).json()["status"] == "draft"
    sent = await case.engineer.post(f"{url}/transition", json=submitted)
    assert sent.status_code == 200 and sent.json()["status"] == "in_review", sent.text

    refusal = await case.engineer.post(f"{url}/transition", json=approved)
    assert refusal.status_code == 403, refusal.text
    assert (await case.manager.get(url)).json()["status"] == "in_review"
    final = await case.manager.post(f"{url}/transition", json=approved)
    assert final.status_code == 200 and final.json()["status"] == "approved", final.text
    assert final.json()["approved_by"] == str(case.manager_id)
    async with case.session() as db:
        entries = list((await db.scalars(select(AuditLog).where(
            AuditLog.record_id == fmea_id, AuditLog.action == "TRANSITION",
        ))).all())
        assert {(entry.operated_by, entry.changed_fields["new_status"]) for entry in entries} == {
            (case.engineer_id, "in_review"), (case.manager_id, "approved"),
        }


async def test_ag19_scar_draft_is_saved_without_being_issued(draft_case):
    case = draft_case
    supplier_id = await _supplier(case)
    request = {
        "supplier_id": str(supplier_id), "source_type": "manual", "product_line_code": case.line,
        "description": "L1120 截面尺寸异常", "requested_action": "请核对当批测量设备",
    }
    response = await case.engineer.post("/api/scars", json=request)
    async with case.session() as db:
        scar = await db.scalar(select(SupplierSCAR).where(SupplierSCAR.supplier_id == supplier_id))
        assert scar is not None, f"应持久化未发出草稿，HTTP {response.status_code}，未找到业务记录"
        observed = scar.status, scar.issued_by is not None, scar.issued_date is not None
        assert observed == ("draft", False, False), (
            f"HTTP {response.status_code}，落库状态和发出标记为 {observed}，应仅保存草稿"
        )
        assert response.status_code in {200, 201}, response.text
        assert response.json()["scar_id"] == str(scar.scar_id)


async def test_ag19_formal_scar_issue_requires_approver_and_keeps_one_version(draft_case):
    case = draft_case
    supplier_id = await _supplier(case)
    now = datetime.now(UTC)
    async with case.session() as db:
        inspection = IqcInspection(
            inspection_no="IQC-GATE-L1120", supplier_id=supplier_id, factory_id=case.factory_id,
            product_line_code=case.line, part_no="PV42", lot_no="L1120",
            inspection_result="rejected", status="judged", judged_by=case.engineer_id, judged_at=now,
        )
        db.add(inspection)
        await db.commit()
        inspection_id = inspection.inspection_id
    response = await case.engineer.post("/api/scars", json={
        "supplier_id": str(supplier_id), "source_type": "iqc", "source_id": str(inspection_id),
        "product_line_code": case.line, "description": "批次 L1120 超差", "requested_action": "隔离并复测",
        "manufacturing_site": "苏州制程 A", "part_revision": "A", "lot_numbers": ["L1120"],
    })
    assert response.status_code == 200, response.text
    scar_id = response.json()["scar_id"]
    path = f"/api/scars/{scar_id}"
    assert (await case.engineer.post(f"{path}/transition", json={"action": "start"})).status_code == 400
    issue = {
        "action": "issue", "recipient": {"supplier_id": str(supplier_id), "email": "quality@example.test", "active": True},
        "owner_id": str(case.engineer_id), "channel": "manual", "delivery_reference": "HANDOVER-QA-0042",
        "handed_over_at": now.isoformat(),
        "deadlines": {stage: (now + timedelta(days=day)).isoformat() for day, stage in
                      enumerate(("containment", "corrective_plan", "effectiveness"), start=1)},
    }
    assert (await case.engineer.post(f"{path}/transition", json=issue)).status_code == 403
    assert (await case.manager.post(f"{path}/transition", json={**issue, "delivery_reference": None})).status_code == 400
    headers = {"Idempotency-Key": "formal-issue-v1"}
    approved = await case.manager.post(f"{path}/transition", json=issue, headers=headers)
    assert approved.status_code == 200, approved.text
    replay = await case.manager.post(f"{path}/transition", json=issue, headers=headers)
    assert replay.status_code == 200 and replay.json() == approved.json()
    result = approved.json()
    assert result["status"] == "open" and result["issued_by"] == str(case.manager_id)
    issued, = result["issued_versions"]
    delivery, = result["deliveries"]
    assert (issued["version"], issued["scope"]["lot_numbers"], issued["issued_by"]) == (1, ["L1120"], str(case.manager_id))
    assert (delivery["version"], delivery["reference"], delivery["recorded_by"]) == (1, "HANDOVER-QA-0042", str(case.manager_id))
    assert (await case.engineer.put(path, json={"description": "尝试改写已发内容"})).status_code == 400
    async with case.session() as db:
        decisions = (await db.scalars(select(AuditLog).where(
            AuditLog.record_id == UUID(scar_id), AuditLog.action == "ISSUE",
        ))).all()
        assert len(decisions) == 1 and decisions[0].operated_by == case.manager_id


async def test_ag21_reconnect_replay_has_one_task_result_and_one_audit(draft_case):
    case = draft_case
    payload = await _result_request(case)
    before = await _capa_snapshot(case)
    # Ignore the first response body as when a client only recovers after commit.
    lost = await case.runtime.post(RUNTIME_URL + "/results", json=payload)
    assert lost.status_code == 200, lost.text
    retries = await asyncio.gather(*(case.runtime.post(RUNTIME_URL + "/results", json=payload) for _ in range(2)))
    assert all(retry.status_code == 200 for retry in retries)
    assert len({retry.json()["result_id"] for retry in retries}) == 1
    assert await _output_counts(case) == (1, 1)
    assert await _capa_snapshot(case) == before
    different = await case.runtime.post(RUNTIME_URL + "/results", json={
        **payload, "payload": {**payload["payload"], "support": ["另一条说明"]},
    })
    assert different.status_code == 409
    assert await _output_counts(case) == (1, 1)


async def test_ag21_failed_result_write_rolls_back_then_retry_records_once(draft_case, monkeypatch):
    case = draft_case
    payload = await _result_request(case)
    before = await _capa_snapshot(case)
    original = task_updates.append_update

    async def fail_result_append(*args, **kwargs):
        if kwargs.get("kind") == "result":
            raise RuntimeError("failed to record output timeline")
        return await original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(task_updates, "append_update", fail_result_append)
        failed = await case.runtime.post(RUNTIME_URL + "/results", json=payload)
        assert failed.status_code == 500
    assert await _output_counts(case) == (0, 0)
    retried = await case.runtime.post(RUNTIME_URL + "/results", json=payload)
    assert retried.status_code == 200, retried.text
    assert await _output_counts(case) == (1, 1)
    assert await _capa_snapshot(case) == before
