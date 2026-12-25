"""PPAP-09 through PPAP-14: review, submission, decisions and APQP handoff."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierPPAPSubmission
from app.models.user import User
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PPAP = "/api/ppap"
APQP = "/api/apqp-projects"
CUSTOMER = "泵体客户 A"
PSW = "/controlled/ppap/PV-42/B/v1/psw.pdf"
DIMENSIONS = "/controlled/ppap/PV-42/B/v1/dimensions.pdf"
REVIEW_DENIAL = {400, 403, 409, 422}
CUSTOMER_PENDING = {"not_submitted", "pending_submission", "pending_customer_decision", "pending"}


@pytest.fixture
async def lifecycle_accounts(db, default_factory):
    suffix = uuid4().hex[:8]
    line = ProductLine(code=f"PV42-{suffix}", name="泵阀线", factory_id=default_factory.id)
    db.add(line)
    accounts = {}
    for label, name, permission in (
        ("engineer", "林艳", PermissionLevel.EDIT),
        ("manager", "周敏", PermissionLevel.APPROVE),
        ("viewer", "陈岚", PermissionLevel.VIEW),
    ):
        key = f"ppap-{label}-{suffix}"
        role = RoleDefinition(role_key=key, name_zh=name, name_en=label)
        db.add(role)
        await db.flush()
        account = User(
            username=key,
            display_name=name,
            password_hash="fixture",
            role_id=role.id,
            legacy_role=label,
            factory_id=default_factory.id,
        )
        db.add(account)
        for module in (Module.PPAP, Module.PLANNING):
            db.add(RolePermission(role_id=role.id, module=module, permission_level=permission))
        await db.flush()
        await seed_employee_session(db, account)
        db.add(UserProductLine(user_id=account.user_id, product_line_code=line.code))
        accounts[label] = account
    supplier = Supplier(
        supplier_no=f"SEAL-{suffix}",
        name="密封圈供应商 A",
        short_name="密封圈 A",
        factory_id=default_factory.id,
        created_by=accounts["engineer"].user_id,
    )
    db.add(supplier)
    await db.flush()
    return line, accounts, supplier


@pytest.fixture
async def ppap_request(db, lifecycle_accounts, monkeypatch):
    _, accounts, _ = lifecycle_accounts
    connection = await db.connection()

    async def request_db():
        # Each API request owns a savepoint and may commit or roll back it.
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ppap-test") as client:
        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(accounts[actor].user_id)})
            return await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def body(response):
    assert response.status_code == 200, response.text
    return response.json()


def path_for(document):
    return f"{PPAP}/{document['submission_id']}"


def element_for(document, name):
    return next(element for element in document["elements"] if name in element["element_name"])


async def update_element(request, actor, document, element, **changes):
    return await request(
        actor, "PUT", f"{path_for(document)}/elements/{element['element_id']}", json=changes
    )


async def change_status(request, actor, document, action, **changes):
    return await request(actor, "POST", f"{path_for(document)}/transition", json={"action": action, **changes})


async def transition_audit(db, document):
    return list(await db.scalars(
        select(AuditLog)
        .where(
            AuditLog.table_name == "supplier_ppap_submissions",
            AuditLog.record_id == UUID(document["submission_id"]),
            AuditLog.action == "TRANSITION",
        )
        .order_by(AuditLog.operated_at, AuditLog.log_id)
    ))


def customer_decision(document):
    return document.get("customer_decision") or {}


@pytest.fixture
async def draft_ppap(ppap_request, lifecycle_accounts):
    line, _, supplier = lifecycle_accounts
    return body(await ppap_request("engineer", "POST", PPAP, json={
        "supplier_id": str(supplier.supplier_id),
        "product_line_code": line.code,
        "part_no": "PV-42",
        "part_name": "PV-42 泵体",
        "customer_name": CUSTOMER,
        "submission_level": 1,
        "submission_direction": "outbound",
        "drawing_revision": "B",
        "manufacturing_site": "苏州工厂泵阀线",
        "manufacturing_scope": {"process": "OP20", "tool": "T-20", "cavities": ["C1", "C2"]},
        "submission_reason": "首次提交",
    }))


@pytest.fixture
async def reviewable_ppap(ppap_request, draft_ppap):
    preserved = {
        "零件提交保证书": PSW,
        "尺寸结果": DIMENSIONS,
    }
    for name, reference in preserved.items():
        document = element_for(draft_ppap, name)
        body(await update_element(
            ppap_request, "engineer", draft_ppap, document, status="in_review", file_url=reference,
        ))
    return body(await change_status(ppap_request, "engineer", draft_ppap, "submit"))


@pytest.fixture
async def checked_ppap(ppap_request, reviewable_ppap):
    for name in ("零件提交保证书", "尺寸结果"):
        body(await update_element(
            ppap_request, "manager", reviewable_ppap, element_for(reviewable_ppap, name), status="approved",
        ))
    return body(await ppap_request("viewer", "GET", path_for(reviewable_ppap)))


async def test_ppap09_draft_cannot_be_approved_without_review(ppap_request, draft_ppap, db):
    response = await change_status(ppap_request, "manager", draft_ppap, "approve")
    assert response.status_code in REVIEW_DENIAL
    assert body(await ppap_request("viewer", "GET", path_for(draft_ppap)))["status"] == "draft"
    assert await transition_audit(db, draft_ppap) == []


async def test_ppap09_pending_psw_blocks_internal_approval(ppap_request, reviewable_ppap, db):
    response = await change_status(ppap_request, "manager", reviewable_ppap, "approve")
    assert response.status_code in REVIEW_DENIAL
    assert body(await ppap_request("viewer", "GET", path_for(reviewable_ppap)))["status"] == "under_review"
    assert len(await transition_audit(db, reviewable_ppap)) == 1


async def test_ppap09_approving_checkbox_does_not_replace_missing_psw(ppap_request, reviewable_ppap, db):
    psw = element_for(reviewable_ppap, "零件提交保证书")
    update = await update_element(
        ppap_request, "manager", reviewable_ppap, psw, status="approved", file_url=None
    )
    if update.status_code not in REVIEW_DENIAL:
        body(update)
        refusal = await change_status(ppap_request, "manager", reviewable_ppap, "approve")
        assert refusal.status_code in REVIEW_DENIAL, "没有 PSW 文件时，勾选已批准不能完成内审"
    history = await transition_audit(db, reviewable_ppap)
    assert len(history) == 1


async def test_ppap09_internal_review_links_each_decision_to_its_evidence_and_reviewer(
    checked_ppap, lifecycle_accounts, db
):
    _, accounts, _ = lifecycle_accounts
    report = element_for(checked_ppap, "尺寸结果")
    assert report["file_url"] == DIMENSIONS
    assert report["status"] == "approved"
    assert report["reviewed_by"] == str(accounts["manager"].user_id)
    assert report["reviewed_at"] is not None
    recorded_actor = await db.scalar(
        select(AuditLog.operated_by).where(
            AuditLog.record_id == UUID(report["element_id"]),
            AuditLog.changed_fields["status"].astext == "in_review -> approved",
        )
    )
    assert recorded_actor == accounts["manager"].user_id


@pytest.mark.parametrize("reason", [None, " \t  "], ids=["missing", "whitespace"])
async def test_ppap09_return_requires_substantive_reason(ppap_request, reviewable_ppap, db, reason):
    response = await change_status(
        ppap_request, "manager", reviewable_ppap, "reject", rejection_reason=reason
    )
    assert response.status_code in REVIEW_DENIAL
    assert body(await ppap_request("viewer", "GET", path_for(reviewable_ppap)))["status"] == "under_review"
    assert len(await transition_audit(db, reviewable_ppap)) == 1


async def test_ppap10_repeat_internal_submission_keeps_one_audited_event(
    ppap_request, reviewable_ppap, lifecycle_accounts, db
):
    repeated = await change_status(ppap_request, "engineer", reviewable_ppap, "submit")
    assert repeated.status_code == 200 or repeated.status_code in REVIEW_DENIAL
    current = body(await ppap_request("viewer", "GET", path_for(reviewable_ppap)))
    assert current["submission_id"] == reviewable_ppap["submission_id"]
    assert current["revision"] == reviewable_ppap["revision"]
    (submission,) = await transition_audit(db, reviewable_ppap)
    assert submission.operated_by == lifecycle_accounts[1]["engineer"].user_id
    assert submission.operated_at is not None


async def test_ppap10_closed_review_locks_header_and_attachment(ppap_request, checked_ppap, db):
    decision = body(await change_status(ppap_request, "manager", checked_ppap, "approve"))
    path = path_for(decision)
    psw = element_for(decision, "零件提交保证书")
    header_reply = await ppap_request("engineer", "PUT", path, json={"customer_name": "泵体客户 B"})
    file_reply = await update_element(ppap_request, "engineer", decision, psw, file_url="/different-psw.pdf")
    assert header_reply.status_code in REVIEW_DENIAL
    assert file_reply.status_code in REVIEW_DENIAL
    current = body(await ppap_request("viewer", "GET", path))
    assert current["customer_name"] == CUSTOMER
    assert element_for(current, "零件提交保证书")["file_url"] == PSW
    assert len(await transition_audit(db, decision)) == 2


async def test_ppap11_internal_approval_leaves_customer_decision_pending(
    ppap_request, checked_ppap, lifecycle_accounts, db
):
    decision = body(await change_status(ppap_request, "manager", checked_ppap, "approve"))
    assert decision["approved_by"] == str(lifecycle_accounts[1]["manager"].user_id)
    assert decision["approved_at"] is not None
    assert len(await transition_audit(db, decision)) == 2
    decision_state = decision.get("customer_decision_status") or customer_decision(decision).get("status")
    assert decision_state in CUSTOMER_PENDING, (
        "内部批准应单独保留客户待提交或待决定状态，"
        f"实际只返回总体状态 {decision['status']!r}"
    )


async def test_customer_receipt_is_scoped_and_only_formal_decision_releases_apqp(
    ppap_request, checked_ppap, lifecycle_accounts, db,
):
    document = body(await change_status(ppap_request, "manager", checked_ppap, "approve"))
    project = await prepare_phase_four_project(db, lifecycle_accounts, document)
    initial = await ppap_request("engineer", "POST", project + "/transition", json={"action": "submit_gate"})
    assert initial.status_code in REVIEW_DENIAL

    scope = {key: document[key] for key in ("revision", "customer_name", "part_no", "drawing_revision", "manufacturing_site")}
    sent = {**scope, "receipt_no": "CUSTOMER-PORTAL-42", "receipt_reference": "/controlled/customer/receipt", "decided_at": datetime.now(UTC).isoformat()}
    current = body(await change_status(ppap_request, "manager", document, "register_customer_submission", customer_decision=sent))
    assert current["customer_submission"]["receipt_no"] == sent["receipt_no"]
    decision = {**sent, "receipt_no": "CUSTOMER-APPROVAL-42", "status": "approved",
                "production_scope": "PV-42 Rev.B OP20 T-20", "decided_at": datetime.now(UTC).isoformat()}
    denied = await change_status(ppap_request, "manager", document, "register_customer_decision",
                                 customer_decision={**decision, "drawing_revision": "A"})
    assert denied.status_code in REVIEW_DENIAL
    approved = body(await change_status(ppap_request, "manager", document, "register_customer_decision", customer_decision=decision))
    assert approved["customer_decision"]["receipt_no"] == decision["receipt_no"]
    assert approved["customer_decision"]["recorded_by"] == str(lifecycle_accounts[1]["manager"].user_id)
    body(await ppap_request("engineer", "POST", project + "/transition", json={"action": "submit_gate"}))
    advanced = body(await ppap_request("manager", "POST", project + "/transition", json={"action": "approve_gate"}))
    assert advanced["current_phase"] == 5


@pytest.mark.parametrize(
    "invalid_receipt",
    [
        {"customer_name": "泵体客户 B", "revision": 1},
        {"customer_name": CUSTOMER, "revision": 2},
    ],
    ids=["other-customer", "different-revision"],
)
async def test_ppap11_transition_rejects_mismatched_customer_receipt(
    ppap_request, checked_ppap, db, invalid_receipt
):
    response = await change_status(
        ppap_request, "manager", checked_ppap, "approve",
        customer_decision={
            **invalid_receipt,
            "status": "approved",
            "receipt_no": "PV42-PORTAL-117",
            "decided_at": "2026-12-10T09:00:00+08:00",
        },
    )
    assert response.status_code in REVIEW_DENIAL, "提交了错版或错客户的回执，系统应明确拒绝"
    current = body(await ppap_request("viewer", "GET", path_for(checked_ppap)))
    assert current["status"] == "under_review"
    assert len(await transition_audit(db, checked_ppap)) == 1


async def test_ppap12_customer_interim_request_never_becomes_unscoped_approval(
    ppap_request, checked_ppap, db
):
    authorization = {
        "status": "interim_approved",
        "receipt_no": "PV42-INTERIM-001",
        "customer_name": CUSTOMER,
        "revision": 1,
        "batch_no": "PV42-TR01",
        "quantity_limit": 120,
        "expires_at": "2026-12-20T18:00:00+08:00",
    }
    # This document has only completed internal evidence review. Recording a
    # customer decision before sending the identified revision must be refused.
    response = await change_status(
        ppap_request, "manager", checked_ppap, "approve", customer_decision=authorization
    )
    assert response.status_code in REVIEW_DENIAL, (
        "未向客户提交对应版本时应拒绝记录临时批准，不能悄悄忽略批次和额度后只显示已批准"
    )
    current = body(await ppap_request("viewer", "GET", path_for(checked_ppap)))
    assert current["status"] == "under_review"
    assert len(await transition_audit(db, checked_ppap)) == 1


@pytest.fixture
async def rejected_ppap(ppap_request, checked_ppap):
    return body(await change_status(
        ppap_request, "manager", checked_ppap, "reject", rejection_reason="尺寸报告使用了旧图纸版"
    ))


async def test_ppap13_rejection_preserves_reason_actor_and_original_file(
    ppap_request, rejected_ppap, lifecycle_accounts, db
):
    detail = body(await ppap_request("viewer", "GET", path_for(rejected_ppap)))
    assert detail["status"] == "rejected"
    assert detail["revision"] == 1
    assert detail["rejection_reason"] == "尺寸报告使用了旧图纸版"
    assert element_for(detail, "尺寸结果")["file_url"] == DIMENSIONS
    rejection, = [
        event for event in await transition_audit(db, rejected_ppap)
        if event.new_values and event.new_values.get("status") == "rejected"
    ]
    assert rejection.operated_by == lifecycle_accounts[1]["manager"].user_id
    assert rejection.operated_at is not None


async def test_ppap13_rejected_version_cannot_overwrite_original_report(ppap_request, rejected_ppap):
    item = element_for(rejected_ppap, "尺寸结果")
    attempted = await update_element(
        ppap_request, "engineer", rejected_ppap, item,
        file_url="/controlled/ppap/PV-42/B/v2/dimensions.pdf",
    )
    assert attempted.status_code in REVIEW_DENIAL
    current = body(await ppap_request("viewer", "GET", path_for(rejected_ppap)))
    assert element_for(current, "尺寸结果")["file_url"] == DIMENSIONS


async def test_ppap13_uncorrected_rejection_cannot_skip_revision_draft(
    ppap_request, rejected_ppap, db
):
    reply = await change_status(ppap_request, "engineer", rejected_ppap, "resubmit")
    if reply.status_code in REVIEW_DENIAL:
        current = body(await ppap_request("viewer", "GET", path_for(rejected_ppap)))
        assert current["status"] == "rejected"
        assert current["revision"] == 1
        assert len(await transition_audit(db, rejected_ppap)) == 2
        return
    revision = body(reply)
    assert (revision["revision"], revision["status"]) == (2, "draft"), (
        "尺寸报告待更正时，新版应先成为可编辑草稿，不能直接送进内审"
    )


async def test_ppap13_updating_revision_two_does_not_destroy_revision_one(ppap_request, rejected_ppap):
    reply = await change_status(ppap_request, "engineer", rejected_ppap, "resubmit")
    if reply.status_code in REVIEW_DENIAL:
        old = body(await ppap_request("viewer", "GET", path_for(rejected_ppap)))
        assert old["revision"] == 1 and element_for(old, "尺寸结果")["file_url"] == DIMENSIONS
        return
    revision = body(reply)
    assert revision["revision"] == 2
    corrected = "/controlled/ppap/PV-42/B/v2/dimensions.pdf"
    body(await update_element(
        ppap_request, "engineer", revision, element_for(revision, "尺寸结果"), file_url=corrected,
    ))
    old = body(await ppap_request("viewer", "GET", path_for(rejected_ppap)))
    original_packages = [old, *(old.get("revision_history") or [])]
    assert any(
        p.get("revision") == 1
        and p.get("rejection_reason") == rejected_ppap["rejection_reason"]
        and any(e.get("file_url") == DIMENSIONS for e in p.get("elements", []))
        for p in original_packages
    ), "修订后的原拒绝原因和已提交报告应能随 V1 独立查回"


async def prepare_phase_four_project(db, lifecycle_accounts, document):
    line, accounts, _ = lifecycle_accounts
    # Seed a project whose prior phases are already complete. The actual phase
    # gate still runs through the authenticated APQP routes.
    project = APQPProject(
        project_code=f"PPAP-GATE-{uuid4().hex[:10]}",
        project_name="PV-42 客户要求发运前取得正式批准",
        product_name="PV-42 泵体",
        product_line_code=line.code,
        customer_name=CUSTOMER,
        ppap_submission_id=UUID(document["submission_id"]),
        factory_id=line.factory_id,
        created_by=accounts["engineer"].user_id,
        current_phase=4,
    )
    db.add(project)
    await db.flush()
    return f"{APQP}/{project.project_id}"


@pytest.mark.parametrize(
    "ppap_stage", ["draft", "under_review", "rejected", "internal_approved", "interim_approved"]
)
async def test_ppap14_apqp_gate_checks_customer_decision_and_not_just_link(
    ppap_request, draft_ppap, lifecycle_accounts, db, ppap_stage
):
    if ppap_stage != "draft":
        draft_ppap = body(await change_status(ppap_request, "engineer", draft_ppap, "submit"))
    if ppap_stage == "rejected":
        draft_ppap = body(await change_status(
            ppap_request, "manager", draft_ppap, "reject", rejection_reason="需要正确的尺寸报告"
        ))
    if ppap_stage == "internal_approved":
        psw = element_for(draft_ppap, "零件提交保证书")
        body(await update_element(
            ppap_request, "manager", draft_ppap, psw, status="approved", file_url=PSW
        ))
        draft_ppap = body(await change_status(ppap_request, "manager", draft_ppap, "approve"))
    if ppap_stage == "interim_approved":
        # Exercise the downstream gate with a legacy status label unaccompanied
        # by proof of a customer authorization covering this project's scope.
        imported = await db.get(SupplierPPAPSubmission, UUID(draft_ppap["submission_id"]))
        imported.status = "interim_approved"
        await db.flush()
    path = await prepare_phase_four_project(db, lifecycle_accounts, draft_ppap)
    submit = await ppap_request("engineer", "POST", path + "/transition", json={"action": "submit_gate"})
    if submit.status_code not in REVIEW_DENIAL:
        assert body(submit)["current_phase"] == 4
        result = await ppap_request("manager", "POST", path + "/transition", json={"action": "approve_gate"})
        assert result.status_code in REVIEW_DENIAL, (
            f"PPAP 阶段 {ppap_stage!r} 无正式顾客批准，APQP 不能仅凭关联记录放行"
        )
    current = body(await ppap_request("viewer", "GET", path))
    assert current["current_phase"] == 4
    assert current["phase_4_completed_at"] is None
