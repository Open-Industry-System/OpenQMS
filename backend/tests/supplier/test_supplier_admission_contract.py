"""SUP-01–06 supplier identity, qualification, and scope acceptance tests."""

from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.factory import UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierCertification, SupplierPPAPSubmission
from app.models.supplier_shared_profile import SupplierSharedProfile
from app.models.user import User
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]

PATH = "/api/suppliers"
PART = "OR-PV42"
SITE = "苏州制造点"
OTHER_SITE = "无锡制造点"
CUSTOMER = "客户 A"
REFUSED = {400, 403, 404, 409, 422}


@pytest.fixture
async def supplier_scope(db, default_factory):
    suffix = uuid4().hex[:8]
    line = ProductLine(code=f"SUP-A-{suffix}", name="泵阀线", factory_id=default_factory.id)
    other = ProductLine(code=f"SUP-B-{suffix}", name="其他线", factory_id=default_factory.id)
    db.add_all([line, other])
    await db.flush()
    actors = {}
    for key, display_name, permission in (
        ("engineer", "林艳", PermissionLevel.EDIT),
        ("manager", "周敏", PermissionLevel.APPROVE),
        ("viewer", "陈岚", PermissionLevel.VIEW),
    ):
        role = RoleDefinition(role_key=f"sup-{key}-{suffix}", name_zh=display_name, name_en=key)
        db.add(role)
        await db.flush()
        user = User(
            username=f"sup-{key}-{suffix}", display_name=display_name, legacy_role="viewer",
            password_hash="fixture", factory_id=line.factory_id, role_id=role.id,
        )
        db.add_all([user, RolePermission(role_id=role.id, module=Module.SUPPLIER.value, permission_level=permission)])
        await db.flush()
        await seed_employee_session(db, user)
        db.add_all([
            UserFactory(user_id=user.user_id, factory_id=line.factory_id),
            UserProductLine(user_id=user.user_id, product_line_code=line.code),
        ])
        actors[key] = user
    await db.flush()
    return actors, line, other


@pytest.fixture
async def supplier_request(db, supplier_scope, monkeypatch):
    actors, _, _ = supplier_scope
    connection = await db.connection()

    async def request_session():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://supplier-admission.test") as client:
        async def send(actor, method, path, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id)})
            return await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def outcome(reply):
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    return reply.json()


def supplier_path(supplier):
    return f"{PATH}/{supplier.supplier_id}"


def approval_scope(line):
    return {
        "manufacturing_site": SITE,
        "receiving_factory_id": str(line.factory_id),
        "product_line_code": line.code,
        "part_no": PART,
        "part_revision": "B",
        "customer_name": CUSTOMER,
        "effective_from": "2026-10-01",
        "effective_to": "2026-12-31",
    }


async def supplier_audits(db, supplier, action):
    return list(await db.scalars(
        select(AuditLog).where(
            AuditLog.table_name == "suppliers", AuditLog.record_id == supplier.supplier_id, AuditLog.action == action,
        )
    ))


async def add_receipt(db, line, supplier, *, result="accept"):
    suffix = uuid4().hex[:8]
    record = IqcInspection(
        inspection_no=f"IQC-SUP-{suffix}", supplier_id=supplier.supplier_id,
        factory_id=line.factory_id, product_line_code=line.code, part_no=PART, lot_no=f"OR-{suffix}",
        lot_qty=500, sample_qty=50, defect_qty=2 if result == "reject" else 0,
        inspection_result=result, inspection_date=date(2026, 10, 5), status="completed",
    )
    db.add(record)
    await db.flush()
    return record


@pytest.fixture
def existing_supplier(db, supplier_scope):
    actors, line, _ = supplier_scope

    async def add(*, state="pending_review", name=None, site=SITE, shared_profile_id=None):
        suffix = uuid4().hex[:8]
        supplier = Supplier(
            supplier_no=f"SUP-{suffix}", name=name or f"密封圈供应商-{suffix}", short_name=f"密封圈-{suffix}",
            address=site, product_scope=line.code, status=state, factory_id=line.factory_id,
            shared_profile_id=shared_profile_id, created_by=actors["engineer"].user_id,
        )
        db.add(supplier)
        await db.flush()
        return supplier

    return add


