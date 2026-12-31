"""Database-backed checks at the special-characteristic / FMEA boundary."""
import uuid

import pytest
from sqlalchemy import func, select, update

from app.core.permissions import Module, PermissionLevel
from app.models.audit import AuditLog
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.models.special_characteristic import SpecialCharacteristic

pytestmark = pytest.mark.asyncio
BASE = "/api/special-characteristics"


async def permission(db, user, module, level):
    await db.execute(update(RolePermission).where(
        RolePermission.role_id == user.role_id, RolePermission.module == module.value,
    ).values(permission_level=level.value))


async def source(db, factory, *, foreign=False, line="DC-DC-100", kind="PFMEA"):
    if foreign:
        factory = Factory(code=uuid.uuid4().hex[:10], name="Other")
        db.add(factory)
        await db.flush()
    doc = FMEADocument(
        document_no=uuid.uuid4().hex, title="Controlled", factory_id=factory.id, product_line_code=line,
        fmea_type=kind, status="approved", version=7, lock_version=8,
        graph_data={"nodes": [{"id": "node", "classification": "CC"}], "edges": []},
    )
    db.add(doc)
    await db.flush()
    return doc


def payload(doc):
    return {"sc_name": "Gauge", "sc_type": "CC", "source_fmea_id": str(doc.fmea_id), "source_node_id": "node"}


@pytest.mark.parametrize("reason", ["factory", "line", "node", "missing", "type", "permission"])
async def test_create_rejects_invalid_source_before_persisting(db, admin_client, admin_user, default_factory, reason):
    doc = await source(db, default_factory, foreign=reason == "factory", line="other" if reason == "line" else "DC-DC-100")
    data = payload(doc)
    if reason == "permission":
        await permission(db, admin_user, Module.FMEA, PermissionLevel.NONE)
    elif reason == "node":
        data["source_node_id"] = "absent"
    elif reason == "missing":
        data.pop("source_node_id")
    elif reason == "type":
        data["source_type"] = "DFMEA"
    response = await admin_client.post(f"{BASE}/create", json=data)
    assert response.status_code == (403 if reason == "permission" else 404), response.text
    assert not await db.scalar(select(func.count()).select_from(SpecialCharacteristic).where(
        SpecialCharacteristic.source_fmea_id == doc.fmea_id,
    ))


@pytest.mark.parametrize("kind", ["PFMEA", "DFMEA"])
async def test_delete_only_removes_characteristic_and_audits_it(db, admin_client, admin_user, default_factory, kind):
    doc = await source(db, default_factory, kind=kind)
    await permission(db, admin_user, Module.FMEA, PermissionLevel.VIEW)
    response = await admin_client.post(f"{BASE}/create", json=payload(doc))
    assert response.status_code == 201, response.text
    assert response.json()["source_type"] == kind
    sc_id = uuid.UUID(response.json()["sc_id"])
    await permission(db, admin_user, Module.FMEA, PermissionLevel.NONE)
    response = await admin_client.delete(f"{BASE}/{sc_id}")
    assert response.status_code == 200, response.text
    assert await db.get(SpecialCharacteristic, sc_id) is None
    await db.refresh(doc)
    assert doc.graph_data["nodes"][0]["classification"] == "CC"
    assert (doc.status, doc.version, doc.lock_version) == ("approved", 7, 8)
    actions = await db.scalars(select(AuditLog.action).where(
        AuditLog.record_id == sc_id, AuditLog.operated_by == admin_user.user_id,
    ))
    assert sorted(actions) == ["CREATE", "DELETE"]


