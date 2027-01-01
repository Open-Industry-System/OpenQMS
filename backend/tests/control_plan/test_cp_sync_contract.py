"""CP-03/04/12/13: import and synchronize a PV-42 control plan through real API requests."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.cp_sync_outbox import CPSyncOutbox
from app.models.fmea import FMEADocument
from app.schemas.control_plan import ControlPlanUpdate
from app.services import control_plan_service, cp_sync_worker
from app.services.version_service import create_fmea_version
from tests.control_plan.cp_contract_data import body, plan_items, saved_state
from tests.fmea.pfmea_contract_data import (
    accepted_control,
    node,
    remove_node,
    structured_pump_graph,
    sync_payload,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
VALIDATION_ERRORS = {400, 409, 422}
ACCESS_ERRORS = {403, 404}


@pytest.fixture
async def make_fmea(db, lines, actors):
    async def create(*, scope="pump", status="approved", fmea_type="PFMEA", graph=None):
        line = lines[scope]
        doc = FMEADocument(
            document_no=f"{fmea_type}-CP-{uuid4().hex[:8]}",
            title="PV-42 泵体装配风险",
            status=status,
            fmea_type=fmea_type,
            product_line_code=line.code,
            factory_id=line.factory_id,
            graph_data=structured_pump_graph(include_op30=True) if graph is None else graph,
            created_by=actors["engineer"].user_id,
        )
        if status == "approved":
            doc.approved_by = actors["manager"].user_id
            doc.approved_at = datetime.now(UTC)
        db.add(doc)
        await db.flush()
        version = None
        if status == "approved":
            version = await create_fmea_version(db, doc, "approve", "批准 V1", doc.approved_by)
        elif status == "in_review":
            version = await create_fmea_version(
                db,
                doc,
                "submit",
                "提交评审",
                actors["engineer"].user_id,
            )
        return doc, version

    return create


def plan_path(plan):
    return f"/control-plans/{plan.cp_id}"


async def write_request(db, request_as, actor, method, path, payload):
    """Let tests inspect the API result and transaction state after a rejected write."""
    async with db.begin_nested() as savepoint:
        response = await request_as(actor, method, path, json=payload)
        if response.status_code >= 500:
            await savepoint.rollback()
        return response


async def test_cp03_preview_is_read_only_and_identifies_source(db, make_fmea, make_plan, request_as):
    doc, approved = await make_fmea()
    plan = await make_plan(items=[], fmea_ref_id=doc.fmea_id)
    before = await saved_state(db, plan)

    preview = body(await request_as("engineer", "GET", f"{plan_path(plan)}/sync-preview"))

    assert preview["fmea_version_id"] == str(approved.version_id)
    assert any(change["step_no"] == "OP20" and change["source_fmea_node_id"] == "op20" for change in preview["items"])
    assert await saved_state(db, plan) == before


async def test_cp03_import_persists_only_selected_steps_and_the_approved_source(
    db,
    make_fmea,
    make_plan,
    request_as,
):
    doc, approved = await make_fmea()
    plan = await make_plan(items=[])
    path = plan_path(plan)
    payload = {
        "fmea_id": str(doc.fmea_id), "source_fmea_version_id": str(approved.version_id),
        "expected_lock_version": plan.lock_version, "step_nos": ["OP20"],
    }
    preview = body(await request_as("engineer", "POST", f"{path}/import-from-fmea/preview", json=payload))
    payload.update(
        preview_digest=preview["preview_digest"],
        selected_candidate_keys=[item["candidate_key"] for item in preview["items"]],
    )
    response = await write_request(db, request_as, "engineer", "POST", f"{path}/import-from-fmea", payload)

    assert response.status_code == 200, f"已批准 PFMEA 的 OP20 应可导入：{response.text}"
    current = body(await request_as("engineer", "GET", path))
    assert current["items"] and all(row["step_no"] == "OP20" for row in current["items"])
    assert all(row["source_fmea_node_id"] == "op20" for row in current["items"])
    await db.refresh(plan)
    assert plan.source_fmea_version_id == approved.version_id


@pytest.mark.parametrize(
    ("source_scope", "status", "kind", "step", "expected"),
    [
        ("pump", "draft", "PFMEA", "OP20", VALIDATION_ERRORS),
        ("pump", "in_review", "PFMEA", "OP20", VALIDATION_ERRORS),
        ("pump", "approved", "DFMEA", "OP20", VALIDATION_ERRORS),
        ("other_plant", "approved", "PFMEA", "OP20", ACCESS_ERRORS),
        ("other_line", "approved", "PFMEA", "OP20", ACCESS_ERRORS),
        ("pump", "approved", "PFMEA", "OP99", VALIDATION_ERRORS),
    ],
    ids=["draft", "in-review", "dfmea", "foreign-factory", "foreign-line", "unidentified-step"],
)
async def test_cp03_import_rejects_ineligible_inputs_without_writes(
    db,
    make_fmea,
    make_plan,
    request_as,
    source_scope,
    status,
    kind,
    step,
    expected,
):
    doc, version = await make_fmea(scope=source_scope, status=status, fmea_type=kind)
    plan = await make_plan()
    before = await saved_state(db, plan)

    response = await write_request(
        db,
        request_as,
        "engineer",
        "POST",
        f"{plan_path(plan)}/import-from-fmea",
        {
            "fmea_id": str(doc.fmea_id),
            "source_fmea_version_id": str(version.version_id if version else uuid4()),
            "expected_lock_version": plan.lock_version,
            "step_nos": [step],
            "preview_digest": "unalignable-with-an-ineligible-source",
            "selected_candidate_keys": ["invalid-candidate"],
        },
    )

    assert await saved_state(db, plan) == before
    assert response.status_code in expected, f"该来源应被拦截且草稿不变，响应 {response.status_code}：{response.text}"


async def test_cp04_two_characteristics_keep_their_type_specification_and_source(make_fmea, make_plan, request_as):
    doc, _ = await make_fmea(graph=structured_pump_graph(include_process=True, include_op30=True))
    plan = await make_plan(items=[], fmea_ref_id=doc.fmea_id)

    preview = body(await request_as("engineer", "GET", f"{plan_path(plan)}/sync-preview"))
    rows = [change["merged_value"] for change in preview["items"] if change["step_no"] == "OP20"]
    assert {
        (
            row.get("product_characteristic"),
            row.get("process_characteristic"),
            row.get("special_class"),
            row.get("specification_tolerance"),
        )
        for row in rows
    } == {
        ("密封圈装配到位", None, "SC", "整圈正确入槽"),
        (None, "导向套定位间隙", None, "≤ 0.10 mm"),
    }
    assert all(row.get("equipment") != "装配手法" for row in rows)


async def test_cp04_preview_does_not_use_a_test_method_as_a_product_characteristic(
    make_fmea,
    make_plan,
    request_as,
):
    doc, _ = await make_fmea(graph=structured_pump_graph(include_process=True, include_op30=True))
    plan = await make_plan(items=[], fmea_ref_id=doc.fmea_id)

    preview = body(await request_as("engineer", "GET", f"{plan_path(plan)}/sync-preview"))
    product_characteristics = [
        row["merged_value"].get("product_characteristic") for row in preview["items"] if row["step_no"] == "OP30"
    ]
    assert "泵体泄漏量" in product_characteristics
    assert "OP30 下线气密试验" not in product_characteristics


async def test_cp04_one_characteristic_can_have_two_controls(db, actors, make_plan, request_as):
    plan = await make_plan(items=[])
    first = plan_items()[0]
    second = {
        **first,
        "evaluation_method": "质量员二次确认",
        "sample_frequency": "换工装后",
        "control_method": "双人确认后复产",
    }
    path = plan_path(plan)
    await control_plan_service.update_control_plan(
        db,
        plan,
        ControlPlanUpdate(items=[first, second]),
        actors["engineer"].user_id,
    )

    rows = body(await request_as("engineer", "GET", path))["items"]

    assert len({row["item_id"] for row in rows}) == 2
    assert {row["characteristic_no"] for row in rows} == {"SC-20"}
    assert {(row["evaluation_method"], row["sample_frequency"]) for row in rows} == {
        ("到位检具检查", "逐件"),
        ("质量员二次确认", "换工装后"),
    }


async def sync_notifications(db, doc):
    return (await db.scalars(select(CPSyncOutbox).where(CPSyncOutbox.fmea_id == doc.fmea_id))).all()


async def test_cp12_approval_marks_only_linked_plans_and_retry_leaves_one_audit(
    db,
    make_fmea,
    make_plan,
    request_as,
):
    doc, original = await make_fmea()
    plans = [
        await make_plan(status="approved", fmea_ref_id=doc.fmea_id, source_fmea_version_id=original.version_id)
        for _ in range(2)
    ]
    unrelated = await make_plan()
    path = f"/fmea/{doc.fmea_id}/transition"
    before = [await saved_state(db, plan) for plan in [*plans, unrelated]]

    published = [body(await request_as("viewer", "GET", f"{plan_path(plan)}/versions/1/0")) for plan in plans]
    for actor, target in [
        ("manager", "rework"),
        ("engineer", "in_review"),
        ("manager", "rework"),
        ("engineer", "in_review"),
    ]:
        body(await request_as(actor, "POST", path, json={"target_status": target, "reason": "更换 OP20 工装"}))
        assert await sync_notifications(db, doc) == []
        assert [await saved_state(db, plan) for plan in [*plans, unrelated]] == before

    body(await request_as("manager", "POST", path, json={"target_status": "approved"}))
    (event,) = await sync_notifications(db, doc)
    assert event.fmea_version_id != original.version_id
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 1
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 0

    for plan, v1 in zip(plans, published, strict=True):
        await db.refresh(plan)
        assert plan.sync_pending and plan.status == "approved"
        assert plan.source_fmea_version_id == original.version_id
        assert body(await request_as("viewer", "GET", f"{plan_path(plan)}/versions/1/0")) == v1
        events = (
            await db.scalars(
                select(AuditLog).where(
                    AuditLog.record_id == plan.cp_id,
                    AuditLog.changed_fields["trigger_fmea_version_id"].astext == str(event.fmea_version_id),
                )
            )
        ).all()
        assert len(events) == 1
    assert await saved_state(db, unrelated) == before[-1]


async def make_sync_draft(make_fmea, make_plan):
    doc, original = await make_fmea()
    fixture = accepted_control(original, "op20", "op20-function", plan_items()[0])
    plan = await make_plan(fmea_ref_id=doc.fmea_id, source_fmea_version_id=original.version_id, items=[fixture])
    return doc, original, plan


async def change_source(db, doc, actors, *, change_type="approve", specification="整圈入槽并通过联锁检查"):
    graph = deepcopy(doc.graph_data)
    node(graph, "op20-function")["characteristics"][0]["specification"] = specification
    doc.graph_data = graph
    doc.status = "approved" if change_type == "approve" else "in_review"
    owner = actors["manager" if change_type == "approve" else "engineer"]
    return await create_fmea_version(db, doc, change_type, "更换导向工装", owner.user_id)


def changed_step(preview):
    [row] = [row for row in preview["items"] if row["source_fmea_node_id"] == "op20"]
    return row


async def test_cp12_preview_excludes_the_submitted_snapshot(
    db,
    actors,
    make_fmea,
    make_plan,
    request_as,
):
    doc, original, plan = await make_sync_draft(make_fmea, make_plan)
    await change_source(db, doc, actors, change_type="submit")
    path = plan_path(plan)
    before = await saved_state(db, plan)
    preview = await request_as("engineer", "GET", f"{path}/sync-preview")

    if preview.status_code == 200:
        assert preview.json()["fmea_version_id"] == str(original.version_id), "控制计划预览选中了待评审 PFMEA"
    else:
        assert preview.status_code in VALIDATION_ERRORS, preview.text
    assert await saved_state(db, plan) == before


async def test_cp12_apply_rejects_unapproved_source_independently_of_preview(
    db,
    actors,
    make_fmea,
    make_plan,
    request_as,
):
    doc, original, plan = await make_sync_draft(make_fmea, make_plan)
    proposed = await change_source(db, doc, actors, change_type="submit")
    previous = await saved_state(db, plan)
    preview = body(await request_as("engineer", "GET", f"{plan_path(plan)}/sync-preview"))

    response = await request_as(
        "engineer",
        "POST",
        f"{plan_path(plan)}/sync-from-fmea",
        json=sync_payload(preview, *preview["items"], source_version_id=str(proposed.version_id)),
    )

    await db.refresh(plan)
    assert (
        response.status_code in VALIDATION_ERRORS
        and plan.source_fmea_version_id == original.version_id
        and await saved_state(db, plan) == previous
    ), f"待评审版本被应用或产生副作用，响应 {response.status_code}：{response.text}"


@pytest.fixture
async def new_source(db, actors, make_fmea, make_plan):
    doc, original, plan = await make_sync_draft(make_fmea, make_plan)
    target = await change_source(db, doc, actors)
    plan.sync_pending = True
    await db.flush()
    return doc, original, plan, target


async def test_cp13_preview_shows_local_conflict_next_to_old_and_new_source(
    db,
    actors,
    new_source,
    request_as,
):
    _, _, plan, target = new_source
    path = plan_path(plan)
    (row,) = body(await request_as("engineer", "GET", path))["items"]
    row["specification_tolerance"] = "工程师手工加严：整圈入槽及量规检查"
    await control_plan_service.update_control_plan(
        db,
        plan,
        ControlPlanUpdate(items=[row]),
        actors["engineer"].user_id,
    )

    preview = body(await request_as("engineer", "GET", f"{path}/sync-preview"))
    assert preview["fmea_version_id"] == str(target.version_id)
    change = changed_step(preview)
    serialized = json.dumps(change, ensure_ascii=False)
    assert "工程师手工加严：整圈入槽及量规检查" in serialized
    assert "整圈入槽并通过联锁检查" in serialized
    assert "整圈正确入槽" in serialized, "预览未提供上次接受的来源值供识别人工冲突"


async def test_cp13_application_after_another_edit_requires_a_fresh_preview(
    db,
    actors,
    new_source,
    request_as,
):
    _, _, plan, _ = new_source
    path = plan_path(plan)
    old_lock = plan.lock_version
    preview = body(await request_as("engineer", "GET", f"{path}/sync-preview"))
    selection = sync_payload(preview, changed_step(preview))
    await control_plan_service.update_control_plan(
        db,
        plan,
        ControlPlanUpdate(title="同事实时保存后的版本"),
        actors["colleague"].user_id,
    )
    assert plan.lock_version > old_lock
    before = await saved_state(db, plan)

    response = await request_as(
        "engineer",
        "POST",
        f"{path}/sync-from-fmea",
        json=selection,
    )

    assert response.status_code == 409, f"过期预览应提示重新预览，响应 {response.status_code}：{response.text}"
    assert await saved_state(db, plan) == before


async def test_cp13_partial_selection_preserves_unresolved_notice_and_manual_controls(
    db,
    new_source,
    request_as,
):
    _, original, plan, _ = new_source
    path = plan_path(plan)
    preview = body(await request_as("engineer", "GET", f"{path}/sync-preview"))
    assert any(row["action"] == "add" for row in preview["items"])
    selected = changed_step(preview)
    response = await request_as(
        "engineer",
        "POST",
        f"{path}/sync-from-fmea",
        json=sync_payload(preview, selected),
    )
    body(response)

    current = body(await request_as("engineer", "GET", path))
    (row,) = current["items"]
    assert current["status"] == "draft"
    assert row["item_id"] == selected["item_id"]
    assert row["specification_tolerance"] == "整圈入槽并通过联锁检查"
    for field in ("evaluation_method", "sample_frequency", "control_method", "reaction_plan"):
        assert row[field] == plan_items()[0][field]
    await db.refresh(plan)
    assert plan.sync_pending and plan.source_fmea_version_id == original.version_id


async def test_cp13_selected_added_candidate_is_stable_and_only_added_once(
    db,
    new_source,
    request_as,
):
    _, _, plan, _ = new_source
    path = plan_path(plan)
    preview = body(await request_as("engineer", "GET", f"{path}/sync-preview"))
    chosen = next(change for change in preview["items"] if change["action"] == "add")
    selection = sync_payload(preview, chosen)
    result = await write_request(db, request_as, "engineer", "POST", f"{path}/sync-from-fmea", selection)
    body(result)
    first = body(await request_as("engineer", "GET", path))["items"]
    assert len(first) == 2 and sum(row["step_no"] == chosen["step_no"] for row in first) == 1, (
        "预览里选中的候选控制行未被加入修订稿"
    )

    replay = await write_request(db, request_as, "engineer", "POST", f"{path}/sync-from-fmea", selection)
    assert replay.status_code == 409, replay.text
    second = body(await request_as("engineer", "GET", path))["items"]
    assert {row["item_id"] for row in second} == {row["item_id"] for row in first}


async def test_cp13_removed_operation_is_previewed_and_preserved_until_application(
    db,
    actors,
    make_fmea,
    make_plan,
    request_as,
):
    doc, original = await make_fmea()
    op20 = accepted_control(original, "op20", "op20-function", plan_items()[0])
    op30 = accepted_control(
        original, "op30", "op30-function", {"reaction_plan": "超限时隔离并复核"},
    )
    plan = await make_plan(
        fmea_ref_id=doc.fmea_id, source_fmea_version_id=original.version_id, items=[op20, op30],
    )
    graph = deepcopy(doc.graph_data)
    remove_node(graph, "op30")
    remove_node(graph, "op30-function")
    remove_node(graph, "tester")
    remove_node(graph, "tester-function")
    doc.graph_data = graph
    target = await create_fmea_version(
        db,
        doc,
        "approve",
        "移除 OP30，重新评估控制覆盖",
        actors["manager"].user_id,
    )
    before = await saved_state(db, plan)

    preview = body(await request_as("engineer", "GET", f"{plan_path(plan)}/sync-preview"))

    assert preview["fmea_version_id"] == str(target.version_id)
    deleted = [row for row in preview["items"] if row["step_no"] == "OP30"]
    assert len(deleted) == 1
    assert deleted[0]["action"] == "delete"
    assert deleted[0]["current_value"]["product_characteristic"] == "泵体泄漏量"
    assert await saved_state(db, plan) == before


async def test_cp13_v2_process_limit_updates_the_process_row_not_the_product_row(
    db,
    actors,
    make_fmea,
    make_plan,
    request_as,
):
    graph = structured_pump_graph(include_process=True, include_op30=True)
    doc, original = await make_fmea(graph=graph)
    controls = [
        accepted_control(original, "op20", "op20-function", plan_items()[0]),
        accepted_control(original, "op20", "machine-function", plan_items()[1]),
    ]
    plan = await make_plan(fmea_ref_id=doc.fmea_id, source_fmea_version_id=original.version_id, items=controls)
    revised = deepcopy(graph)
    node(revised, "machine-function")["characteristics"][0]["specification"] = "≤ 0.08 mm"
    doc.graph_data = revised
    target = await create_fmea_version(
        db,
        doc,
        "approve",
        "调整 OP20 导向套定位间隙",
        actors["manager"].user_id,
    )
    rows = body(await request_as("engineer", "GET", plan_path(plan)))["items"]
    by_characteristic = {row["characteristic_no"]: row["item_id"] for row in rows}

    preview = body(await request_as("engineer", "GET", f"{plan_path(plan)}/sync-preview"))

    assert preview["fmea_version_id"] == str(target.version_id)
    process_change = [change for change in preview["items"] if change["item_id"] == by_characteristic["PC-20"]]
    assert len(process_change) == 1
    assert process_change[0]["fmea_new_value"]["specification_tolerance"] == "≤ 0.08 mm"
    assert all(
        change["fmea_new_value"].get("specification_tolerance") != "≤ 0.08 mm"
        for change in preview["items"]
        if change["item_id"] == by_characteristic["SC-20"] and change["fmea_new_value"]
    )


async def test_cp13_sync_cannot_overwrite_the_approved_plan(db, new_source, make_plan, request_as):
    doc, original, draft, _ = new_source
    preview = body(await request_as("engineer", "GET", f"{plan_path(draft)}/sync-preview"))
    plan = await make_plan(status="approved", fmea_ref_id=doc.fmea_id, source_fmea_version_id=original.version_id)
    before = await saved_state(db, plan)
    response = await request_as(
        "engineer",
        "POST",
        f"{plan_path(plan)}/sync-from-fmea",
        json=sync_payload({**preview, "expected_lock_version": plan.lock_version}, changed_step(preview)),
    )

    assert response.status_code in VALIDATION_ERRORS, response.text
    assert await saved_state(db, plan) == before


@pytest.mark.parametrize("function_id", ["op20-function", "machine-function"])
async def test_cp13_approved_control_change_requires_review_and_keeps_execution_and_safety(
    db, actors, make_fmea, make_plan, request_as, function_id,
):
    from app.models.special_characteristic import SpecialCharacteristic
    from app.services.fmea_service import stage_control_revision

    source = structured_pump_graph(include_op30=True)
    if function_id == "machine-function":
        source["nodes"].append({"id": "machine-mode", "type": "FailureMode", "name": "导向套定位偏移"})
        source["edges"].extend([
            {"source": function_id, "type": "HAS_FAILURE_MODE", "target": "machine-mode"},
            {"source": "machine-mode", "type": "EFFECT_OF", "target": "effect"},
        ])
        for edge in source["edges"]:
            if edge["source"] == "cause-a" and edge["type"] == "CAUSE_OF":
                edge["target"] = "machine-mode"
    doc, original = await make_fmea(graph=source)
    rows = [accepted_control(original, step, f"{step}-function", plan_items()[0])
            for step in ("op20", "op30")]
    plan = await make_plan(fmea_ref_id=doc.fmea_id, source_fmea_version_id=original.version_id, items=rows)
    safety = SpecialCharacteristic(sc_code="SC-AG18", sc_name="密封圈装配到位", sc_type="SC",
        source_fmea_id=doc.fmea_id, source_node_id="op20-function", source_type="PFMEA",
        cp_item_id=plan.items[0].item_id, product_line_code=doc.product_line_code,
        factory_id=doc.factory_id, is_safety_related=True, safety_approval_status="approved",
        safety_approved_by=actors["manager"].user_id)
    db.add(safety)
    await db.flush()
    graph = deepcopy(original.snapshot)
    node(graph, "dc-a")["name"] = "气密试验复核并记录泄漏量"
    await stage_control_revision(db, doc, graph, actors["engineer"].user_id, "复核气密检测", scope=None)
    await db.commit()
    path = plan_path(plan)
    transition = f"/fmea/{doc.fmea_id}/transition"
    body(await request_as("engineer", "POST", transition, json={"target_status": "in_review"}))
    assert (await request_as("engineer", "POST", transition, json={"target_status": "approved"})).status_code == 403
    assert not await sync_notifications(db, doc)
    assert not body(await request_as("engineer", "GET", path + "/sync-preview"))["items"]

    body(await request_as("manager", "POST", transition, json={"target_status": "approved"}))
    assert await cp_sync_worker.process_cp_sync_outbox_batch(db) == 1
    await db.refresh(plan)
    assert plan.sync_pending
    preview = body(await request_as("engineer", "GET", path + "/sync-preview"))
    assert {item["step_no"] for item in preview["items"]} == {"OP20", "OP30"}
    for change in preview["items"]:
        assert change["diff_fields"] == ["controls"]
        assert "下线气密试验" in change["base_value"]["controls"]
        assert "复核并记录" in change["fmea_new_value"]["controls"]
        assert change["current_value"]["reaction_plan"] == rows[0]["reaction_plan"]
    body(await request_as("engineer", "POST", path + "/sync-from-fmea",
                          json=sync_payload(preview, *preview["items"])))
    current = body(await request_as("engineer", "GET", path))
    assert not current["sync_pending"] and current["status"] == "draft"
    for row in current["items"]:
        for key in ("evaluation_method", "control_method", "sample_frequency", "reaction_plan"):
            assert row[key] == rows[0][key]
    await db.refresh(safety)
    assert safety.safety_approval_status == "approved" and safety.is_safety_related
    assert str(safety.cp_item_id) in {row["item_id"] for row in current["items"]}
