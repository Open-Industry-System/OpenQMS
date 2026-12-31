"""SUP-13 and SUP-16: review work, supply scope and authorization."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from tests.session_tokens import employee_token, tenant_employee_token, seed_employee_session
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.factory import Factory, UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierCertification, SupplierEvaluation, SupplierPPAPSubmission, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

SUPPLIERS = "/api/suppliers"
SUMMARY = "/api/dashboard/summary"
DENIED = {403, 404}
CONFLICT = {400, 409, 412, 422}


async def add_actor(db, name, level, line, *, assigned=True):
    key = f"sup-{name}-{uuid4().hex[:5]}"
    role = RoleDefinition(role_key=key, name_en=name, name_zh=name)
    db.add(role)
    await db.flush()
    user = User(
        username=key, password_hash="fixture", display_name=name, legacy_role="viewer",
        role_id=role.id, factory_id=line.factory_id,
    )
    db.add_all([
        user,
        RolePermission(role_id=role.id, module=Module.SUPPLIER, permission_level=level),
        RolePermission(role_id=role.id, module=Module.DASHBOARD, permission_level=PermissionLevel.VIEW),
    ])
    await db.flush()
    await seed_employee_session(db, user)
    db.add(UserFactory(user_id=user.user_id, factory_id=line.factory_id))
    if assigned:
        db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
    await db.flush()
    return user


async def add_supplier(db, line, owner, *, status="approved"):
    suffix = uuid4().hex[:10]
    supplier = Supplier(
        supplier_no=f"SUP16-{suffix}", name=f"密封圈供应商 {suffix}", short_name=f"S16-{suffix}",
        factory_id=line.factory_id, product_scope=line.code, status=status, created_by=owner.user_id,
        updated_at=datetime(2026, 11, 1, 8, tzinfo=UTC),
    )
    db.add(supplier)
    await db.flush()
    return supplier


async def add_cert(db, supplier, *, expiry_date=None):
    certificate = SupplierCertification(
        supplier_id=supplier.supplier_id, factory_id=supplier.factory_id, cert_type="ISO 9001",
        cert_no=f"CERT-{uuid4().hex[:6]}", file_url="/supplier-evidence/qualification.pdf",
        expiry_date=expiry_date or date.today() + timedelta(days=15),
    )
    db.add(certificate)
    await db.flush()
    return certificate


async def add_evaluation(db, supplier, reviewer, *, grade="C"):
    score = {"C": 65, "D": 30}[grade]
    evaluation = SupplierEvaluation(
        supplier_id=supplier.supplier_id, factory_id=supplier.factory_id, eval_period="2026-10",
        eval_type="quarterly", quality_score=score, delivery_score=score, service_score=score,
        total_score=score * 0.8, grade=grade, evaluated_by=reviewer.user_id,
    )
    db.add(evaluation)
    await db.flush()
    return evaluation


@pytest.fixture
async def scope_setup(db):
    factory = Factory(code=f"SUP16-{uuid4().hex[:6]}", name="苏州工厂")
    other = Factory(code=f"SUP16-{uuid4().hex[:6]}", name="无锡工厂")
    db.add_all([factory, other])
    await db.flush()
    lines = {
        label: ProductLine(code=f"SUP16-{uuid4().hex[:7]}", name=label, factory_id=scope.id)
        for label, scope in (("pump", factory), ("other_line", factory), ("other_factory", other))
    }
    db.add_all(lines.values())
    await db.flush()
    specs = {
        "viewer": (PermissionLevel.VIEW, "pump"),
        "engineer": (PermissionLevel.EDIT, "pump"),
        "procurement": (PermissionLevel.EDIT, "pump"),
        "manager": (PermissionLevel.APPROVE, "pump"),
        "other_line": (PermissionLevel.APPROVE, "other_line"),
        "other_factory": (PermissionLevel.APPROVE, "other_factory"),
        "unassigned": (PermissionLevel.VIEW, "pump"),
    }
    users = {
        key: await add_actor(db, key, level, lines[location], assigned=key != "unassigned")
        for key, (level, location) in specs.items()
    }
    return users, lines


def auth(user):
    return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}


@pytest.fixture
async def send(db, scope_setup, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    users, _ = scope_setup
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://supplier-test",
    ) as client:
        async def request(actor, method, path, *, headers=None, **kwargs):
            return await client.request(method, path, headers=auth(users[actor]) | (headers or {}), **kwargs)

        yield request


def response_json(reply):
    assert reply.is_success, reply.text
    return reply.json()


def path_for(supplier):
    return f"{SUPPLIERS}/{supplier.supplier_id}"


def workbook_rows(reply):
    assert reply.is_success, reply.text
    workbook = load_workbook(BytesIO(reply.content), read_only=True, data_only=True)
    try:
        return [tuple(sheet.values) for sheet in workbook.worksheets]
    finally:
        workbook.close()


async def stored_state(db, supplier, actor):
    supplier_state = (await db.execute(select(
        Supplier.status, Supplier.name, Supplier.product_scope, Supplier.address, Supplier.reject_reason,
    ).where(Supplier.supplier_id == supplier.supplier_id))).one_or_none()
    certificates = list((await db.execute(select(
        SupplierCertification.cert_id, SupplierCertification.cert_no, SupplierCertification.file_url,
    ).where(SupplierCertification.supplier_id == supplier.supplier_id).order_by(
        SupplierCertification.cert_id,
    ))).all())
    evaluations = list((await db.execute(select(
        SupplierEvaluation.eval_id, SupplierEvaluation.grade, SupplierEvaluation.total_score,
    ).where(SupplierEvaluation.supplier_id == supplier.supplier_id).order_by(SupplierEvaluation.eval_id))).all())
    audits = set(await db.scalars(select(AuditLog.log_id).where(AuditLog.operated_by == actor.user_id)))
    return supplier_state, certificates, evaluations, audits


@pytest.fixture
async def visible_and_hidden_suppliers(db, scope_setup):
    users, lines = scope_setup
    suppliers = {}
    for key in ("pump", "other_line", "other_factory"):
        owner = users["manager"] if key == "pump" else users[key]
        supplier = await add_supplier(db, lines[key], owner)
        await add_cert(db, supplier)
        await add_evaluation(db, supplier, owner)
        suppliers[key] = supplier
    return suppliers


@pytest.mark.parametrize("actor", ["viewer", "unassigned"])
async def test_sup16_list_and_directory_export_preserve_product_line_scope(send, actor, visible_and_hidden_suppliers):
    permitted = {visible_and_hidden_suppliers["pump"].supplier_no} if actor == "viewer" else set()
    listing_reply = await send(actor, "GET", SUPPLIERS)
    if permitted or listing_reply.status_code not in DENIED:
        directory = response_json(listing_reply)
        assert {entry["supplier_no"] for entry in directory["items"]} == permitted
        assert directory["total"] == len(permitted)
    export_reply = await send(actor, "GET", f"{SUPPLIERS}/export")
    if permitted or export_reply.status_code not in DENIED:
        workbook = workbook_rows(export_reply)
        assert {row[0] for row in workbook[0][1:]} == permitted


@pytest.mark.parametrize("actor", ["viewer", "unassigned"])
@pytest.mark.parametrize("endpoint", ["stats", "expiry-alerts", "quality/dashboard", "quality/export"])
async def test_sup16_aggregate_and_export_do_not_include_hidden_suppliers(
    send, actor, endpoint, visible_and_hidden_suppliers,
):
    suppliers = visible_and_hidden_suppliers
    own = suppliers["pump"]
    permitted = {str(own.supplier_id)} if actor == "viewer" else set()
    reply = await send(actor, "GET", f"{SUPPLIERS}/{endpoint}")
    if not permitted and reply.status_code in DENIED:
        return
    if endpoint == "stats":
        summary = response_json(reply)
        assert (summary["total_count"], summary["approved_count"], summary["cert_expiry_30d_count"]) == (
            len(permitted), len(permitted), len(permitted),
        )
    elif endpoint == "expiry-alerts":
        assert {entry["supplier_id"] for entry in response_json(reply)} == permitted
    elif endpoint == "quality/dashboard":
        dashboard = response_json(reply)
        assert (
            dashboard["kpi"]["total_suppliers"],
            {entry["supplier_id"] for entry in dashboard["ranking"]},
            sum(dashboard["grade_distribution"].values()),
        ) == (len(permitted), permitted, len(permitted))
    else:
        cells = {
            str(value) for sheet in workbook_rows(reply) for row in sheet for value in row if value is not None
        }
        expected_numbers = {own.supplier_no} if permitted else set()
        all_fixture_numbers = {supplier.supplier_no for supplier in suppliers.values()}
        assert cells & all_fixture_numbers == expected_numbers


@pytest.mark.parametrize("endpoint", ["quality/dashboard", "quality/export"])
async def test_sup16_quality_query_cannot_select_an_unassigned_line(
    db, scope_setup, send, visible_and_hidden_suppliers, endpoint,
):
    _, lines = scope_setup
    forbidden = lines["other_line"]
    supplier = visible_and_hidden_suppliers["other_line"]
    db.add(IqcInspection(
        inspection_no=f"IQC-{uuid4().hex[:9]}", supplier_id=supplier.supplier_id,
        product_line_code=forbidden.code, factory_id=forbidden.factory_id,
        part_no="OR-PV42", inspection_result="rejected", status="judged",
        lot_qty=1000, defect_qty=11, inspection_date=date.today(),
    ))
    await db.flush()
    reply = await send("viewer", "GET", f"{SUPPLIERS}/{endpoint}", params={"product_line_code": forbidden.code})
    if reply.status_code in DENIED:
        return
    if endpoint == "quality/dashboard":
        result = response_json(reply)
        assert result["kpi"]["overall_ppm"] in {None, 0}
        assert not result["ppm_trend"]
        assert all(entry["supplier_id"] != str(supplier.supplier_id) for entry in result["ranking"])
    else:
        sheets = workbook_rows(reply)
        assert all(supplier.supplier_no not in row for sheet in sheets for row in sheet)
        assert all(11_000 not in row for sheet in sheets for row in sheet)


@pytest.mark.parametrize("location", ["other_line", "other_factory"])
@pytest.mark.parametrize("read", ["details", "certifications", "evaluations", "related", "quality"])
async def test_sup16_direct_reads_require_factory_and_line_access(send, visible_and_hidden_suppliers, location, read):
    supplier = visible_and_hidden_suppliers[location]
    path = path_for(supplier)
    if read == "quality":
        path = f"{SUPPLIERS}/quality/supplier/{supplier.supplier_id}"
    elif read != "details":
        path += f"/{read}"
    assert (await send(location, "GET", path)).is_success
    reply = await send("viewer", "GET", path)
    assert reply.status_code in DENIED and supplier.supplier_no not in reply.text, reply.text


async def test_sup16_user_without_a_line_cannot_open_a_known_supplier(send, visible_and_hidden_suppliers):
    supplier = visible_and_hidden_suppliers["pump"]
    assert (await send("viewer", "GET", path_for(supplier))).is_success
    reply = await send("unassigned", "GET", path_for(supplier))
    assert reply.status_code in DENIED and supplier.supplier_no not in reply.text, reply.text


async def test_sup16_compare_does_not_include_a_caller_supplied_outside_supplier(send, visible_and_hidden_suppliers):
    suppliers = visible_and_hidden_suppliers
    path = f"{SUPPLIERS}/quality/compare"
    ids = ",".join(str(supplier.supplier_id) for supplier in suppliers.values())
    reply = await send("viewer", "GET", path, params={"supplier_ids": ids})
    if reply.status_code in DENIED:
        assert all(supplier.name not in reply.text for supplier in suppliers.values())
    else:
        permitted = str(suppliers["pump"].supplier_id)
        result = response_json(reply)
        assert {entry["supplier_id"] for entry in result["suppliers"]} == {permitted}
        assert set(result["ppm_trends"]) <= {permitted}


async def test_sup16_related_iqc_and_scar_respect_source_scope(db, scope_setup, send):
    users, lines = scope_setup
    supplier = await add_supplier(db, lines["pump"], users["manager"])
    forbidden = lines["other_line"]
    inspection = IqcInspection(
        inspection_no=f"IQC-{uuid4().hex[:9]}", supplier_id=supplier.supplier_id,
        product_line_code=forbidden.code, factory_id=forbidden.factory_id,
        part_no="OR-PV42", inspection_result="reject", status="judged",
    )
    scar = SupplierSCAR(
        scar_no=f"SCAR-{uuid4().hex[:9]}", supplier_id=supplier.supplier_id,
        product_line_code=forbidden.code, factory_id=forbidden.factory_id,
        source_type="iqc", description="另一条产线的来料异常",
    )
    db.add_all([inspection, scar])
    await db.flush()
    assert response_json(await send("viewer", "GET", path_for(supplier)))["supplier_no"] == supplier.supplier_no
    related = response_json(await send("viewer", "GET", f"{path_for(supplier)}/related"))
    assert all(item["id"] != str(inspection.inspection_id) for item in related["iqc_rejects"])
    assert all(item["id"] != str(scar.scar_id) for item in related["scars"])


@pytest.mark.parametrize(
    ("actor", "location", "operation"),
    [
        pytest.param(actor, location, operation, id=f"{actor}-{location}-{operation}")
        for actor, location, operations in [
            ("viewer", "pump", ("edit", "edit_cert", "add_cert", "evaluate", "approve")),
            ("engineer", "pump", ("approve", "reject")),
            ("procurement", "pump", ("confirm", "reject")),
            ("manager", "other_line", ("edit", "edit_cert", "delete_cert", "add_cert", "evaluate", "approve")),
            ("manager", "other_factory", ("edit", "edit_cert", "delete_cert", "add_cert", "evaluate", "approve")),
        ]
        for operation in operations
    ],
)
async def test_sup16_unauthorized_writes_keep_scope_grade_certificates_and_audit(
    db, scope_setup, send, actor, location, operation,
):
    users, lines = scope_setup
    owner = users["manager"] if location == "pump" else users[location]
    state = "audit_required" if operation == "confirm" else "pending_review"
    supplier = await add_supplier(db, lines[location], owner, status=state)
    certificate = await add_cert(db, supplier)
    await add_evaluation(db, supplier, owner)
    path = path_for(supplier)
    certs = f"{path}/certifications"
    requests = {
        "edit": ("PUT", path, {"json": {"address": "未经授权更换制造地点"}}),
        "edit_cert": ("PUT", f"{certs}/{certificate.cert_id}", {"json": {"cert_no": "wrong-certificate"}}),
        "delete_cert": ("DELETE", f"{certs}/{certificate.cert_id}", {}),
        "add_cert": ("POST", certs, {"json": {"cert_type": "ISO 9001", "cert_no": "unapproved-certificate"}}),
        "evaluate": ("POST", f"{path}/evaluations", {"json": evaluation_payload()}),
        "approve": ("POST", f"{path}/approve", {}),
        "confirm": ("POST", f"{path}/confirm-approved", {}),
        "reject": ("POST", f"{path}/reject", {"params": {"reason": "范围待确认"}}),
    }
    method, url, arguments = requests[operation]
    before = await stored_state(db, supplier, users[actor])
    reply = await send(actor, method, url, **arguments)
    unchanged = await stored_state(db, supplier, users[actor]) == before
    assert reply.status_code in DENIED and unchanged, (operation, reply.status_code, unchanged)


async def supplier_plan(db, line, user, category="supplier"):
    suffix = uuid4().hex[:10]
    program = AuditProgram(
        program_no=f"P-{suffix}", program_year=date.today().year, audit_type="process",
        scope="现场", criteria="质量", factory_id=line.factory_id, product_line_code=line.code,
        created_by=user.user_id,
    )
    db.add(program)
    await db.flush()
    plan = AuditPlan(
        plan_no=f"A-{suffix}", program_id=program.program_id, audit_scope="现场", audit_criteria="质量",
        planned_date=date.today(), factory_id=line.factory_id, product_line_code=line.code,
        audit_category=category, created_by=user.user_id,
    )
    db.add(plan)
    await db.flush()
    return plan


@pytest.mark.parametrize("case", ["no_view", "other_factory", "other_line", "internal", "customer", "missing"])
async def test_sup16_audit_plan_refusal_is_atomic(db, scope_setup, send, case):
    users, lines = scope_setup
    editor = users["engineer"]
    supplier = await add_supplier(db, lines["pump"], editor, status="audit_required")
    plan = await supplier_plan(db, lines.get(case, lines["pump"]), editor,
                               case if case in {"internal", "customer"} else "supplier")
    if case != "no_view":
        db.add(RolePermission(role_id=editor.role_id, module=Module.AUDIT, permission_level=PermissionLevel.VIEW))
    await db.flush()
    before = await stored_state(db, supplier, editor)
    target = str(uuid4() if case == "missing" else plan.audit_id)
    denied = await send("engineer", "PUT", path_for(supplier), json={"audit_plan_id": target, "name": "更改"})
    assert denied.status_code in DENIED
    assert target not in denied.text and plan.plan_no not in denied.text
    assert await stored_state(db, supplier, editor) == before
    await db.refresh(supplier)
    assert supplier.audit_plan_id is None


async def test_sup16_audit_plan_follows_effective_scope_and_can_be_cleared(db, scope_setup, send):
    users, lines = scope_setup
    editor = users["engineer"]
    supplier = await add_supplier(db, lines["pump"], editor, status="audit_required")
    current = await supplier_plan(db, lines["pump"], editor)
    other = await supplier_plan(db, lines["other_line"], editor)
    db.add_all([
        RolePermission(role_id=editor.role_id, module=Module.AUDIT, permission_level=PermissionLevel.VIEW),
        UserProductLine(user_id=editor.user_id, product_line_code=lines["other_line"].code),
    ])
    await db.flush()

    async def edit(**fields):
        return await send("engineer", "PUT", path_for(supplier), json=fields)

    assert response_json(await edit(audit_plan_id=str(current.audit_id)))["audit_plan_id"] == str(current.audit_id)
    assert response_json(await edit(name="新名称"))["audit_plan_id"] == str(current.audit_id)
    assert (await edit(audit_plan_id=str(other.audit_id))).status_code in DENIED
    assert (await edit(product_scope=lines["other_line"].code)).status_code in DENIED
    updated = response_json(await edit(product_scope=lines["other_line"].code, audit_plan_id=str(other.audit_id)))
    assert updated["audit_plan_id"] == str(other.audit_id)
    assert response_json(await edit(audit_plan_id=None))["audit_plan_id"] is None
    await db.refresh(supplier)
    assert supplier.audit_plan_id is None and supplier.product_scope == lines["other_line"].code


async def test_sup16_audit_plan_cannot_target_unapproved_pending_scope(db, scope_setup, send):
    users, lines = scope_setup
    editor = users["engineer"]
    supplier = await add_supplier(db, lines["pump"], editor)
    plan = await supplier_plan(db, lines["other_line"], editor)
    db.add_all([
        RolePermission(role_id=editor.role_id, module=Module.AUDIT, permission_level=PermissionLevel.VIEW),
        UserProductLine(user_id=editor.user_id, product_line_code=lines["other_line"].code),
    ])
    await db.flush()
    reply = await send("engineer", "PUT", path_for(supplier), json={
        "audit_plan_id": str(plan.audit_id), "product_scope": lines["other_line"].code, "change_reason": "申请换线",
    })
    assert reply.status_code in DENIED
    await db.refresh(supplier)
    assert supplier.audit_plan_id is None and not supplier.pending_changes


async def test_sup16_audit_plan_stale_links_are_not_projected_or_silently_modified(db, scope_setup, send):
    users, lines = scope_setup
    editor = users["engineer"]
    db.add(RolePermission(role_id=editor.role_id, module=Module.AUDIT, permission_level=PermissionLevel.VIEW))
    plan = await supplier_plan(db, lines["pump"], editor)
    visible = await add_supplier(db, lines["pump"], editor)
    stale = await add_supplier(db, lines["other_line"], editor)
    db.add(UserProductLine(user_id=editor.user_id, product_line_code=lines["other_line"].code))
    visible.audit_plan_id = stale.audit_plan_id = plan.audit_id
    await db.flush()
    listing = response_json(await send("engineer", "GET", SUPPLIERS))["items"]
    links = {item["supplier_id"]: item["audit_plan_id"] for item in listing}
    assert links[str(visible.supplier_id)] == str(plan.audit_id)
    assert links[str(stale.supplier_id)] is None
    assert response_json(await send("viewer", "GET", path_for(visible)))["audit_plan_id"] is None
    assert response_json(await send("engineer", "GET", path_for(stale)))["audit_plan_id"] is None
    edited = response_json(await send("engineer", "PUT", path_for(stale), json={"name": "修改名称"}))
    assert edited["audit_plan_id"] is None
    await db.refresh(stale)
    assert stale.audit_plan_id == plan.audit_id


async def test_sup16_engineer_can_prepare_own_supplier_record(send, visible_and_hidden_suppliers):
    supplier = visible_and_hidden_suppliers["pump"]
    reply = await send("engineer", "PUT", path_for(supplier), json={"contact_name": "林艳"})
    assert response_json(reply)["contact_name"] == "林艳"
    assert response_json(await send("viewer", "GET", path_for(supplier)))["contact_name"] == "林艳"


async def test_sup16_authorized_certificate_parent_cannot_change_a_different_supplier_certificate(
    db, scope_setup, send, visible_and_hidden_suppliers,
):
    users, _ = scope_setup
    own = visible_and_hidden_suppliers["pump"]
    hidden = visible_and_hidden_suppliers["other_line"]
    cert_id = await db.scalar(select(SupplierCertification.cert_id).where(
        SupplierCertification.supplier_id == hidden.supplier_id,
    ))
    before = await stored_state(db, hidden, users["engineer"])
    reply = await send("engineer", "PUT", f"{path_for(own)}/certifications/{cert_id}", json={"cert_no": "other"})
    assert (reply.status_code in DENIED, await stored_state(db, hidden, users["engineer"])) == (True, before)


async def test_sup16_stale_approval_does_not_apply_to_the_revised_manufacturing_site(db, scope_setup, send):
    users, lines = scope_setup
    supplier = await add_supplier(db, lines["pump"], users["engineer"], status="pending_review")
    url = path_for(supplier)
    original = await send("manager", "GET", url)
    opened = response_json(original)
    edited = await send("engineer", "PUT", url, json={"address": "改为 OR-PV42 无锡制造点"})
    assert response_json(edited)["updated_at"] != opened["updated_at"]
    before = await stored_state(db, supplier, users["manager"])
    precondition = original.headers.get("ETag", '"' + opened["updated_at"] + '"')
    stale = await send("manager", "POST", f"{url}/approve", headers={"If-Match": precondition})
    assert (stale.status_code in CONFLICT, await stored_state(db, supplier, users["manager"])) == (True, before)


def evaluation_payload():
    return {
        "eval_period": "2026-10", "eval_type": "quarterly",
        "quality_score": 30, "delivery_score": 30, "service_score": 30,
    }


async def test_sup13_can_record_low_evaluation_for_scoped_review(scope_setup, send, db):
    users, lines = scope_setup
    supplier = await add_supplier(db, lines["pump"], users["manager"])
    result = response_json(await send("manager", "POST", f"{path_for(supplier)}/evaluations", json=evaluation_payload()))
    assert (result["grade"], result["total_score"]) == ("D", 24)
    assert response_json(await send("manager", "GET", path_for(supplier)))["status"] == "approved"


@pytest.mark.parametrize("cause", ["low_grade", "major_iqc", "expired_certificate"])
async def test_sup13_review_triggers_appear_in_workbench_without_automatic_supply_decision(
    db, scope_setup, send, cause,
):
    users, lines = scope_setup
    manager, line = users["manager"], lines["pump"]
    supplier = await add_supplier(db, line, manager)
    before = response_json(await send("manager", "GET", SUMMARY))
    if cause == "low_grade":
        # A persisted evaluation lets this test independently exercise the
        # summary even when the evaluation write path cannot save a record.
        await add_evaluation(db, supplier, manager, grade="D")
    elif cause == "major_iqc":
        db.add(IqcInspection(
            inspection_no=f"IQC-MAJOR-{uuid4().hex[:8]}", supplier_id=supplier.supplier_id,
            product_line_code=line.code, factory_id=line.factory_id, part_no="OR-PV42",
            has_safety_defect=True, inspection_result="rejected", status="judged",
            lot_qty=1000, defect_qty=100, inspection_date=date.today(),
        ))
        await db.flush()
        alerts = response_json(await send("manager", "GET", "/api/dashboard/alerts"))
        assert alerts["high_ppm_suppliers"] == []
        # Supplier approval alone does not grant inspection or customer-target visibility.
        db.add(RolePermission(role_id=manager.role_id, module=Module.IQC, permission_level=PermissionLevel.VIEW))
        await db.flush()
        assert response_json(await send("manager", "GET", "/api/dashboard/alerts"))["high_ppm_suppliers"] == []
        db.add(RolePermission(role_id=manager.role_id, module=Module.CUSTOMER_QUALITY, permission_level=PermissionLevel.VIEW))
        await db.flush()
        alerts = response_json(await send("manager", "GET", "/api/dashboard/alerts"))
        assert any(item["supplier_id"] == str(supplier.supplier_id) for item in alerts["high_ppm_suppliers"])
    else:
        await add_cert(db, supplier, expiry_date=date.today() - timedelta(days=1))
    after = response_json(await send("manager", "GET", SUMMARY))
    assert response_json(await send("manager", "GET", path_for(supplier)))["status"] == "approved"
    assert after["pending_actions"] == before["pending_actions"] + 1, (
        f"{cause} 应增加一条负责人可见的复评事项"
    )


@pytest.mark.parametrize("can_view_iqc", [False, True])
async def test_sup13_review_uses_factory_midnight_for_iqc_and_expired_certificates(
    db, scope_setup, send, can_view_iqc,
):
    users, lines = scope_setup
    if can_view_iqc:
        db.add(RolePermission(
            role_id=users["manager"].role_id, module=Module.IQC, permission_level=PermissionLevel.VIEW,
        ))
    line = lines["pump"]
    supplier = await add_supplier(db, line, users["manager"])
    await add_cert(db, supplier, expiry_date=date(2026, 12, 24))
    db.add(IqcInspection(
        inspection_no=f"IQC-MIDNIGHT-{uuid4().hex[:8]}", supplier_id=supplier.supplier_id,
        product_line_code=line.code, factory_id=line.factory_id, part_no="OR-PV42",
        has_safety_defect=True, inspection_result="rejected", status="judged",
        lot_qty=1000, defect_qty=100, inspection_date=date(2026, 12, 25),
    ))
    await db.flush()

    async def reviews(as_of):
        summary = response_json(await send("manager", "GET", SUMMARY, params={"as_of": as_of}))
        return [task for task in summary["my_tasks"] if task.get("task_kind") == "supplier_reassessment"
                and task["task_id"] == str(supplier.supplier_id)]

    assert await reviews("2026-12-24T15:59:59Z") == []
    local = await reviews("2026-12-25T00:00:00+08:00")
    assert len(local) == 1
    expected = {"iqc", "certificate"} if can_view_iqc else {"certificate"}
    assert {item["type"] for item in local[0]["sources"]} == expected
    assert await reviews("2026-12-24T16:00:00Z") == local


async def test_sup13_unresolved_scar_preserves_source_when_restoring_supply(db, scope_setup, send):
    users, lines = scope_setup
    manager, line = users["manager"], lines["pump"]
    supplier = await add_supplier(db, line, manager, status="suspended")
    scar = SupplierSCAR(
        scar_no=f"SCAR-PV42-{uuid4().hex[:7]}", supplier_id=supplier.supplier_id,
        product_line_code=line.code, factory_id=line.factory_id, source_type="iqc",
        description="密封圈批次重大缺陷待验证", status="open",
        supplier_response="已回复，验证尚未完成", due_date=date.today() + timedelta(days=3),
    )
    db.add(scar)
    await db.flush()
    url = path_for(supplier)
    before = await stored_state(db, supplier, manager)
    reply = await send("manager", "POST", f"{url}/reinstate")
    related = response_json(await send("manager", "GET", f"{url}/related"))
    assert related["scars"] == [{"id": str(scar.scar_id), "no": scar.scar_no, "status": "open"}]
    assert (reply.status_code in CONFLICT, await stored_state(db, supplier, manager)) == (True, before)


async def test_sup13_repeated_alert_handoff_reuses_the_existing_scar(db, scope_setup, send):
    users, lines = scope_setup
    manager, line = users["manager"], lines["pump"]
    db.add(RolePermission(role_id=manager.role_id, module=Module.SUPPLIER_RISK, permission_level=PermissionLevel.APPROVE))
    supplier = await add_supplier(db, line, manager)
    alert = SupplierRiskAlert(
        supplier_id=supplier.supplier_id, factory_id=line.factory_id, product_line_code=line.code,
        risk_level="high", risk_score=80.0, quality_score=90.0, delivery_score=70.0, compliance_score=80.0,
        snapshot_date=date.today(), status="action_taken",
    )
    db.add(alert)
    await db.flush()
    scar = SupplierSCAR(
        scar_no=f"SCAR-PV42-{uuid4().hex[:7]}", supplier_id=supplier.supplier_id,
        product_line_code=line.code, factory_id=line.factory_id, source_type="risk_alert",
        source_id=alert.alert_id, description="密封圈质量复评", status="open", issued_by=manager.user_id,
        due_date=date.today() + timedelta(days=3),
    )
    db.add(scar)
    await db.flush()
    alert.linked_scar_id = scar.scar_id
    await db.flush()

    reply = await send("manager", "POST", f"/api/supplier-risk/alerts/{alert.alert_id}/scar")
    linked = await db.scalar(select(SupplierRiskAlert.linked_scar_id).where(SupplierRiskAlert.alert_id == alert.alert_id))
    records = list(await db.scalars(select(SupplierSCAR.scar_id).where(SupplierSCAR.source_id == alert.alert_id)))
    reused_or_blocked = (
        reply.json().get("scar_id") == str(scar.scar_id) if reply.is_success else reply.status_code in CONFLICT
    )
    assert (reused_or_blocked, linked, records) == (True, scar.scar_id, [scar.scar_id]), reply.text


async def wait_for_overlap(sessions, tag, requests):
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :tag AND wait_event_type = 'Lock'"
            ), {"tag": tag})
            if waiting + sum(request.done() for request in requests) >= len(requests):
                return
            await observer.rollback()
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("formal", [False, True], ids=["screening", "formal-admission"])
async def test_sup16_concurrent_approve_and_reject_commit_exactly_one_decision(mig_db_url, monkeypatch, formal):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    engine = create_async_engine(mig_db_url)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(database.Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as setup:
            factory = Factory(code="SRACE", name="苏州工厂")
            setup.add(factory)
            await setup.flush()
            line = ProductLine(code="SRACE", name="泵阀线", factory_id=factory.id)
            setup.add(line)
            await setup.flush()
            manager = await add_actor(setup, "approve", PermissionLevel.APPROVE, line)
            reviewer = await add_actor(setup, "reject", PermissionLevel.APPROVE, line)
            supplier = await add_supplier(setup, line, manager, status="audit_required" if formal else "pending_review")
            action, evidence = "approve", None
            if formal:
                day = date.today()
                site, part, revision, customer = "苏州制造点", "OR-PV42", "B", "客户 A"
                supplier.manufacturing_site = site
                program = AuditProgram(
                    program_no="SRACE-PROG", program_year=day.year, audit_type="process", scope=supplier.name,
                    criteria="供方准入", status="completed", factory_id=factory.id, product_line_code=line.code,
                    created_by=manager.user_id,
                )
                setup.add(program)
                await setup.flush()
                audit = AuditPlan(
                    plan_no="SRACE-AUD", program_id=program.program_id, audit_scope=f"{supplier.name} {site} {part} {revision}",
                    audit_criteria="制造地点现场审核", planned_date=day, actual_date=day, status="completed",
                    audit_category="supplier", factory_id=factory.id, product_line_code=line.code, created_by=manager.user_id,
                )
                ppap = SupplierPPAPSubmission(
                    ppap_no="SRACE-PPAP", supplier_id=supplier.supplier_id, factory_id=factory.id, product_line_code=line.code,
                    submission_level=1, submission_direction="inbound", part_no=part, part_name="密封圈",
                    drawing_revision=revision, customer_name=customer, review_data={"manufacturing_site": site},
                    status="approved", approved_by=manager.user_id, approved_at=datetime.now(UTC), created_by=manager.user_id,
                )
                setup.add_all([audit, ppap])
                await setup.flush()
                supplier.audit_plan_id = audit.audit_id
                action = "confirm-approved"
                evidence = {
                    "approval_scope": {
                        "manufacturing_site": site, "receiving_factory_id": str(factory.id), "product_line_code": line.code,
                        "part_no": part, "part_revision": revision, "customer_name": customer,
                        "effective_from": day.isoformat(), "effective_to": (day + timedelta(days=30)).isoformat(),
                    },
                    "audit_plan_id": str(audit.audit_id), "ppap_submission_id": str(ppap.submission_id),
                }
            await setup.commit()

        tag = f"sup-race-{uuid4().hex[:7]}"

        async def request_db():
            async with sessions() as session:
                await session.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://supplier-race",
        ) as client, sessions() as locker:
            await locker.scalar(select(Supplier.supplier_id).where(
                Supplier.supplier_id == supplier.supplier_id,
            ).with_for_update())
            request = path_for(supplier)
            requests = [
                asyncio.create_task(client.post(f"{request}/{action}", headers=auth(manager), json=evidence)),
                asyncio.create_task(client.post(
                    f"{request}/reject", headers=auth(reviewer), params={"reason": "审核范围不符"},
                )),
            ]
            try:
                await asyncio.wait_for(wait_for_overlap(sessions, tag, requests), timeout=10)
            finally:
                await locker.rollback()
                replies = await asyncio.gather(*requests)

        success = [reply for reply in replies if reply.is_success]
        conflicted = [reply for reply in replies if reply.status_code in CONFLICT]
        async with sessions() as read:
            current = await read.get(Supplier, supplier.supplier_id)
            logs = list(await read.scalars(select(AuditLog).where(
                AuditLog.record_id == supplier.supplier_id, AuditLog.action == "TRANSITION",
            )))
        assert (len(success), len(conflicted), len(logs)) == (1, 1, 1), (
            [reply.status_code for reply in replies], len(logs),
        )
        assert current.status == success[0].json()["status"] == logs[0].changed_fields["status"]["after"]
        if formal and current.status == "approved":
            assert current.approval_scope == evidence["approval_scope"]
            assert current.approval["approved_by"] == str(manager.user_id)
            assert current.approval == logs[0].changed_fields["approval"]
        elif formal:
            assert current.approval is None
    finally:
        await engine.dispose()


@pytest.fixture
async def tenant_suppliers(sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tables = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        Supplier, SupplierCertification, SupplierEvaluation, AuditLog,
    )
    records = []
    tenants = []
    shared_factory_id = uuid4()
    try:
        async with sessionmaker() as setup:
            for marker in ("a", "b"):
                slug = f"sup16{marker}{uuid4().hex[:7]}"
                tenant = Tenant(
                    slug=slug, subdomain=slug, name=slug, schema_name=slug_to_schema_name(slug), status="active",
                )
                tenants.append(tenant)
                setup.add(tenant)
                await setup.flush()
                await setup.execute(text(f'CREATE SCHEMA "{tenant.schema_name}"'))
                for model in tables:
                    name = model.__tablename__
                    await setup.execute(text(
                        f'CREATE TABLE "{tenant.schema_name}"."{name}" (LIKE public."{name}" INCLUDING DEFAULTS)'
                    ))
                await setup.execute(text(set_search_path_sql(tenant.schema_name).replace("SET ", "SET LOCAL ", 1)))
                setup.add(Factory(id=shared_factory_id, code="PV42", name="苏州工厂"))
                line = ProductLine(code="PV42", name="泵阀线", factory_id=shared_factory_id)
                setup.add(line)
                await setup.flush()
                owner = await add_actor(setup, marker, PermissionLevel.APPROVE, line)
                supplier = await add_supplier(setup, line, owner, status="pending_review")
                await add_cert(setup, supplier)
                await add_evaluation(setup, supplier, owner)
                records.append((tenant, owner, supplier))
                await setup.execute(text("SET LOCAL search_path TO public"))
            await setup.commit()
        yield records
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{tenant.schema_name}" CASCADE'))
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


async def test_sup16_tenant_boundary_protects_directory_export_certificates_and_decisions(tenant_suppliers, sessionmaker):
    (tenant_a, user_a, supplier_a), (tenant_b, user_b, supplier_b) = tenant_suppliers

    def tenant_headers(tenant, user, requested=None):
        token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": (requested or tenant).slug}

    url = path_for(supplier_a)
    headers_a = tenant_headers(tenant_a, user_a)
    headers_b = tenant_headers(tenant_b, user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://supplier-tenant") as client:
        before = response_json(await client.get(url, headers=headers_a))
        directory = response_json(await client.get(SUPPLIERS, headers=headers_b))
        assert {item["supplier_id"] for item in directory["items"]} == {str(supplier_b.supplier_id)}
        workbook = workbook_rows(await client.get(f"{SUPPLIERS}/export", headers=headers_b))
        assert {row[0] for row in workbook[0][1:]} == {supplier_b.supplier_no}
        foreign = [
            await client.get(url, headers=headers_b),
            await client.get(f"{url}/certifications", headers=headers_b),
            await client.post(f"{url}/approve", headers=headers_b),
            await client.get(url, headers=tenant_headers(tenant_a, user_a, requested=tenant_b)),
        ]
        assert [reply.status_code for reply in foreign] == [404, 404, 404, 403]
        assert response_json(await client.get(url, headers=headers_a)) == before

    async with sessionmaker() as read:
        await read.execute(text(set_search_path_sql(tenant_a.schema_name).replace("SET ", "SET LOCAL ", 1)))
        assert not list(await read.scalars(select(AuditLog.log_id).where(
            AuditLog.record_id == supplier_a.supplier_id, AuditLog.action == "TRANSITION",
        )))