@pytest.mark.parametrize("foreign_child", [True, False])
async def test_historical_cross_factory_link_never_modifies_fmea(db, admin_client, default_factory, foreign_child):
    doc = await source(db, default_factory, foreign=True)
    sc = SpecialCharacteristic(
        sc_code=uuid.uuid4().hex, sc_name="legacy", sc_type="CC", source_type=doc.fmea_type,
        source_fmea_id=doc.fmea_id, source_node_id="node", product_line_code=doc.product_line_code,
        factory_id=doc.factory_id if foreign_child else default_factory.id,
    )
    db.add(sc)
    await db.flush()
    response = await admin_client.delete(f"{BASE}/{sc.sc_id}")
    assert response.status_code == (404 if foreign_child else 200), response.text
    assert (await db.get(SpecialCharacteristic, sc.sc_id) is not None) == foreign_child
    await db.refresh(doc)
    assert doc.graph_data["nodes"][0]["classification"] == "CC"
    assert (doc.status, doc.version, doc.lock_version) == ("approved", 7, 8)


async def test_manual_characteristic_without_fmea_needs_no_fmea_access(db, admin_client, admin_user):
    await permission(db, admin_user, Module.FMEA, PermissionLevel.NONE)
    response = await admin_client.post(f"{BASE}/create", json={"sc_type": "SC", "sc_name": "Local"})
    assert response.status_code == 201, response.text
    assert response.json()["source_fmea_id"] is None
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.VIEW)
    denied = await admin_client.delete(f"{BASE}/{response.json()['sc_id']}")
    assert denied.status_code == 403


async def linked_draft(db, admin_client, default_factory):
    from app.models.control_plan import ControlPlan, ControlPlanItem

    doc = await source(db, default_factory)
    response = await admin_client.post(f"{BASE}/create", json=payload(doc))
    assert response.status_code == 201, response.text
    sc = await db.get(SpecialCharacteristic, uuid.UUID(response.json()["sc_id"]))
    plan = ControlPlan(document_no=uuid.uuid4().hex, title="OP10", fmea_ref_id=doc.fmea_id,
                       factory_id=doc.factory_id, product_line_code=doc.product_line_code)
    db.add(plan)
    await db.flush()
    row = ControlPlanItem(cp_id=plan.cp_id, factory_id=plan.factory_id, source_fmea_node_id="node",
                          special_class="SC", step_no="10")
    db.add(row)
    await db.flush()
    return doc, sc, plan, row


async def test_extract_requires_live_fmea_view_and_rejects_after_revocation(db, admin_client, admin_user, default_factory):
    doc = await source(db, default_factory)
    doc.graph_data = {"nodes": [{"id": "node", "name": "A", "classification": "CC"}], "edges": []}
    await db.flush()
    await permission(db, admin_user, Module.FMEA, PermissionLevel.VIEW)
    endpoint = f"{BASE}/sync-from-fmea/{doc.fmea_id}"
    assert (await admin_client.post(endpoint)).status_code == 200
    sc = await db.scalar(select(SpecialCharacteristic).where(SpecialCharacteristic.source_fmea_id == doc.fmea_id))
    assert sc.sc_name == "A"
    await permission(db, admin_user, Module.FMEA, PermissionLevel.NONE)
    doc.graph_data = {"nodes": [{"id": "node", "name": "B", "classification": "SC"}], "edges": []}
    await db.flush()
    assert (await admin_client.post(endpoint)).status_code == 403
    await db.refresh(sc)
    assert (sc.sc_name, sc.sc_type) == ("A", "CC")
    for suffix in (f"/{sc.sc_id}", "/list", "/matrix", f"/traceability/{sc.sc_id}"):
        response = await admin_client.get(BASE + suffix)
        assert response.status_code == 200
        assert str(doc.fmea_id) not in response.text and doc.document_no not in response.text