@pytest.fixture
def audit_for(db, supplier_scope):
    actors, line, _ = supplier_scope
    owner = actors["manager"].user_id

    async def add(supplier, *, site=SITE, status="completed", blocking_finding=False):
        suffix = uuid4().hex[:8]
        program = AuditProgram(
            program_no=f"SUP-PROG-{suffix}", program_year=2026, audit_type="process", scope="供方审核",
            criteria="PV-42 采购准入要求", status="approved", product_line_code=line.code,
            factory_id=line.factory_id, created_by=owner,
        )
        db.add(program)
        await db.flush()
        audit = AuditPlan(
            plan_no=f"SUP-AUD-{suffix}", program_id=program.program_id,
            audit_scope=f"{supplier.name} {site} {PART} B 版", audit_criteria="PV-42 现场及产能审核",
            planned_date=date(2026, 10, 1), actual_date=date(2026, 10, 1) if status == "completed" else None,
            status=status, audit_category="supplier", product_line_code=line.code, factory_id=line.factory_id,
            lead_auditor=owner, created_by=owner,
        )
        db.add(audit)
        await db.flush()
        supplier.audit_plan_id = audit.audit_id
        if blocking_finding:
            db.add(AuditFinding(
                audit_id=audit.audit_id, factory_id=line.factory_id, finding_type="major_nc",
                description="阻断项：批次追溯能力缺失", status="open", created_by=owner,
            ))
        await db.flush()
        return audit

    return add


@pytest.fixture
def ppap_for(db, supplier_scope):
    actors, line, _ = supplier_scope

    async def add(supplier, *, status="approved", part=PART):
        approver = actors["manager"].user_id
        ppap = SupplierPPAPSubmission(
            ppap_no=f"SUP-PPAP-{uuid4().hex[:8]}", supplier_id=supplier.supplier_id, factory_id=line.factory_id,
            part_no=part, part_name="PV-42 密封圈", submission_level=3, revision=2, customer_name=CUSTOMER,
            product_line_code=line.code, drawing_revision="B", submission_direction="inbound",
            status=status, created_by=actors["engineer"].user_id,
            review_data={"manufacturing_site": supplier.manufacturing_site or supplier.address},
            approved_by=approver if status == "approved" else None,
            approved_at=datetime(2026, 10, 2, tzinfo=UTC) if status == "approved" else None,
        )
        db.add(ppap)
        await db.flush()
        return ppap

    return add


async def add_certificate(db, supplier, *, expires, issued=None, cert_no=None):
    suffix = uuid4().hex[:8]
    cert = SupplierCertification(
        supplier_id=supplier.supplier_id, factory_id=supplier.factory_id, cert_type="ISO 9001",
        cert_no=cert_no or f"PV42-QMS-{suffix}", issued_by="样例认证机构",
        issue_date=issued or expires - timedelta(days=365), expiry_date=expires,
        file_url=f"/controlled/certificates/{suffix}.pdf",
    )
    db.add(cert)
    await db.flush()
    return cert


