"""PPAP-16: enforce approval permissions and protect records and attachments."""

import asyncio
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database
from app.config import settings
from app.core import tenant_context
from app.core.permissions import Module, PermissionLevel
from app.core.tenant_utils import set_search_path_sql, slug_to_schema_name
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.factory import Factory, UserFactory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierPPAPElement, SupplierPPAPSubmission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from tests.session_tokens import employee_token, seed_employee_session, tenant_employee_token

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

PATH = "/api/ppap"
DENIED = {403, 404}
CONFLICT = {400, 409, 412, 422}


async def add_actor(db, name, permission, line, *, assigned=True):
    role_key = f"p16-{name}-{uuid4().hex[:5]}"
    role = RoleDefinition(role_key=role_key, name_en=name, name_zh=name)
    db.add(role)
    await db.flush()
    user = User(
        username=role_key, password_hash="unused", display_name=name, legacy_role="viewer",
        role_id=role.id, factory_id=line.factory_id,
    )
    db.add_all([user, RolePermission(role_id=role.id, module=Module.PPAP, permission_level=permission)])
    await db.flush()
    await seed_employee_session(db, user)
    db.add(UserFactory(user_id=user.user_id, factory_id=line.factory_id))
    if assigned:
        db.add(UserProductLine(user_id=user.user_id, product_line_code=line.code))
    await db.flush()
    return user


async def add_submission(db, line, owner, *, state="draft", revision=1, customer="客户 A"):
    suffix = uuid4().hex[:7]
    supplier = Supplier(
        supplier_no=f"S16-{suffix}", name=f"密封圈供应商 {suffix}", short_name=f"S16-{suffix}",
        created_by=owner.user_id, factory_id=line.factory_id,
    )
    db.add(supplier)
    await db.flush()
    submission = SupplierPPAPSubmission(
        ppap_no=f"PPAP-TEST-{suffix}", supplier_id=supplier.supplier_id, part_no="PV-42", part_name="泵体",
        submission_level=1, customer_name=customer, product_line_code=line.code,
        factory_id=line.factory_id, status=state, revision=revision, created_by=owner.user_id,
        notes="试生产批次 PV42-TR01",
    )
    db.add(submission)
    await db.flush()
    evidence = SupplierPPAPElement(
        submission_id=submission.submission_id, element_name="零件提交保证书", element_no=17,
        status="approved" if state == "under_review" else "pending", required=True,
        file_url=f"/evidence/{suffix}/psw-v{revision}.pdf",
    )
    db.add(evidence)
    await db.flush()
    return submission, evidence


@pytest.fixture
async def scope(db):
    factory = Factory(code=f"F16-{uuid4().hex[:6]}", name="苏州工厂")
    outside = Factory(code=f"F16-{uuid4().hex[:6]}", name="无锡工厂")
    db.add_all([factory, outside])
    await db.flush()
    lines = {
        name: ProductLine(code=f"P16-{uuid4().hex[:7]}", name=name, factory_id=plant.id)
        for name, plant in (("pump", factory), ("other_line", factory), ("other_factory", outside))
    }
    db.add_all(lines.values())
    await db.flush()
    users = {}
    for name, level, location, assigned in (
        ("viewer", PermissionLevel.VIEW, "pump", True),
        ("engineer", PermissionLevel.EDIT, "pump", True),
        ("manager", PermissionLevel.APPROVE, "pump", True),
        ("other_line", PermissionLevel.APPROVE, "other_line", True),
        ("other_factory", PermissionLevel.APPROVE, "other_factory", True),
        ("unassigned", PermissionLevel.APPROVE, "pump", False),
    ):
        users[name] = await add_actor(db, name, level, lines[location], assigned=assigned)
    return users, lines


def auth(user):
    return {"Authorization": f"Bearer {employee_token({'sub': str(user.user_id)})}"}