@pytest.mark.parametrize(("module", "level"), [
    (Module.PLANNING, PermissionLevel.NONE), (Module.PLANNING, PermissionLevel.CREATE),
    (Module.FMEA, PermissionLevel.NONE), (Module.SPECIAL_CHARACTERISTIC, PermissionLevel.VIEW),
])
async def test_draft_sync_refuses_incomplete_grants_before_writes(
    db, admin_client, admin_user, default_factory, module, level,
):
    _, sc, plan, row = await linked_draft(db, admin_client, default_factory)
    await permission(db, admin_user, module, level)
    denied = await admin_client.post(f"{BASE}/sync-to-cp/{plan.cp_id}")
    assert denied.status_code == 403
    for obj in (plan, row, sc):
        await db.refresh(obj)
    assert (plan.lock_version, row.special_class, sc.cp_item_id) == (0, "SC", None)
    assert not await db.scalar(select(AuditLog).where(AuditLog.record_id == plan.cp_id))


async def test_authorized_draft_sync_versions_and_audits_only_actual_changes(db, admin_client, admin_user, default_factory):
    _, sc, plan, row = await linked_draft(db, admin_client, default_factory)
    await permission(db, admin_user, Module.PLANNING, PermissionLevel.EDIT)
    await permission(db, admin_user, Module.FMEA, PermissionLevel.VIEW)
    endpoint = f"{BASE}/sync-to-cp/{plan.cp_id}"
    for count in (1, 0):
        response = await admin_client.post(endpoint)
        assert response.status_code == 200, response.text
        assert response.json()["updated_count"] == count
        assert (plan.lock_version, row.special_class, sc.cp_item_id) == (1, "CC", row.item_id)
    audit = (await db.scalars(select(AuditLog).where(
        AuditLog.table_name == "control_plans", AuditLog.record_id == plan.cp_id,
    ))).one()
    assert audit.operated_by == admin_user.user_id and audit.action == "UPDATE"
    assert audit.changed_fields["special_class"] == [{"item_id": str(row.item_id), "before": "SC", "after": "CC"}]


@pytest.mark.parametrize("revoked", [Module.FMEA, Module.PLANNING, Module.SPC, Module.MSA])
async def test_trace_projects_only_independently_permitted_modules(db, admin_client, admin_user, default_factory, revoked):
    from app.models.bias import BiasResult, BiasStudy
    from app.models.spc import InspectionCharacteristic

    doc, sc, plan, row = await linked_draft(db, admin_client, default_factory)
    chart = InspectionCharacteristic(ic_code=uuid.uuid4().hex[:10], factory_id=doc.factory_id,
                                      product_line=doc.product_line_code, process_name="OP10",
                                      characteristic_name="chart", spec_upper=1, spec_lower=0, chart_type="Xbar-R",
                                      created_by_id=admin_user.user_id)
    study = BiasStudy(study_no=uuid.uuid4().hex[:10], title="study", characteristic_name=sc.sc_name,
                      reference_value=10, factory_id=doc.factory_id, product_line_code=doc.product_line_code,
                      created_by=admin_user.user_id)
    db.add_all([chart, study])
    await db.flush()
    db.add(BiasResult(study_id=study.study_id, factory_id=doc.factory_id, mean=10, bias=0, std_dev=0.1,
                      t_statistic=0, p_value=1, conclusion="acceptable"))
    row.spc_chart_id = chart.ic_id
    sc.cp_item_id, sc.msa_study_id, sc.msa_status = row.item_id, study.study_id, "PASS"
    await db.flush()
    endpoint = f"{BASE}/traceability/{sc.sc_id}"
    before = (await admin_client.get(endpoint)).json()
    assert before["fmea_source"]["fmea_id"] == str(doc.fmea_id)
    assert before["control_plan_items"][0]["cp_id"] == str(plan.cp_id)
    assert before["spc_characteristics"][0]["ic_id"] == str(chart.ic_id)
    assert before["msa_status"] == "acceptable"
    await permission(db, admin_user, revoked, PermissionLevel.NONE)
    after = (await admin_client.get(endpoint)).json()
    assert bool(after["fmea_source"]) == (revoked != Module.FMEA)
    assert bool(after["control_plan_items"]) == (revoked not in (Module.FMEA, Module.PLANNING))
    assert bool(after["spc_characteristics"]) == (revoked == Module.MSA)
    assert after["msa_status"] == ("PENDING" if revoked == Module.MSA else "acceptable")
    detail = (await admin_client.get(f"{BASE}/{sc.sc_id}")).json()
    assert bool(detail["msa_study_id"]) == (revoked != Module.MSA)
    assert bool(detail["cp_item_id"]) == (revoked != Module.PLANNING)
    assert bool(detail["source_fmea_id"]) == (revoked != Module.FMEA)