def import_file(*rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["名称*", "简称*", "地址", "统一社会信用代码", "制造地点", "供应商外部编码"])
    for row in rows:
        sheet.append(row)
    contents = BytesIO()
    workbook.save(contents)
    return {"file": ("suppliers.xlsx", contents.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}


async def test_sup01_create_supplier_draft_preserves_registered_company_and_manufacturing_site(
    supplier_request, supplier_scope,
):
    _, line, _ = supplier_scope
    body = {
        "name": "PV42 密封圈主体", "short_name": "PV42 密封件", "contact_name": "现场联系人", "address": SITE,
        "unified_credit_code": "SUP-FIXTURE-A", "external_supplier_code": "ERP-ORPV42", "manufacturing_site": SITE,
    }
    reply = await supplier_request("engineer", "POST", PATH, params={"factory_id": str(line.factory_id)}, json=body)
    supplier = outcome(reply)
    reread = outcome(await supplier_request("viewer", "GET", f"{PATH}/{supplier['supplier_id']}"))
    assert reread["status"] in {"draft", "pending_review"}
    assert reread["supplier_no"]
    assert {field: reread.get(field) for field in body} == body


async def test_sup01_two_manufacturing_sites_keep_one_registered_identity_but_distinct_records(
    db, supplier_request, existing_supplier,
):
    identity = SupplierSharedProfile(name="密封圈供应商 A", unified_credit_code=f"OR-{uuid4().hex[:10]}")
    db.add(identity)
    await db.flush()
    locations = [await existing_supplier(
        name=identity.name, site=site, shared_profile_id=identity.id,
    ) for site in (SITE, OTHER_SITE)]
    views = [outcome(await supplier_request("viewer", "GET", supplier_path(record))) for record in locations]
    assert len({view["supplier_id"] for view in views}) == 2
    assert [view["address"] for view in views] == [SITE, OTHER_SITE]
    assert all(view.get("shared_profile_id") == str(identity.id) for view in views), views


async def test_sup01_same_name_with_distinct_legal_identities_can_be_listed_separately(
    db, supplier_request, existing_supplier,
):
    profiles = [SupplierSharedProfile(
        name="密封圈集团", unified_credit_code=f"OR-{uuid4().hex[:10]}",
    ) for _ in range(2)]
    db.add_all(profiles)
    await db.flush()
    suppliers = [await existing_supplier(name=profile.name, shared_profile_id=profile.id) for profile in profiles]
    listing = outcome(await supplier_request("viewer", "GET", PATH, params={"search": "密封圈集团"}))
    assert {row["supplier_id"] for row in listing["items"]} == {str(record.supplier_id) for record in suppliers}


async def test_sup01_file_import_declares_outcome_for_every_mixed_row(db, supplier_request, existing_supplier):
    original = await existing_supplier()
    imported_name = f"新增-{uuid4().hex[:8]}"
    files = import_file(
        (imported_name, "新增", SITE),
        ("缺少简称", None, SITE),
        (f" {original.name} ", "别名", SITE),
    )
    reply = await supplier_request("engineer", "POST", PATH + "/import", files=files)
    assert reply.status_code in {200, 201, 207, 400, 409, 422}, reply.text
    result = reply.json()
    successful = (await db.scalar(select(func.count(Supplier.supplier_id)).where(Supplier.name == imported_name))) or 0
    assert result["imported_count"] == successful
    errors = {error["row"] for error in result["errors"]}
    assert {3, 4} <= errors
    outcome_rows = {entry["row"] for entry in result.get("rows", [])} | errors
    assert successful == 1 or outcome_rows == {2, 3, 4}, result


async def test_sup01_import_retries_existing_supplier_without_creating_duplicate(db, supplier_request, existing_supplier):
    supplier = await existing_supplier()
    files = import_file((f" {supplier.name} ", "历史简称替换", SITE))
    for _ in range(2):
        reply = await supplier_request("engineer", "POST", PATH + "/import", files=files)
        assert reply.status_code in {200, 400, 409, 422}, reply.text
        result = reply.json()
        assert result["imported_count"] == 0 and any(error["row"] == 2 for error in result["errors"]), result
    assert await db.scalar(select(func.count(Supplier.supplier_id)).where(Supplier.name == supplier.name)) == 1


async def test_sup01_import_valid_draft_inherits_request_factory_and_returns_saved_count(
    db, supplier_request, supplier_scope,
):
    _, line, _ = supplier_scope
    name = f"合格导入-{uuid4().hex[:8]}"
    reply = await supplier_request(
        "engineer", "POST", PATH + "/import", params={"factory_id": str(line.factory_id)},
        files=import_file((name, "新供方", SITE)),
    )
    assert outcome(reply)["imported_count"] == 1
    assert await db.scalar(select(Supplier.factory_id).where(Supplier.name == name)) == line.factory_id


async def test_sup02_eligible_supplier_query_excludes_drafts(
    supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for,
):
    _, line, _ = supplier_scope
    approved = await existing_supplier(state="audit_required")
    await audit_for(approved)
    ppap = await ppap_for(approved)
    outcome(await supplier_request(
        "manager", "POST", supplier_path(approved) + "/confirm-approved",
        json={"approval_scope": approval_scope(line), "ppap_submission_id": str(ppap.submission_id)},
    ))
    draft = await existing_supplier()
    listing = outcome(await supplier_request(
        "viewer", "GET", PATH, params=approval_scope(line) | {"status": "approved", "as_of": "2026-11-01"},
    ))
    ids = {row["supplier_id"] for row in listing["items"]}
    assert str(approved.supplier_id) in ids
    assert str(draft.supplier_id) not in ids


@pytest.mark.parametrize("facet", ["site", "line", "revision", "customer", "before-effective", "expired"])
async def test_sup02_approved_supplier_status_does_not_authorize_other_supply_scope(
    supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for, facet,
):
    _, line, other = supplier_scope
    name = f"季度续签供方-{uuid4().hex[:8]}"
    supplier = await existing_supplier(state="audit_required", name=name)
    await audit_for(supplier)
    ppap = await ppap_for(supplier)
    scope = approval_scope(line)
    outcome(await supplier_request(
        "manager", "POST", supplier_path(supplier) + "/confirm-approved",
        json={"approval_scope": scope, "ppap_submission_id": str(ppap.submission_id)},
    ))
    changed = {
        "site": {"manufacturing_site": OTHER_SITE},
        "line": {"product_line_code": other.code},
        "revision": {"part_revision": "C"},
        "customer": {"customer_name": "客户 B"},
        "before-effective": {"as_of": "2026-09-30"},
        "expired": {"as_of": "2027-01-01"},
    }[facet]
    # Query the existing approved-supplier list as the selection surface. No ERP purchase-write route exists.
    query = scope | {"status": "approved", "search": name, "usage": "mass_production", "as_of": "2026-11-01"}
    matching = outcome(await supplier_request("viewer", "GET", PATH, params=query))
    supplier_id = str(supplier.supplier_id)
    assert supplier_id in {row["supplier_id"] for row in matching["items"]}
    reply = await supplier_request("viewer", "GET", PATH, params=query | changed)
    if not reply.is_success:
        assert reply.status_code in REFUSED, reply.text
        return
    assert supplier_id not in {row["supplier_id"] for row in reply.json()["items"]}, query | changed


async def test_sup02_approval_persists_the_reviewed_scope_and_effective_window(
    supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    await audit_for(supplier)
    ppap = await ppap_for(supplier)
    scope = approval_scope(line)
    outcome(await supplier_request(
        "manager", "POST", supplier_path(supplier) + "/confirm-approved",
        json={"approval_scope": scope, "ppap_submission_id": str(ppap.submission_id)},
    ))
    reopened = outcome(await supplier_request("viewer", "GET", supplier_path(supplier)))
    assert reopened["status"] == "approved" and reopened.get("approval_scope") == scope, reopened


async def test_sup03_editor_cannot_confirm_final_admission(supplier_request, existing_supplier, audit_for):
    supplier = await existing_supplier(state="audit_required")
    await audit_for(supplier)
    path = supplier_path(supplier)
    denied = await supplier_request("engineer", "POST", path + "/confirm-approved")
    assert denied.status_code == 403
    assert outcome(await supplier_request("viewer", "GET", path))["status"] == "audit_required"


async def test_sup03_incomplete_procurement_feasibility_cannot_enter_audit_stage(
    db, supplier_request, supplier_scope, existing_supplier,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier()
    path = supplier_path(supplier)
    reply = await supplier_request(
        "manager", "POST", path + "/approve",
        json={"approval_scope": approval_scope(line), "supplier_selection": {"procurement_review": None}},
    )
    current = outcome(await supplier_request("viewer", "GET", path))
    assert (
        reply.status_code in REFUSED, current["status"], len(await supplier_audits(db, supplier, "TRANSITION")),
    ) == (True, "pending_review", 0), reply.text


async def test_sup03_first_audit_plan_link_at_confirmation_requires_audit_view(
    db, supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for,
):
    actors, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    audit = await audit_for(supplier)
    ppap = await ppap_for(supplier)
    supplier.audit_plan_id = None
    await db.flush()
    path = supplier_path(supplier) + "/confirm-approved"
    body = {"approval_scope": approval_scope(line), "audit_plan_id": str(audit.audit_id),
            "ppap_submission_id": str(ppap.submission_id)}
    assert (await supplier_request("manager", "POST", path, json=body)).status_code == 403
    assert not await supplier_audits(db, supplier, "TRANSITION")
    await db.refresh(supplier)
    assert supplier.status == "audit_required" and supplier.audit_plan_id is None
    db.add(RolePermission(role_id=actors["manager"].role_id, module=Module.AUDIT, permission_level=PermissionLevel.VIEW))
    await db.flush()
    result = outcome(await supplier_request("manager", "POST", path, json=body))
    assert result["status"] == "approved" and result["audit_plan_id"] == str(audit.audit_id)


async def test_sup03_closed_matching_evidence_can_be_confirmed_by_quality_manager(
    db, supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for,
):
    actors, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    audit = await audit_for(supplier)
    ppap = await ppap_for(supplier)
    reply = await supplier_request(
        "manager", "POST", supplier_path(supplier) + "/confirm-approved",
        json={"approval_scope": approval_scope(line), "audit_plan_id": str(audit.audit_id),
              "ppap_submission_id": str(ppap.submission_id), "ppap_required": True},
    )
    assert outcome(reply)["status"] == "approved"
    logs = await supplier_audits(db, supplier, "TRANSITION")
    assert len(logs) == 1 and logs[0].operated_by == actors["manager"].user_id
    assert logs[0].changed_fields["status"] == {"before": "audit_required", "after": "approved"}


@pytest.mark.parametrize(
    "problem", ["missing-audit", "planned-audit", "wrong-audit-site", "blocking-finding", "pending-ppap", "wrong-ppap-part"],
)
async def test_sup03_insufficient_admission_evidence_keeps_supplier_under_review(
    db, supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for, problem,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    if problem != "missing-audit":
        await audit_for(
            supplier, site=OTHER_SITE if problem == "wrong-audit-site" else SITE,
            status="planned" if problem == "planned-audit" else "completed",
            blocking_finding=problem == "blocking-finding",
        )
    ppap = await ppap_for(
        supplier, status="under_review" if problem == "pending-ppap" else "approved",
        part="OR-WRONG" if problem == "wrong-ppap-part" else PART,
    )
    path = supplier_path(supplier)
    denied = await supplier_request("manager", "POST", path + "/confirm-approved", json={
        "approval_scope": approval_scope(line), "second_party_audit_required": True,
        "ppap_required": True, "ppap_submission_id": str(ppap.submission_id),
    })
    current = outcome(await supplier_request("viewer", "GET", path))
    logs = await supplier_audits(db, supplier, "TRANSITION")
    assert (denied.status_code in REFUSED, current["status"], len(logs)) == (True, "audit_required", 0), (
        problem, denied.status_code, denied.text,
    )


async def test_sup03_customer_designation_with_no_written_evidence_cannot_approve_supplier(
    supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    await audit_for(supplier)
    ppap = await ppap_for(supplier)
    reply = await supplier_request(
        "manager", "POST", supplier_path(supplier) + "/confirm-approved",
        json={"approval_scope": approval_scope(line), "customer_directed": True, "designation_reference": None,
              "ppap_submission_id": str(ppap.submission_id)},
    )
    assert reply.status_code in REFUSED, reply.text


async def test_sup04_certificate_create_keeps_verification_and_attachment(supplier_request, existing_supplier):
    supplier = await existing_supplier()
    certificate = {
        "cert_type": "ISO 9001", "cert_no": "PV42-QMS-NEW", "issued_by": "样例认证机构",
        "issue_date": "2026-10-02", "expiry_date": "2027-10-01",
        "manufacturing_site": SITE, "activity_scope": "密封圈成型",
        "file_url": "/controlled/pv42-qms.pdf", "verification_status": "verified",
    }
    path = supplier_path(supplier) + "/certifications"
    reply = await supplier_request("engineer", "POST", path, json=certificate)
    actual = outcome(reply)
    rows = outcome(await supplier_request("viewer", "GET", path))["items"]
    (persisted,) = [row for row in rows if row["cert_id"] == actual["cert_id"]]
    assert {key: persisted.get(key) for key in certificate} == certificate


async def test_sup04_expiry_alert_includes_due_today_but_excludes_future_outside_window(
    db, supplier_request, existing_supplier,
):
    supplier = await existing_supplier()
    today = date.today()
    certs = [await add_certificate(db, supplier, expires=today + timedelta(days=delta)) for delta in (-1, 0, 7, 8)]
    reply = await supplier_request("viewer", "GET", PATH + "/expiry-alerts", params={"days": 7})
    assert {row["cert_id"]: row["days_remaining"] for row in outcome(reply)} == {
        str(certs[1].cert_id): 0, str(certs[2].cert_id): 7,
    }


async def test_sup04_certificate_cannot_be_updated_to_expire_before_issue_date(
    db, supplier_request, existing_supplier,
):
    supplier = await existing_supplier()
    expires = date(2027, 10, 31)
    certificate = await add_certificate(db, supplier, issued=date(2026, 11, 1), expires=expires)
    path = supplier_path(supplier) + "/certifications"
    reply = await supplier_request(
        "engineer", "PUT", f"{path}/{certificate.cert_id}", json={"expiry_date": "2026-10-31"},
    )
    (current,) = outcome(await supplier_request("viewer", "GET", path))["items"]
    assert (reply.status_code in REFUSED, current["expiry_date"]) == (True, expires.isoformat())


@pytest.mark.parametrize("condition", ["expired", "not-effective", "wrong-site", "revoked"])
async def test_sup04_required_certificate_must_validate_before_supplier_approval(
    db, supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for, condition,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    await audit_for(supplier)
    ppap = await ppap_for(supplier)
    today = date.today()
    certificate = await add_certificate(
        db, supplier, expires=today + timedelta(days=-1 if condition == "expired" else 365),
        issued=today + timedelta(days=1) if condition == "not-effective" else None,
    )
    path = supplier_path(supplier)
    if condition in {"wrong-site", "revoked"}:
        outcome(await supplier_request("engineer", "PUT", f"{path}/certifications/{certificate.cert_id}", json={
            "manufacturing_site": OTHER_SITE if condition == "wrong-site" else SITE,
            "verification_status": "revoked" if condition == "revoked" else "verified",
        }))
    denied = await supplier_request("manager", "POST", path + "/confirm-approved", json={
        "approval_scope": approval_scope(line), "ppap_submission_id": str(ppap.submission_id),
        "required_certifications": [{"cert_id": str(certificate.cert_id), "manufacturing_site": SITE}],
    })
    current = outcome(await supplier_request("viewer", "GET", path))
    assert (denied.status_code in REFUSED, current["status"]) == (True, "audit_required"), (
        condition, denied.status_code, denied.text,
    )


async def test_sup04_renewal_retains_certificate_used_for_the_historical_approval(
    db, supplier_request, existing_supplier,
):
    supplier = await existing_supplier(state="approved")
    old = await add_certificate(db, supplier, expires=date(2026, 10, 31), cert_no="PV42-QMS-OLD")
    path = supplier_path(supplier) + "/certifications"
    reply = await supplier_request(
        "engineer", "PUT", f"{path}/{old.cert_id}",
        json={"cert_no": "PV42-QMS-NEW", "expiry_date": "2027-10-31", "renewal_of": str(old.cert_id)},
    )
    if reply.is_success:
        rows = outcome(await supplier_request("viewer", "GET", path))["items"]
        assert "PV42-QMS-OLD" in {row["cert_no"] for row in rows}, rows
    else:
        assert reply.status_code in REFUSED, reply.text


async def test_sup04_revocation_cancels_eligibility_without_rewriting_the_approval_snapshot(
    supplier_request, supplier_scope, existing_supplier, audit_for, ppap_for,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="audit_required")
    audit = await audit_for(supplier)
    ppap = await ppap_for(supplier)
    path = supplier_path(supplier)
    scope = approval_scope(line)
    today = date.today()
    scope.update(effective_from=today.isoformat(), effective_to=(today + timedelta(days=20)).isoformat())
    certificate = outcome(await supplier_request("engineer", "POST", path + "/certifications", json={
        "cert_type": "ISO 9001", "cert_no": "PV42-QMS-ACTIVE", "issued_by": "认证机构",
        "issue_date": (today - timedelta(days=30)).isoformat(), "expiry_date": (today + timedelta(days=10)).isoformat(),
        "manufacturing_site": SITE, "activity_scope": "B 版密封圈成型", "verification_status": "verified",
        "file_url": "/controlled/pv42-certificate.pdf",
    }))
    approved = outcome(await supplier_request("manager", "POST", path + "/confirm-approved", json={
        "approval_scope": scope, "audit_plan_id": str(audit.audit_id), "ppap_submission_id": str(ppap.submission_id),
        "required_certifications": [{"cert_id": certificate["cert_id"], "manufacturing_site": SITE}],
    }))
    params = scope | {"status": "approved", "usage": "mass_production", "as_of": today.isoformat()}
    assert approved["supplier_id"] in {
        row["supplier_id"] for row in outcome(await supplier_request("viewer", "GET", PATH, params=params))["items"]
    }
    outcome(await supplier_request("engineer", "PUT", f'{path}/certifications/{certificate["cert_id"]}', json={
        "verification_status": "revoked", "verification_ref": "认证机构撤销通知 REV-PV42",
    }))
    assert approved["supplier_id"] not in {
        row["supplier_id"] for row in outcome(await supplier_request("viewer", "GET", PATH, params=params))["items"]
    }
    current = outcome(await supplier_request("viewer", "GET", path))
    assert current["approval"] == approved["approval"]
    assert current["approval"]["certifications"][0]["verification"]["verification_status"] == "verified"


async def test_sup05_contact_revision_carries_previous_value_actor_and_time(
    db, supplier_request, supplier_scope, existing_supplier,
):
    actors, _, _ = supplier_scope
    supplier = await existing_supplier(state="approved")
    path = supplier_path(supplier)
    outcome(await supplier_request("engineer", "PUT", path, json={"contact_name": "李玖"}))
    outcome(await supplier_request("engineer", "PUT", path, json={"contact_name": "刘新"}))
    assert outcome(await supplier_request("viewer", "GET", path))["contact_name"] == "刘新"
    logs = await supplier_audits(db, supplier, "UPDATE")
    assert len(logs) == 2 and all(log.operated_at and log.operated_by == actors["engineer"].user_id for log in logs)
    assert {"before": "李玖", "after": "刘新"} in [log.changed_fields["contact_name"] for log in logs]


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("address", OTHER_SITE, "制造点搬迁"),
        ("product_scope", "新物料 OR-PV43 C 版", "增加密封圈规格"),
    ],
)
async def test_sup05_scope_change_does_not_overwrite_effective_approval_while_pending(
    supplier_request, existing_supplier, field, value, reason,
):
    supplier = await existing_supplier(state="approved")
    path = supplier_path(supplier)
    before = outcome(await supplier_request("viewer", "GET", path))
    reply = await supplier_request("engineer", "PUT", path, json={field: value, "change_reason": reason})
    if not reply.is_success:
        assert reply.status_code in REFUSED, reply.text
    current = outcome(await supplier_request("viewer", "GET", path))
    assert (current[field], current["status"]) == (before[field], "approved"), current
    if reply.is_success:
        assert current.get("pending_changes"), "记录已接收时应能查到待审变更"


async def test_sup06_suspend_reason_and_actor_are_auditable_and_existing_lot_remains_visible(
    db, supplier_request, supplier_scope, existing_supplier,
):
    actors, line, _ = supplier_scope
    supplier = await existing_supplier(state="approved")
    receipt = await add_receipt(db, line, supplier, result="reject")
    path = supplier_path(supplier)
    reason = "暂停 OR-PV42 B，保留已在途批次处置"
    reply = await supplier_request("manager", "POST", path + "/suspend", params={"reason": reason})
    assert (outcome(reply)["status"], reply.json()["reject_reason"]) == ("suspended", reason)
    impact = outcome(await supplier_request("viewer", "GET", path + "/related"))
    assert str(receipt.inspection_id) in {row["id"] for row in impact["iqc_rejects"]}
    (logged,) = await supplier_audits(db, supplier, "TRANSITION")
    assert logged.operated_by == actors["manager"].user_id and logged.operated_at
    assert logged.changed_fields["reason"] == reason


async def test_sup06_suspend_requires_a_reason_and_keeps_the_prior_status_if_missing(
    db, supplier_request, existing_supplier,
):
    supplier = await existing_supplier(state="approved")
    path = supplier_path(supplier)
    reply = await supplier_request("manager", "POST", path + "/suspend", params={"reason": "   "})
    current = outcome(await supplier_request("viewer", "GET", path))
    assert (
        reply.status_code in REFUSED, current["status"], len(await supplier_audits(db, supplier, "TRANSITION")),
    ) == (True, "approved", 0), reply.text


async def test_sup06_repeat_suspension_does_not_write_a_second_business_decision(
    db, supplier_request, existing_supplier,
):
    supplier = await existing_supplier(state="approved")
    path = supplier_path(supplier)
    params = {"reason": "复评未完成"}
    for attempt in range(2):
        reply = await supplier_request("manager", "POST", path + "/suspend", params=params)
        assert reply.is_success or (attempt == 1 and reply.status_code in REFUSED), reply.text
    current = outcome(await supplier_request("viewer", "GET", path))
    assert current["status"] == "suspended" and current["reject_reason"] == params["reason"]
    assert len(await supplier_audits(db, supplier, "TRANSITION")) == 1


async def test_sup06_suspension_keeps_scope_effective_time_and_existing_batch_disposition(
    supplier_request, supplier_scope, existing_supplier,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="approved")
    path = supplier_path(supplier)
    suspension = {
        "supply_scope": approval_scope(line), "effective_at": "2026-10-16T09:00:00+08:00",
        "in_transit_disposition": "隔离并按 IQC 处置",
    }
    outcome(await supplier_request(
        "manager", "POST", path + "/suspend", params={"reason": "复评未完成"}, json=suspension,
    ))
    current = outcome(await supplier_request("viewer", "GET", path))
    assert {field: (current.get("suspension") or {}).get(field) for field in suspension} == suspension


async def test_sup06_reinstatement_with_missing_evidence_cannot_reopen_supply(
    db, supplier_request, existing_supplier,
):
    supplier = await existing_supplier(state="suspended")
    path = supplier_path(supplier)
    reply = await supplier_request("manager", "POST", path + "/reinstate", json={
        "corrective_evidence_status": "supplier_response_only", "effectiveness_verified": False,
    })
    current = outcome(await supplier_request("viewer", "GET", path))
    assert (
        reply.status_code in REFUSED, current["status"], len(await supplier_audits(db, supplier, "TRANSITION")),
    ) == (True, "suspended", 0), reply.text


@pytest.mark.parametrize(
    ("quantity", "lot", "requested_at"),
    [
        (25, "OR-LOT-Q", "2026-11-08T08:00:00+08:00"),
        (26, "OR-LOT-Q", "2026-11-08T08:00:00+08:00"),
        (25, "OR-LOT-WRONG", "2026-11-08T08:00:00+08:00"),
        (25, "OR-LOT-Q", "2026-11-11T08:00:00+08:00"),
    ],
    ids=["remaining-25", "exceeds-by-one", "wrong-lot", "expired"],
)
async def test_sup06_temporary_intent_cannot_be_interpreted_as_an_unrestricted_reinstatement(
    supplier_request, supplier_scope, existing_supplier, quantity, lot, requested_at,
):
    _, line, _ = supplier_scope
    supplier = await existing_supplier(state="suspended")
    path = supplier_path(supplier)
    # No temporary-procurement action is exposed. Check that the existing supplier action
    # does not silently discard the bounded request and restore global supply eligibility.
    reply = await supplier_request("manager", "POST", path + "/reinstate", json={
        "temporary_authorization": {
            "scope": approval_scope(line), "authorized_lot": "OR-LOT-Q", "limit": 100, "already_used": 75,
            "expires_at": "2026-11-10T18:00:00+08:00", "evidence": "DEV-PV42-39",
        },
        "requested_quantity": quantity, "requested_lot": lot, "requested_at": requested_at,
    })
    assert reply.is_success or reply.status_code in REFUSED, reply.text
    current = outcome(await supplier_request("viewer", "GET", path))
    assert current["status"] == "suspended", (
        f"暂供请求 {quantity} 件／{lot}／{requested_at} 不能恢复无范围限制的供货", reply.text,
    )
