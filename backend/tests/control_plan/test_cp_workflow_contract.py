"""CP-01/02/05–10 via the existing Control Plan HTTP surface."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import settings
from app.core.tenant_context import TenantContextMiddleware
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.schemas.control_plan import ControlPlanUpdate
from app.services.control_plan_service import update_control_plan
from app.services.version_service import create_fmea_version
from tests.control_plan.cp_contract_data import body, plan_items, saved_state
from tests.fmea.pfmea_contract_data import pump_graph

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
SCOPE_REJECTED = (403, 404)
INVALID = (400, 409, 422)


def route(plan):
    return f"/control-plans/{plan.cp_id}"


@pytest.fixture
async def approved_pfmea(db, lines, actors):
    async def create(scope="pump"):
        line = lines[scope]
        source = FMEADocument(
            document_no=f"PFMEA-CP-{uuid4().hex[:8]}",
            title="PV-42 泵体密封装配",
            fmea_type="PFMEA",
            factory_id=line.factory_id,
            product_line_code=line.code,
            graph_data=pump_graph(),
            status="approved",
            created_by=actors["engineer"].user_id,
            approved_by=actors["manager"].user_id,
        )
        db.add(source)
        await db.flush()
        version = await create_fmea_version(db, source, "approve", "批准 V1", actors["manager"].user_id)
        return source, version

    return create


async def assert_release_rejected(db, request_as, plan, *hints):
    # Release must still reject incomplete migrated pending-review data, even
    # where the product has no public submission operation to test yet.
    before = await saved_state(db, plan)
    response = await request_as("manager", "POST", route(plan) + "/approve")
    after = await saved_state(db, plan)
    assert response.status_code in INVALID and after == before, (
        f"Expected rejection with no writes, got HTTP {response.status_code}, status {before[0]} → {after[0]}"
    )
    details = response.text.casefold()
    for alternatives in hints:
        assert any(value.casefold() in details for value in alternatives), response.text


async def test_cp01_incomplete_manual_draft_round_trips_without_release(db, request_as, lines):
    document_no = f"CP-PV42-{uuid4().hex[:8]}"
    response = await request_as(
        "engineer",
        "POST",
        "/control-plans",
        json={
            "document_no": document_no,
            "title": "泵体装配草稿",
            "part_no": "PV-42",
            "product_line_code": lines["pump"].code,
        },
    )
    plan = await db.scalar(select(ControlPlan).where(ControlPlan.document_no == document_no))
    assert plan is not None, f"Draft create failed with HTTP {response.status_code}"
    path = route(plan)
    reopened = body(await request_as("engineer", "GET", path))
    assert reopened["status"] == "draft"
    assert reopened["part_no"] == "PV-42" and reopened["drawing_rev"] is None
    assert reopened["fmea_ref_id"] is None
    assert reopened["approved_by"] is None and reopened["approved_at"] is None
    assert reopened["items"] == []
    assert body(await request_as("engineer", "GET", path + "/versions"))["items"] == []
    assert response.status_code == 201, f"HTTP {response.status_code} despite persisted draft"
    assert response.json()["cp_id"] == reopened["cp_id"]


@pytest.mark.parametrize(
    ("field", "hint"),
    [
        ("part_no", ("零件", "part_no")),
        ("drawing_rev", ("图纸", "工程变更", "drawing_rev")),
        ("core_group", ("团队", "小组", "core_group")),
    ],
)
async def test_cp01_pending_plan_cannot_release_with_missing_header(
    db,
    request_as,
    make_plan,
    approved_pfmea,
    field,
    hint,
):
    source, version = await approved_pfmea()
    plan = await make_plan(
        status="review",
        fmea_ref_id=source.fmea_id,
        source_fmea_version_id=version.version_id,
        **{field: None},
    )
    await assert_release_rejected(db, request_as, plan, hint)


@pytest.mark.parametrize("phase", ["sample", "trial", "production"])
async def test_cp02_phase_round_trips_in_list_detail_and_version(request_as, make_plan, phase):
    plan = await make_plan(status="approved", phase=phase)
    listing = body(await request_as("viewer", "GET", "/control-plans"))
    found = next(entry for entry in listing["items"] if entry["cp_id"] == str(plan.cp_id))
    assert found["phase"] == phase
    assert body(await request_as("viewer", "GET", route(plan)))["phase"] == phase
    version = body(await request_as("viewer", "GET", route(plan) + "/versions/1/0"))
    assert version["header_snapshot"]["phase"] == phase


@pytest.mark.parametrize(
    ("field", "hint"),
    [
        ("step_no", ("工序", "step_no")),
        ("process_characteristic", ("特性", "characteristic")),
        ("specification_tolerance", ("规范", "公差", "specification")),
        ("evaluation_method", ("测量", "检查", "evaluation")),
        ("sample_size", ("样本量", "sample_size")),
        ("sample_frequency", ("频次", "频率", "frequency")),
        ("control_method", ("控制方法", "control_method")),
    ],
)
async def test_cp05_pending_plan_cannot_release_without_executable_control(
    db,
    request_as,
    make_plan,
    approved_pfmea,
    field,
    hint,
):
    source, version = await approved_pfmea()
    items = plan_items()
    items[1][field] = None
    plan = await make_plan(
        status="review",
        items=items,
        fmea_ref_id=source.fmea_id,
        source_fmea_version_id=version.version_id,
    )
    await assert_release_rejected(db, request_as, plan, hint, ("PC-20", "导向套定位间隙"))


@pytest.mark.parametrize("reaction", [None, "通知质量"], ids=["empty", "notification-only"])
async def test_cp06_reaction_plan_has_actions_and_restart_conditions(
    db,
    request_as,
    make_plan,
    approved_pfmea,
    reaction,
):
    source, version = await approved_pfmea()
    items = plan_items()
    items[0]["reaction_plan"] = reaction
    plan = await make_plan(
        status="review",
        items=items,
        fmea_ref_id=source.fmea_id,
        source_fmea_version_id=version.version_id,
    )
    await assert_release_rejected(db, request_as, plan, ("reaction", "反应计划"), ("SC-20", "密封圈装配到位"))


@pytest.mark.parametrize("fault", ["missing-row", "downgraded", "wrong-operation"])
async def test_cp07_special_characteristic_cannot_drop_out_of_release(
    db,
    request_as,
    make_plan,
    approved_pfmea,
    fault,
):
    source, version = await approved_pfmea()
    items = plan_items()
    if fault == "missing-row":
        items.pop(0)
    elif fault == "downgraded":
        items[0]["special_class"] = None
    else:
        items[0].update(step_no="OP10", process_name="来料准备", source_fmea_node_id="op10")
    plan = await make_plan(
        status="review",
        items=items,
        fmea_ref_id=source.fmea_id,
        source_fmea_version_id=version.version_id,
    )
    await assert_release_rejected(db, request_as, plan, ("SC-20", "密封圈装配到位", "特殊特性"))


async def test_cp08_read_only_list_keeps_both_factory_and_product_line_scope(request_as, make_plan):
    own = await make_plan(status="approved")
    outside_line = await make_plan("other_line", status="approved")
    outside_factory = await make_plan("other_plant", status="approved")
    listing = body(await request_as("viewer", "GET", "/control-plans"))
    visible = {row["cp_id"] for row in listing["items"]}
    assert str(own.cp_id) in visible
    assert {str(outside_line.cp_id), str(outside_factory.cp_id)}.isdisjoint(visible)
    assert body(await request_as("viewer", "GET", route(own)))["document_no"] == own.document_no


@pytest.mark.parametrize(
    ("scope", "state", "actor", "method", "suffix", "payload", "expected"),
    [
        ("pump", "draft", "viewer", "PUT", "", {"title": "改标题"}, (403,)),
        ("pump", "review", "viewer", "POST", "/approve", None, (403,)),
        ("other_line", "approved", "engineer", "GET", "", None, SCOPE_REJECTED),
        ("other_line", "draft", "engineer", "PUT", "", {"title": "改标题"}, SCOPE_REJECTED),
        ("other_line", "approved", "engineer", "GET", "/versions", None, SCOPE_REJECTED),
        ("other_line", "approved", "engineer", "GET", "/versions/1/0", None, SCOPE_REJECTED),
        ("other_line", "review", "manager", "POST", "/approve", None, SCOPE_REJECTED),
        ("other_plant", "approved", "engineer", "GET", "", None, SCOPE_REJECTED),
        ("other_plant", "draft", "engineer", "PUT", "", {"title": "改标题"}, SCOPE_REJECTED),
        ("other_plant", "approved", "engineer", "GET", "/versions/1/0", None, SCOPE_REJECTED),
    ],
)
async def test_cp08_direct_endpoints_enforce_role_and_scope(
    db,
    request_as,
    make_plan,
    scope,
    state,
    actor,
    method,
    suffix,
    payload,
    expected,
):
    plan = await make_plan(scope, status=state)
    before = await saved_state(db, plan)
    response = await request_as(actor, method, route(plan) + suffix, json=payload)
    after = await saved_state(db, plan)
    assert response.status_code in expected and after == before, (
        f"Expected rejection with no writes, got HTTP {response.status_code}, "
        f"status {before[0]} → {after[0]}, state changed: {before != after}"
    )


@pytest.mark.parametrize("suffix", ["/sync-preview", "/sync-from-fmea"])
async def test_cp08_sync_cannot_open_another_product_lines_plan(
    db,
    request_as,
    make_plan,
    approved_pfmea,
    suffix,
):
    source, version = await approved_pfmea("other_line")
    plan = await make_plan("other_line", fmea_ref_id=source.fmea_id, source_fmea_version_id=version.version_id)
    before = await saved_state(db, plan)
    if suffix == "/sync-preview":
        response = await request_as("engineer", "GET", route(plan) + suffix)
    else:
        response = await request_as(
            "engineer",
            "POST",
            route(plan) + suffix,
            json={
                "source_fmea_version_id": str(version.version_id),
                "expected_lock_version": plan.lock_version,
                "preview_digest": "digest-from-another-scope",
                "selected_candidate_keys": ["candidate-from-another-scope"],
            },
        )
    after = await saved_state(db, plan)
    assert response.status_code in SCOPE_REJECTED and after == before, (
        f"Expected scope rejection, got HTTP {response.status_code}, state changed: {before != after}"
    )


async def test_cp08_foreign_tenant_token_cannot_read_approval_snapshot(db, request_as, make_plan, monkeypatch):
    plan = await make_plan(status="approved")
    before = await saved_state(db, plan)
    tenant = SimpleNamespace(id=uuid4(), slug="plant-b", status="active", schema_name="tenant_plant_b", generation=1)

    async def resolve_slug(_middleware, slug):
        assert slug == "plant-b"
        return tenant

    monkeypatch.setattr(settings, "TENANT_MODE", "dev")
    monkeypatch.setattr(TenantContextMiddleware, "_resolve_by_slug", resolve_slug)
    response = await request_as(
        "viewer",
        "GET",
        route(plan) + "/versions/1/0",
        claims={"tenant_id": str(uuid4())},
        headers={"X-Tenant-ID": "plant-b"},
    )
    assert response.status_code == 403, response.text
    assert "tenant mismatch" in response.text.lower()
    assert await saved_state(db, plan) == before


async def test_cp09_direct_draft_approval_cannot_skip_review(db, request_as, make_plan, approved_pfmea):
    source, version = await approved_pfmea()
    plan = await make_plan(fmea_ref_id=source.fmea_id, source_fmea_version_id=version.version_id)
    await assert_release_rejected(db, request_as, plan, ("评审", "审核", "review", "submit"))


async def test_cp09_saved_draft_submits_with_source_version_and_manager_can_approve(
    db, request_as, make_plan, approved_pfmea,
):
    source, version = await approved_pfmea()
    plan = await make_plan(fmea_ref_id=source.fmea_id)
    path = route(plan)

    submitted = body(await request_as("engineer", "POST", path + "/submit"))
    assert submitted["status"] == "review"
    assert submitted["approved_by"] is None
    history = body(await request_as("viewer", "GET", path + "/versions"))
    (submission,) = history["items"]
    assert submission["change_type"] == "submit"
    assert submission["source_fmea_version_id"] == str(version.version_id)
    saved = await saved_state(db, plan)
    again = await request_as("engineer", "POST", path + "/submit")
    assert again.status_code in INVALID and await saved_state(db, plan) == saved

    approved = body(await request_as("manager", "POST", path + "/approve"))
    assert approved["status"] == "approved" and approved["approved_by"]
    released = body(await request_as("viewer", "GET", path + "/versions/1/0"))
    assert released["source_fmea_version_id"] == str(version.version_id)


@pytest.mark.parametrize(
    ("actor", "method", "suffix", "payload", "expected"),
    [
        ("engineer", "POST", "/approve", None, (403,)),
        ("engineer", "PUT", "", {"title": "直接改单"}, INVALID),
    ],
)
async def test_cp09_pending_review_cannot_be_edited_or_approved_by_engineer(
    db,
    request_as,
    make_plan,
    actor,
    method,
    suffix,
    payload,
    expected,
):
    plan = await make_plan(status="review")
    before = await saved_state(db, plan)
    response = await request_as(actor, method, route(plan) + suffix, json=payload)
    after = await saved_state(db, plan)
    assert response.status_code in expected and after == before, (
        f"Expected rejection with no writes, got HTTP {response.status_code}, "
        f"status {before[0]} → {after[0]}, state changed: {before != after}"
    )


async def test_cp09_manager_approval_keeps_executable_content_and_audit(
    db,
    request_as,
    make_plan,
    approved_pfmea,
    actors,
):
    source, version = await approved_pfmea()
    plan = await make_plan(status="review", fmea_ref_id=source.fmea_id, source_fmea_version_id=version.version_id)
    response = await request_as("manager", "POST", route(plan) + "/approve")
    reviewed = body(await request_as("viewer", "GET", route(plan)))
    assert reviewed["status"] == "approved"
    assert reviewed["approved_by"] == str(actors["manager"].user_id)
    assert reviewed["approved_at"]
    release = body(await request_as("viewer", "GET", route(plan) + "/versions/1/0"))
    assert release["source_fmea_version_id"] == str(version.version_id)
    rows = {row["characteristic_no"]: row for row in release["items_snapshot"]}
    assert rows["PC-20"]["specification_tolerance"] == "≤ 0.10 mm"
    assert rows["SC-20"]["special_class"] == "SC"
    audit = await db.scalar(select(AuditLog).where(AuditLog.record_id == plan.cp_id, AuditLog.action == "APPROVE"))
    assert audit is not None
    assert audit.operated_by == actors["manager"].user_id
    assert response.status_code == 200, f"HTTP {response.status_code} despite approved plan and audit"


async def test_cp10_approved_version_stays_unchanged_after_direct_edit(db, request_as, make_plan):
    plan = await make_plan(status="approved")
    before = await saved_state(db, plan)
    snapshot_path = route(plan) + "/versions/1/0"
    version = body(await request_as("viewer", "GET", snapshot_path))
    response = await request_as("engineer", "PUT", route(plan), json={"title": "不能直接改 V1"})
    assert response.status_code in INVALID, response.status_code
    assert await saved_state(db, plan) == before
    assert body(await request_as("viewer", "GET", snapshot_path)) == version


async def test_cp10_stale_draft_save_is_rejected(db, request_as, make_plan, actors):
    plan = await make_plan()
    old_lock = plan.lock_version
    # Use the real save service for the first writer, then exercise the public
    # request for the stale writer. Creating the first edit through the service
    # keeps the conflict check independent of response serialization.
    await update_control_plan(
        db,
        plan,
        ControlPlanUpdate(title="第一人修改", lock_version=old_lock),
        actors["engineer"].user_id,
    )
    response = await request_as(
        "colleague",
        "PUT",
        route(plan),
        json={"title": "旧页面修改", "lock_version": old_lock},
    )
    assert response.status_code == 409, response.text
    reopened = body(await request_as("colleague", "GET", route(plan)))
    assert reopened["title"] == "第一人修改"


async def test_cp10_revision_and_return_keep_the_prior_release_until_reapproval(db, request_as, make_plan):
    plan = await make_plan(status="review")
    path = route(plan)
    v1_plan = body(await request_as("manager", "POST", path + "/approve"))
    old_version = body(await request_as("viewer", "GET", path + "/versions/1/0"))
    original_file = await request_as("viewer", "GET", path + "/export?published=true")
    assert original_file.status_code == 200

    await db.refresh(plan, ["items"])
    plan.drawing_rev = "旧流程曾直接修改"
    plan.items[0].control_method = "旧流程曾直接修改"
    await db.flush()

    assert (await request_as("viewer", "POST", path + "/revise", json={"reason": "图纸更新"})).status_code == 403
    assert (await request_as("outsider", "POST", path + "/revise", json={"reason": "跨线修订"})).status_code in SCOPE_REJECTED
    assert (await request_as("engineer", "POST", path + "/revise", json={"reason": "  "})).status_code == 422
    draft = body(await request_as("engineer", "POST", path + "/revise", json={"reason": "图纸更新"}))
    assert (draft["cp_id"], draft["status"], draft["version"], draft["approved_at"]) == (
        v1_plan["cp_id"], "draft", 2, v1_plan["approved_at"],
    )
    assert draft["drawing_rev"] == old_version["header_snapshot"]["drawing_rev"]
    assert {row["item_id"]: row["control_method"] for row in draft["items"]} == {
        row["item_id"]: row["control_method"] for row in old_version["items_snapshot"]
    }
    revision = body(await request_as("viewer", "GET", path + "/versions/1/1"))
    assert revision["change_type"] == "revision" and revision["change_summary"] == "图纸更新"
    assert revision["header_snapshot"]["revision_base_version_id"] == old_version["version_id"]
    assert (await request_as("colleague", "POST", path + "/revise", json={"reason": "重复修订"})).status_code == 409

    saved = body(await request_as("engineer", "PUT", path, json={"drawing_rev": "C", "lock_version": draft["lock_version"]}))
    assert saved["drawing_rev"] == "C"
    assert (await request_as("viewer", "GET", path + "/export?published=true")).content == original_file.content
    assert (await request_as("manager", "DELETE", path)).status_code == 409
    body(await request_as("engineer", "POST", path + "/submit"))
    assert (await request_as("viewer", "GET", path + "/export?published=true")).content == original_file.content
    assert (await request_as("engineer", "POST", path + "/return", json={"reason": "确认图纸"})).status_code == 403
    returned = body(await request_as("manager", "POST", path + "/return", json={"reason": "确认图纸"}))
    assert returned["status"] == "draft"
    event = await db.scalar(select(AuditLog).where(AuditLog.record_id == plan.cp_id, AuditLog.action == "RETURN"))
    assert event.changed_fields["reason"] == "确认图纸"

    body(await request_as("engineer", "POST", path + "/submit"))
    latest = body(await request_as("manager", "POST", path + "/approve"))
    assert (latest["status"], latest["version"]) == ("approved", 2)
    release = body(await request_as("viewer", "GET", path + "/versions/2/0"))
    assert release["header_snapshot"]["approved_by"] == latest["approved_by"]
    assert release["header_snapshot"]["drawing_rev"] == "C"
    assert (await request_as("viewer", "GET", path + "/export?published=true")).content != original_file.content
    assert body(await request_as("viewer", "GET", path + "/versions/1/0")) == old_version


async def test_cp10_approved_status_without_a_release_cannot_start_revision(db, request_as, make_plan):
    plan = await make_plan()
    plan.status = "approved"
    await db.flush()
    response = await request_as("engineer", "POST", route(plan) + "/revise", json={"reason": "修订旧数据"})
    assert response.status_code == 409
    assert "快照" in response.text
    await db.refresh(plan)
    assert plan.status == "approved"