@pytest.fixture
async def send(db, scope, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    connection = await db.connection()

    async def request_db():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    users, _ = scope
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as api:
        async def request(user, method, path, *, headers=None, **kwargs):
            return await api.request(method, path, headers=auth(users[user]) | (headers or {}), **kwargs)

        yield request


def details(response):
    assert response.status_code in {200, 201}, response.text
    return response.json()


async def stored_state(db, submission, evidence):
    submission_state = (await db.execute(
        select(
            SupplierPPAPSubmission.status, SupplierPPAPSubmission.revision, SupplierPPAPSubmission.notes,
            SupplierPPAPSubmission.product_line_code, SupplierPPAPSubmission.customer_name,
            SupplierPPAPSubmission.approved_by, SupplierPPAPSubmission.approved_at,
            SupplierPPAPSubmission.rejection_reason,
        ).where(SupplierPPAPSubmission.submission_id == submission.submission_id)
    )).one_or_none()
    evidence_state = (await db.execute(
        select(
            SupplierPPAPElement.status, SupplierPPAPElement.notes, SupplierPPAPElement.file_url,
            SupplierPPAPElement.reviewed_by, SupplierPPAPElement.reviewed_at,
        ).where(SupplierPPAPElement.element_id == evidence.element_id)
    )).one_or_none()
    audit_ids = set(await db.scalars(select(AuditLog.log_id).where(
        AuditLog.record_id.in_([submission.submission_id, evidence.element_id])
    )))
    return submission_state, evidence_state, audit_ids


async def test_ppap16_list_only_returns_authorized_line_and_supplier_filter_does_not_widen_scope(db, scope, send):
    users, lines = scope
    own, evidence = await add_submission(db, lines["pump"], users["engineer"])
    same_factory, _ = await add_submission(db, lines["other_line"], users["other_line"], customer="客户 B")
    await add_submission(db, lines["other_factory"], users["other_factory"], customer="客户 B")

    authorized = details(await send("viewer", "GET", PATH))
    own_doc = details(await send("viewer", "GET", f"{PATH}/{own.submission_id}"))
    foreign_supplier = details(await send("viewer", "GET", PATH, params={"supplier_id": str(same_factory.supplier_id)}))
    no_line = details(await send("unassigned", "GET", PATH))
    assert [item["submission_id"] for item in authorized["items"]] == [str(own.submission_id)]
    assert own_doc["elements"][0]["file_url"] == evidence.file_url
    assert foreign_supplier["total"] == no_line["total"] == 0


@pytest.mark.parametrize(
    ("actor", "location", "owner"),
    [
        ("viewer", "other_line", "other_line"),
        ("viewer", "other_factory", "other_factory"),
        ("unassigned", "pump", "manager"),
    ],
    ids=["other-line", "other-factory", "unassigned"],
)
async def test_ppap16_direct_detail_guard_includes_file_metadata(db, scope, send, actor, location, owner):
    users, lines = scope
    submission, evidence = await add_submission(db, lines[location], users[owner], customer="客户 B")
    url = f"{PATH}/{submission.submission_id}"
    assert details(await send(owner, "GET", url))["elements"][0]["file_url"] == evidence.file_url
    response = await send(actor, "GET", url)
    assert response.status_code in DENIED and evidence.file_url not in response.text


@pytest.mark.parametrize(
    ("actor", "location", "owner"),
    [
        ("viewer", "pump", "manager"),
        ("manager", "other_line", "other_line"),
        ("manager", "other_factory", "other_factory"),
    ],
    ids=["read-only", "other-line", "other-factory"],
)
@pytest.mark.parametrize("operation", ["edit", "attachment", "delete", "submit", "approve", "reject"])
async def test_ppap16_denied_mutation_preserves_object_evidence_and_success_audit(
    db, scope, send, actor, location, owner, operation,
):
    users, lines = scope
    state = "under_review" if operation in {"approve", "reject"} else "draft"
    submission, evidence = await add_submission(db, lines[location], users[owner], state=state)
    url = f"{PATH}/{submission.submission_id}"
    before = await stored_state(db, submission, evidence)
    if operation == "edit":
        reply = await send(actor, "PUT", url, json={"notes": "越权请求"})
    elif operation == "attachment":
        reply = await send(actor, "PUT", f"{url}/elements/{evidence.element_id}", json={"file_url": "/other/psw.pdf"})
    elif operation == "delete":
        reply = await send(actor, "DELETE", url)
    else:
        reply = await send(actor, "POST", f"{url}/transition", json={"action": operation, "rejection_reason": "尺寸待复核"})
    assert (reply.status_code in DENIED, await stored_state(db, submission, evidence)) == (True, before), reply.text


@pytest.mark.parametrize("target", ["other_line", "other_factory"])
async def test_ppap16_engineer_cannot_move_draft_outside_assignment(db, scope, send, target):
    users, lines = scope
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"])
    before = await stored_state(db, submission, evidence)
    reply = await send("engineer", "PUT", f"{PATH}/{submission.submission_id}", json={
        "product_line_code": lines[target].code,
    })
    assert (reply.status_code in DENIED, await stored_state(db, submission, evidence)) == (True, before), reply.text


@pytest.mark.parametrize("attempt", ["viewer", "other_line", "other_factory", "foreign_supplier"])
async def test_ppap16_denied_create_leaves_no_record_or_audit(db, scope, send, attempt):
    users, lines = scope
    location = attempt if attempt in {"other_line", "other_factory"} else "pump"
    partner_location = "other_factory" if attempt == "foreign_supplier" else location
    owner = users["engineer"] if partner_location == "pump" else users[partner_location]
    sample, _ = await add_submission(db, lines[partner_location], owner)
    actor = "viewer" if attempt == "viewer" else "engineer"
    case_part = f"DENY-PV42-{uuid4().hex[:6]}"
    before = set(await db.scalars(select(AuditLog.log_id).where(AuditLog.operated_by == users[actor].user_id)))
    reply = await send(actor, "POST", PATH, json={
        "part_no": case_part, "part_name": "泵体", "supplier_id": str(sample.supplier_id),
        "product_line_code": lines[location].code,
    })
    after = set(await db.scalars(select(AuditLog.log_id).where(AuditLog.operated_by == users[actor].user_id)))
    stored = list(await db.scalars(select(SupplierPPAPSubmission.submission_id).where(
        SupplierPPAPSubmission.part_no == case_part,
    )))
    denied = DENIED | {400, 422} if attempt == "foreign_supplier" else DENIED
    assert (reply.status_code in denied, stored, after) == (True, [], before), reply.text


async def test_ppap16_element_from_another_submission_cannot_be_changed_through_own_parent(db, scope, send):
    users, lines = scope
    own, _ = await add_submission(db, lines["pump"], users["engineer"])
    other, evidence = await add_submission(db, lines["other_line"], users["other_line"], customer="客户 B")
    before = await stored_state(db, other, evidence)
    reply = await send("engineer", "PUT", f"{PATH}/{own.submission_id}/elements/{evidence.element_id}", json={
        "file_url": "/other/psw.pdf",
    })
    assert (reply.status_code in DENIED, await stored_state(db, other, evidence)) == (True, before), reply.text


async def test_ppap16_engineer_can_prepare_draft_and_attach_evidence(db, scope, send):
    users, lines = scope
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"])
    url = f"{PATH}/{submission.submission_id}"
    prepared = details(await send("engineer", "PUT", url, json={"notes": "已整理试产记录"}))
    attached = details(await send("engineer", "PUT", f"{url}/elements/{evidence.element_id}", json={
        "file_url": "/pv42/psw-review.pdf",
    }))
    assert prepared["status"] == "draft" and prepared["notes"] == "已整理试产记录"
    assert attached["file_url"] == "/pv42/psw-review.pdf"
    logs = (await db.scalars(select(AuditLog).where(
        AuditLog.record_id.in_([submission.submission_id, evidence.element_id]),
    ))).all()
    assert {log.record_id for log in logs if log.operated_by == users["engineer"].user_id} == {
        submission.submission_id, evidence.element_id,
    }


@pytest.mark.parametrize("operation", ["approve", "reject", "approve-element"])
async def test_ppap16_engineer_cannot_record_an_approver_decision(db, scope, send, operation):
    users, lines = scope
    state = "draft" if operation == "approve-element" else "under_review"
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"], state=state)
    url = f"{PATH}/{submission.submission_id}"
    before = await stored_state(db, submission, evidence)
    if operation == "approve-element":
        reply = await send("engineer", "PUT", f"{url}/elements/{evidence.element_id}", json={"status": "approved"})
    else:
        reply = await send("engineer", "POST", f"{url}/transition", json={
            "action": operation, "rejection_reason": "尺寸待复核",
        })
    assert (reply.status_code in DENIED, await stored_state(db, submission, evidence)) == (True, before), reply.text


async def test_ppap16_generic_update_cannot_create_a_successful_decision(db, scope, send):
    users, lines = scope
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"])
    before = await stored_state(db, submission, evidence)
    response = await send("engineer", "PUT", f"{PATH}/{submission.submission_id}", json={
        "status": "approved", "approved_by": str(users["manager"].user_id), "revision": 5,
    })
    assert response.status_code in {200, 400, 403, 422}, response.text
    assert await stored_state(db, submission, evidence) == before


async def test_ppap16_transitions_keep_current_approver_and_audit_time(db, scope, send):
    users, lines = scope
    submission, _ = await add_submission(db, lines["pump"], users["engineer"], state="under_review")
    url = f"{PATH}/{submission.submission_id}"
    decided = details(await send("manager", "POST", f"{url}/transition", json={"action": "approve"}))
    assert decided["status"] == "approved"
    assert (decided["approved_by"], decided["revision"]) == (str(users["manager"].user_id), 1)
    assert decided["approved_at"]
    audits = (await db.scalars(select(AuditLog).where(
        AuditLog.record_id == submission.submission_id, AuditLog.action == "TRANSITION",
    ))).all()
    assert [(entry.operated_by, entry.new_values.get("status")) for entry in audits] == [
        (users["manager"].user_id, "approved"),
    ]
    assert audits[0].operated_at is not None


async def test_ppap16_decision_audit_identifies_the_reviewed_revision(db, scope, send):
    users, lines = scope
    submission, _ = await add_submission(db, lines["pump"], users["engineer"], state="under_review", revision=2)
    url = f"{PATH}/{submission.submission_id}/transition"
    decided = details(await send("manager", "POST", url, json={"action": "approve"}))
    assert decided["revision"] == 2
    audit = await db.scalar(select(AuditLog).where(
        AuditLog.record_id == submission.submission_id, AuditLog.action == "TRANSITION",
    ))
    assert audit is not None
    recorded = (audit.new_values or {}) | (audit.changed_fields or {})
    assert str(recorded.get("revision")) == str(decided["revision"]), recorded


async def test_ppap16_stale_review_cannot_approve_a_new_revision(db, scope, send):
    users, lines = scope
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"], state="under_review")
    url = f"{PATH}/{submission.submission_id}"
    opened = await send("manager", "GET", url)
    first_revision = details(opened)["revision"]
    precondition = opened.headers.get("ETag", f'"{first_revision}"')
    details(await send("manager", "POST", f"{url}/transition", json={
        "action": "reject", "rejection_reason": "需要新版尺寸报告",
    }))
    new = details(await send("engineer", "POST", f"{url}/transition", json={"action": "resubmit"}))
    assert new["revision"] > first_revision
    before = await stored_state(db, submission, evidence)

    stale = await send("manager", "POST", f"{url}/transition", json={"action": "approve"}, headers={
        "If-Match": precondition,
    })
    assert (stale.status_code in CONFLICT, await stored_state(db, submission, evidence)) == (True, before), stale.text


async def wait_until_decisions_overlap(sessions, tag, tasks):
    async with sessions() as observer:
        while True:
            waiting = await observer.scalar(text(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = :tag AND wait_event_type = 'Lock'"
            ), {"tag": tag})
            if waiting + sum(task.done() for task in tasks) >= len(tasks):
                return
            await observer.rollback()
            await asyncio.sleep(0.02)


async def test_ppap16_parallel_approval_and_rejection_record_only_one_decision(mig_db_url, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    engine = create_async_engine(mig_db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as setup:
            factory = Factory(code="P16-RACE", name="苏州工厂")
            setup.add(factory)
            await setup.flush()
            line = ProductLine(code="P16-RACE", name="泵阀线", factory_id=factory.id)
            setup.add(line)
            await setup.flush()
            approver = await add_actor(setup, "approver", PermissionLevel.APPROVE, line)
            rejector = await add_actor(setup, "rejector", PermissionLevel.APPROVE, line)
            submission, evidence = await add_submission(setup, line, approver, state="under_review")
            await setup.commit()

        tag = f"ppap16-{uuid4().hex[:8]}"

        async def request_db():
            async with sessions() as session:
                await session.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client, sessions() as locker:
            # Hold the actual record until both HTTP requests contend for it.
            # A server that locks on read still gets the same concurrent test.
            await locker.scalar(select(SupplierPPAPSubmission.submission_id).where(
                SupplierPPAPSubmission.submission_id == submission.submission_id,
            ).with_for_update())
            url = f"{PATH}/{submission.submission_id}/transition"
            tasks = [
                asyncio.create_task(client.post(url, headers=auth(approver), json={"action": "approve"})),
                asyncio.create_task(client.post(url, headers=auth(rejector), json={
                    "action": "reject", "rejection_reason": "尺寸待复核",
                })),
            ]
            try:
                await asyncio.wait_for(wait_until_decisions_overlap(sessions, tag, tasks), timeout=10)
            finally:
                await locker.rollback()
                responses = await asyncio.gather(*tasks)

        success = [response for response in responses if response.is_success]
        blocked = [response for response in responses if response.status_code in CONFLICT]
        async with sessions() as read:
            current, _, audits = await stored_state(read, submission, evidence)
        assert (len(success), len(blocked), len(audits)) == (1, 1, 1), [
            response.status_code for response in responses
        ]
        assert current.status == success[0].json()["status"]
    finally:
        await engine.dispose()


@pytest.fixture
async def tenant_submissions(sessionmaker, monkeypatch):
    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(tenant_context, "async_session", sessionmaker)
    monkeypatch.setattr(database, "async_session", sessionmaker)
    tables = (
        Factory, ProductLine, RoleDefinition, RolePermission, User, UserRefreshSession, UserFactory, UserProductLine,
        Supplier, SupplierPPAPSubmission, SupplierPPAPElement, AuditLog,
    )
    tenants = []
    records = []
    factory_id = uuid4()
    try:
        async with sessionmaker() as setup:
            for namespace in ("a", "b"):
                slug = f"ppap16{namespace}{uuid4().hex[:7]}"
                tenant = Tenant(
                    slug=slug, subdomain=slug, name=slug, schema_name=slug_to_schema_name(slug), status="active",
                )
                tenants.append(tenant)
                setup.add(tenant)
                await setup.flush()
                await setup.execute(text(f'CREATE SCHEMA "{tenant.schema_name}"'))
                for model in tables:
                    table = model.__tablename__
                    await setup.execute(text(
                        f'CREATE TABLE "{tenant.schema_name}"."{table}" (LIKE public."{table}" INCLUDING DEFAULTS)'
                    ))
                await setup.execute(text(set_search_path_sql(tenant.schema_name).replace("SET ", "SET LOCAL ", 1)))
                setup.add(Factory(id=factory_id, code="P16", name="苏州工厂"))
                line = ProductLine(code="PV42", name="泵阀线", factory_id=factory_id)
                setup.add(line)
                await setup.flush()
                actor = await add_actor(setup, "manager", PermissionLevel.APPROVE, line)
                submission, evidence = await add_submission(setup, line, actor)
                records.append((tenant, actor, submission, evidence))
                await setup.execute(text("SET LOCAL search_path TO public"))
            await setup.commit()

        yield records
    finally:
        async with sessionmaker() as cleanup:
            for tenant in tenants:
                await cleanup.execute(text(f'DROP SCHEMA IF EXISTS "{tenant.schema_name}" CASCADE'))
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant.id))
            await cleanup.commit()


async def test_ppap16_tenant_boundary_applies_to_listing_details_and_attachment_writes(tenant_submissions, sessionmaker):
    (tenant_a, user_a, submission_a, evidence_a), (tenant_b, user_b, submission_b, _) = tenant_submissions

    def tenant_headers(tenant, user, *, requested=None):
        token = tenant_employee_token(str(user.user_id), str(tenant.id), str(user.role_id))
        return {"Authorization": f"Bearer {token}", "X-Tenant-ID": (requested or tenant).slug}

    url = f"{PATH}/{submission_a.submission_id}"
    headers_a = tenant_headers(tenant_a, user_a)
    headers_b = tenant_headers(tenant_b, user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = details(await client.get(url, headers=headers_a))
        listed = details(await client.get(PATH, headers=headers_b))
        assert [item["submission_id"] for item in listed["items"]] == [str(submission_b.submission_id)]

        detail = await client.get(url, headers=headers_b)
        attachment = await client.put(f"{url}/elements/{evidence_a.element_id}", headers=headers_b, json={
            "file_url": "/other/psw.pdf",
        })
        wrong_tenant = await client.get(url, headers=tenant_headers(tenant_a, user_a, requested=tenant_b))
        assert (detail.status_code, attachment.status_code, wrong_tenant.status_code) == (404, 404, 403)
        assert details(await client.get(url, headers=headers_a)) == before

    async with sessionmaker() as reader:
        await reader.execute(text(set_search_path_sql(tenant_a.schema_name).replace("SET ", "SET LOCAL ", 1)))
        _, current, audits = await stored_state(reader, submission_a, evidence_a)
    assert current.file_url == evidence_a.file_url and audits == set()


async def test_ppap16_supplier_must_cover_the_target_line_before_creation(db, scope, send):
    users, lines = scope
    users["creator"] = await add_actor(db, "creator", PermissionLevel.CREATE, lines["pump"])
    other, _ = await add_submission(db, lines["other_line"], users["other_line"])
    foreign, _ = await add_submission(db, lines["other_factory"], users["other_factory"])
    supplier = await db.get(Supplier, other.supplier_id)
    supplier.product_scope = lines["other_line"].code
    await db.flush()
    part_no = f"PV42-{uuid4().hex[:8]}"
    payload = {"part_no": part_no, "part_name": "泵体", "product_line_code": lines["pump"].code}
    denied = [await send("creator", "POST", PATH, json=payload | {"supplier_id": str(identity)})
              for identity in (supplier.supplier_id, foreign.supplier_id, uuid4())]
    assert all(reply.status_code == 400 for reply in denied)
    assert len({reply.text for reply in denied}) == 1
    assert not await db.scalar(select(SupplierPPAPSubmission.submission_id).where(
        SupplierPPAPSubmission.part_no == part_no,
    ))
    assert not await db.scalar(select(AuditLog.log_id).where(
        AuditLog.operated_by == users["creator"].user_id, AuditLog.table_name == "supplier_ppap_submissions",
    ))
    supplier.product_scope = lines["pump"].code
    await db.flush()
    created = details(await send("creator", "POST", PATH, json=payload | {"supplier_id": str(supplier.supplier_id)}))
    assert created["supplier_name"] == supplier.name and created["supplier_no"] == supplier.supplier_no


async def test_ppap16_supplier_scope_limits_a_draft_move_even_with_both_lines(db, scope, send):
    users, lines = scope
    user = users["engineer"]
    target = lines["other_line"].code
    db.add(UserProductLine(user_id=user.user_id, product_line_code=target))
    submission, evidence = await add_submission(db, lines["pump"], user)
    supplier = await db.get(Supplier, submission.supplier_id)
    supplier.product_scope = lines["pump"].code
    await db.flush()
    before = await stored_state(db, submission, evidence)
    url = f"{PATH}/{submission.submission_id}"
    payload = {"product_line_code": target, "customer_name": "其他客户"}
    denied = await send("engineer", "PUT", url, json=payload)
    assert (denied.status_code, await stored_state(db, submission, evidence)) == (400, before)
    supplier.product_scope = None
    await db.flush()
    moved = details(await send("engineer", "PUT", url, json=payload))
    assert moved["product_line_code"] == target


async def test_ppap16_supplier_with_restricted_scope_cannot_bind_an_unassigned_draft(db, scope):
    from app.services import ppap_service

    users, lines = scope
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"])
    supplier = await db.get(Supplier, submission.supplier_id)
    supplier.product_scope = lines["pump"].code
    await db.flush()
    before = await stored_state(db, submission, evidence)
    with pytest.raises(ValueError, match="供应商"):
        await ppap_service.update_ppap(db, submission, user_id=users["engineer"].user_id, product_line_code=None)
    with pytest.raises(ValueError, match="供应商"):
        await ppap_service.create_ppap(
            db, supplier_id=supplier.supplier_id, factory_id=supplier.factory_id,
            user_id=users["engineer"].user_id, part_no="PV42", part_name="泵体",
        )
    assert await stored_state(db, submission, evidence) == before


@pytest.mark.parametrize("outside", ["other_line", "other_factory"])
async def test_ppap16_supplier_scope_change_quarantines_historical_references(db, scope, send, outside):
    users, lines = scope
    submission, evidence = await add_submission(db, lines["pump"], users["engineer"])
    supplier = await db.get(Supplier, submission.supplier_id)
    supplier.factory_id = lines[outside].factory_id
    supplier.product_scope = lines[outside].code if outside == "other_line" else None
    await db.flush()
    before = await stored_state(db, submission, evidence)
    url = f"{PATH}/{submission.submission_id}"
    listing = details(await send("viewer", "GET", PATH, params={"supplier_id": str(submission.supplier_id)}))
    assert (listing["total"], listing["items"]) == (0, [])
    assert (await send("viewer", "GET", url)).status_code == 404
    assert (await send("engineer", "PUT", url, json={"notes": "不可见"})).status_code == 404
    assert await stored_state(db, submission, evidence) == before


async def test_ppap16_supplier_change_during_creation_is_checked_under_lock(mig_db_url):
    from app.services import ppap_service

    engine = create_async_engine(mig_db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as setup:
            factory = Factory(code="P16-RACE", name="苏州工厂")
            setup.add(factory)
            await setup.flush()
            line = ProductLine(code="P16-A", name="泵阀线", factory_id=factory.id)
            other = ProductLine(code="P16-B", name="其他线", factory_id=factory.id)
            setup.add_all([line, other])
            await setup.flush()
            user = await add_actor(setup, "creator", PermissionLevel.CREATE, line)
            submission, _ = await add_submission(setup, line, user)
            await setup.commit()

        tag = f"ppap16-{uuid4().hex[:8]}"
        async with sessions() as writer, sessions() as locker:
            await writer.execute(text("SELECT set_config('application_name', :tag, true)"), {"tag": tag})
            cached = await writer.get(Supplier, submission.supplier_id)
            supplier = await locker.get(Supplier, submission.supplier_id, with_for_update=True)
            supplier.product_scope = other.code
            await locker.flush()
            task = asyncio.create_task(ppap_service.create_ppap(
                writer, supplier_id=cached.supplier_id, factory_id=factory.id, product_line_code=line.code,
                user_id=user.user_id, part_no="PV42-RACE", part_name="泵体",
            ))
            try:
                await asyncio.wait_for(wait_until_decisions_overlap(sessions, tag, [task]), timeout=10)
            finally:
                await locker.commit()
                result, = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(result, ValueError) and "供应商" in str(result)

        async with sessions() as observer:
            assert not await observer.scalar(select(SupplierPPAPSubmission.submission_id).where(
                SupplierPPAPSubmission.part_no == "PV42-RACE",
            ))
    finally:
        await engine.dispose()