@pytest.mark.parametrize(("case", "expected"), [
    ("create", 403), ("edit", 200), ("line", 404), ("tenant", 404),
    ("submitted", 409), ("approved", 409), ("referenced", 409),
])
async def test_delete_policy_and_audit(db, admin_client, admin_user, other_admin_user, default_factory, case, expected):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.deps import get_request_scope
    from app.core.tenant_utils import set_search_path_sql
    from app.database import get_db
    from app.main import app
    from tests.conftest import _scope_for

    def characteristic(**kwargs):
        return SpecialCharacteristic(
            sc_code=uuid.uuid4().hex, sc_name="Gauge", sc_type="CC", source_type="PFMEA",
            source_node_id="", product_line_code="DC-DC-100", factory_id=default_factory.id,
            created_by=other_admin_user.user_id, **kwargs,
        )

    frozen = case in ("submitted", "approved")
    item = characteristic(is_safety_related=frozen, safety_approval_status=case if frozen else None)
    db.add(item)
    await db.flush()
    key = item.sc_id
    if case == "referenced":
        child = characteristic(parent_sc_id=key)
        db.add(child)
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC,
                     PermissionLevel.CREATE if case == "create" else PermissionLevel.EDIT)
    await db.flush()
    if case == "line":
        scope = _scope_for(admin_user, default_factory, [default_factory.id], "EXPLICIT", ["OTHER"])
        app.dependency_overrides[get_request_scope] = lambda: scope
    if case == "tenant":
        await db.execute(text("CREATE SCHEMA tenant_sc_restricted"))
        await db.execute(text("CREATE TABLE tenant_sc_restricted.special_characteristics (LIKE public.special_characteristics)"))
        await db.execute(text(set_search_path_sql("tenant_sc_restricted")))
    async with AsyncSession(bind=await db.connection(), join_transaction_mode="create_savepoint") as session:
        app.dependency_overrides[get_db] = lambda: session
        response = await admin_client.delete(f"{BASE}/{key}")
        assert response.status_code == expected, response.text
    if case == "tenant":
        await db.execute(text("SET LOCAL search_path TO public"))
    remains = await db.scalar(select(SpecialCharacteristic.sc_id).where(SpecialCharacteristic.sc_id == key))
    assert remains == (None if case == "edit" else key)
    actors = await db.scalars(select(AuditLog.operated_by).where(
        AuditLog.record_id == key, AuditLog.action == "DELETE", AuditLog.table_name == "special_characteristics",
    ))
    assert actors.all() == ([admin_user.user_id] if case == "edit" else [])
    if case == "referenced":
        await db.refresh(child)
        assert child.parent_sc_id == key


@pytest.mark.parametrize("status", ["submitted", "approved"])
async def test_reviewed_content_stays_frozen_until_authorized_cancel(
    db, admin_client, admin_user, default_factory, status,
):
    item = SpecialCharacteristic(
        sc_code=uuid.uuid4().hex, sc_name="Gauge", sc_type="CC", source_type="PFMEA",
        source_node_id="", product_line_code="DC-DC-100", factory_id=default_factory.id,
        spec_requirement="10 mm", msa_status="PASS", is_safety_suggested=True,
    )
    db.add(item)
    await db.flush()
    url = f"{BASE}/{item.sc_id}"
    submission = {"safety_regulation_ref": "SR-1", "safety_verification_method": "Measure"}
    assert (await admin_client.post(f"{url}/safety-submit", json=submission)).status_code == 200
    if status == "approved":
        decision = await admin_client.post(f"{url}/safety-approve", json={"comment": "Verified"})
        assert decision.status_code == 200
    await db.refresh(item)
    before = {column.name: getattr(item, column.name) for column in item.__table__.columns}
    actions = select(AuditLog.action).where(AuditLog.record_id == item.sc_id).order_by(AuditLog.action)
    history = list(await db.scalars(actions))
    changes = {"sc_name": "New", "spec_requirement": "20 mm", "sop_ref": "SOP-2",
               "msa_status": "FAIL", "is_supplier_shared": True, "supplier_code": "S1"}
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.EDIT)
    assert (await admin_client.put(url, json=changes)).status_code == 409
    assert (await admin_client.post(f"{url}/safety-cancel")).status_code == 403
    assert (await admin_client.post(f"{BASE}/msa-callback/{item.sc_id}?grr_percent=20")).status_code == 409
    # Legacy rows can still carry the suggestion flag after submission.
    for action in ("confirm", "dismiss"):
        assert (await admin_client.post(f"{url}/safety-{action}")).status_code == 409
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.APPROVE)
    assert (await admin_client.put(url, json=changes)).status_code == 409
    await db.refresh(item)
    assert {key: getattr(item, key) for key in before} == before
    assert list(await db.scalars(actions)) == history

    assert (await admin_client.post(f"{url}/safety-cancel")).status_code == 200
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.EDIT)
    assert (await admin_client.put(url, json=changes)).status_code == 200
    await db.refresh(item)
    assert item.safety_approval_status is item.safety_approved_at is item.safety_approved_by is None
    assert item.safety_approval_comment is None
    assert all(getattr(item, key) == value for key, value in changes.items())
    assert sorted(await db.scalars(actions)) == sorted([*history, "SAFETY_CANCEL", "UPDATE"])


@pytest.mark.parametrize("status", [None, "pending", "rejected"])
async def test_editable_characteristic_requires_edit_and_can_be_resubmitted(
    db, admin_client, admin_user, default_factory, status,
):
    item = SpecialCharacteristic(
        sc_code=uuid.uuid4().hex, sc_name="Gauge", sc_type="CC", source_type="PFMEA",
        source_node_id="", product_line_code="DC-DC-100", factory_id=default_factory.id,
        is_safety_related=status is not None, safety_approval_status="pending" if status else None,
    )
    db.add(item)
    await db.flush()
    url = f"{BASE}/{item.sc_id}"
    if status == "rejected":
        assert (await admin_client.post(f"{url}/safety-submit", json={
            "safety_regulation_ref": "SR-1", "safety_verification_method": "Check",
        })).status_code == 200
        assert (await admin_client.post(f"{url}/safety-reject", json={"comment": "Revise"})).status_code == 200
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.CREATE)
    assert (await admin_client.put(url, json={"sc_name": "No"})).status_code == 403
    await permission(db, admin_user, Module.SPECIAL_CHARACTERISTIC, PermissionLevel.EDIT)
    assert (await admin_client.put(url, json={"sc_name": "Changed"})).status_code == 200
    response = await admin_client.post(f"{url}/safety-submit", json={
        "safety_regulation_ref": "SR-2", "safety_verification_method": "Check",
    })
    assert response.status_code == 200
    assert response.json()["sc_name"] == "Changed"
    assert response.json()["safety_approval_status"] == "submitted"
    assert response.json()["safety_approval_comment"] is None
    assert response.json()["safety_approved_by"] is None
    assert response.json()["safety_approved_at"] is None
    if status == "rejected":
        rejection = await db.scalar(select(AuditLog).where(
            AuditLog.record_id == item.sc_id, AuditLog.action == "SAFETY_REJECT",
        ))
        assert rejection.changed_fields["comment"] == "Revise"
