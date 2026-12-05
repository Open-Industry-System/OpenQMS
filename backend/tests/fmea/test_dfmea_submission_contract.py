"""DFMEA 人工门禁。事务内保存的旧草稿也必须在送审时重新校验。"""
import re
from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.services import fmea_service
from tests.fmea.dfmea_contract_data import node, pump_graph

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest.fixture
def make_draft(db, admin_user, default_factory):
    """插入已持久化的独立版本，允许测试送审旧数据和缺少字段的草稿。"""
    async def create(graph):
        document = FMEADocument(
            document_no=f"DFMEA-PV42-{uuid4().hex[:12]}", fmea_type="DFMEA",
            title="泵体密封设计", product_line_code="DC-DC-100",
            factory_id=default_factory.id, status="draft",
            graph_data=graph, created_by=admin_user.user_id,
        )
        db.add(document)
        await db.flush()
        return document

    return create


async def versions(db, document):
    query = select(FMEAVersion).where(FMEAVersion.fmea_id == document.fmea_id)
    return list(await db.scalars(query.order_by(FMEAVersion.created_at, FMEAVersion.version_id)))


async def review_state(db, document):
    await db.refresh(document)
    audits = await db.scalars(select(AuditLog.log_id).where(
        AuditLog.record_id == document.fmea_id, AuditLog.action == "TRANSITION",
    ))
    outbox = await db.scalars(select(GraphSyncOutbox.id).where(
        GraphSyncOutbox.aggregate_id == document.fmea_id,
        GraphSyncOutbox.payload["status"].astext == "in_review",
    ))
    _, pending_reviews = await fmea_service.list_fmeas(
        db, search=document.document_no, status="in_review", factory_id=document.factory_id,
    )
    return (
        pending_reviews, document.status, document.approved_by, document.approved_at,
        {v.version_id for v in await versions(db, document)}, set(audits), set(outbox),
    )


async def assert_submit_blocked(db, document, user_id, field, location=None, client=None):
    before = await review_state(db, document)
    if client is None:
        with pytest.raises(ValueError) as exc:
            await fmea_service.transition_fmea(db, document, "in_review", user_id)
        message = str(exc.value)
    else:
        response = await client.post(
            f"/api/fmea/{document.fmea_id}/transition", json={"target_status": "in_review"},
        )
        assert response.status_code in {400, 422}, response.json().get("status", response.reason_phrase)
        message = str(response.json()["detail"])
    assert await review_state(db, document) == before
    assert re.search(field, message, re.I), message
    if location:
        assert re.search(location, message, re.I), message
    return message


def remove_node(graph, node_id):
    graph["nodes"].remove(node(graph, node_id))
    graph["edges"] = [
        e for e in graph["edges"] if node_id not in (e["source"], e["target"])
    ]


async def test_df01_reopen_partial_draft(db, default_factory, admin_user):
    document = await fmea_service.create_fmea(
        db, "泵体密封接口", f"DFMEA-{uuid4().hex[:12]}", "DFMEA", admin_user.user_id,
        product_line_code="DC-DC-100", factory_id=default_factory.id,
    )
    document_id = document.fmea_id
    db.expunge(document)
    reopened = await fmea_service.get_fmea(db, document_id)
    assert (reopened.title, reopened.product_line_code) == ("泵体密封接口", "DC-DC-100")
    assert await review_state(db, reopened) == (0, "draft", None, None, set(), set(), set())


async def test_df02_finish_then_submit(db, make_draft, admin_user):
    document = await make_draft({"nodes": [], "edges": []})
    complete = pump_graph()
    await fmea_service.update_fmea(db, document, None, deepcopy(complete), admin_user.user_id)
    assert await review_state(db, document) == (0, "draft", None, None, set(), set(), set())
    assert document.graph_data == complete
    await fmea_service.transition_fmea(db, document, "in_review", admin_user.user_id)
    snapshot, = await versions(db, document)
    assert (document.status, document.approved_by, document.approved_at) == ("in_review", None, None)
    assert (snapshot.snapshot, snapshot.change_type, snapshot.created_by) == (
        complete, "submit", admin_user.user_id,
    )
    assert snapshot.created_at is not None
    assert (await review_state(db, document))[0] == 1


async def test_df06_snapshot_recalculates_stale_priorities_from_the_actual_scores(db, make_draft, admin_user):
    graph = pump_graph()
    node(graph, "cause-a")["ap"] = "H"
    node(graph, "action-a")["revised_ap"] = "M"
    document = await make_draft(graph)
    await fmea_service.transition_fmea(db, document, "in_review", admin_user.user_id)

    snapshot, = await versions(db, document)
    assert node(snapshot.snapshot, "cause-a")["ap"] == "M"
    assert node(snapshot.snapshot, "action-a")["revised_ap"] == "L"
    assert snapshot.snapshot == document.graph_data


CHAIN_A = r"cause-a|链\s*A|沟槽|密封界面|静密封|mode|effect"
PLANNING = r"策划|planning|wizardScope|步骤\s*1"


@pytest.mark.parametrize("kind,key,field,location", [
    ("scope", "scope", "边界|范围|scope|boundary", PLANNING),
    ("scope", "team", "团队|team", PLANNING),
    ("scope", "purpose", "目的|purpose", PLANNING),
    ("edge", ("seal", "ring"), "结构|父级|parent|HAS_WORK_ELEMENT", "密封圈|ring|结构"),
    ("node", "ring-function", "功能|function", "密封圈|ring|功能分析"),
    ("edge", ("seal-function", "ring-function"), "映射|关联|FUNCTION_MAPPED_TO", "密封圈|ring|功能分析"),
    ("node", "mode", "模式|failure.?mode", CHAIN_A),
    ("node", "effect", "影响|后果|effect", CHAIN_A),
    ("node", "cause-a", "原因|起因|cause", CHAIN_A),
    ("node", "pc-a", "预防|prevention", CHAIN_A),
    ("node", "dc-a", "探测|detection", CHAIN_A),
], ids=["scope", "team", "purpose", "structure-link", "component-function",
        "function-link", "mode", "effect", "cause", "prevention", "detection"])
async def test_df03_submit_requires_current_analysis(db, make_draft, admin_user, kind, key, field, location):
    graph = pump_graph()
    if kind == "scope":
        del graph["wizardScope"][key]
    elif kind == "edge":
        graph["edges"].remove(next(
            e for e in graph["edges"] if (e["source"], e["target"]) == key
        ))
    else:
        remove_node(graph, key)
    document = await make_draft(graph)
    await assert_submit_blocked(db, document, admin_user.user_id, field, location)


@pytest.mark.parametrize("node_id,field,value,description", [
    ("effect", "severity", None, "严重度|severity|\\bS\\b"),
    ("cause-a", "occurrence", 0, "频度|发生度|occurrence|\\bO\\b"),
    ("dc-a", "detection", 11, "探测度|detection|\\bD\\b"),
    ("effect", "severity", 7.5, "严重度|severity|\\bS\\b"),
], ids=["missing-S", "zero-O", "D-above-10", "fractional-S"])
async def test_df05_invalid_rating_cannot_be_submitted(db, make_draft, admin_user, node_id, field, value, description):
    graph = pump_graph()
    if value is None:
        del node(graph, node_id)[field]
    else:
        node(graph, node_id)[field] = value
    # 原草稿仍有旧 AP=M。送审必须校验当前分值，不能沿用旧值作结论。
    document = await make_draft(graph)
    message = await assert_submit_blocked(db, document, admin_user.user_id, description, CHAIN_A)
    assert "1" in message and "10" in message and re.search("整数|integer", message, re.I)


def add_chain_b(graph, occurrence, detection, priority):
    graph["nodes"].extend([
        {"id": "cause-b", "type": "FailureCause", "name": "密封圈材料压缩永久变形过大",
         "occurrence": occurrence, "ap": priority},
        {"id": "pc-b", "type": "PreventionControl", "name": "选材规范"},
        {"id": "dc-b", "type": "DetectionControl", "name": "热老化后的密封力保持试验",
         "detection": detection},
    ])
    for relation, target in [("CAUSE_OF", "mode"), ("PREVENTED_BY", "pc-b"), ("DETECTED_BY", "dc-b")]:
        graph["edges"].append({"source": "cause-b", "type": relation, "target": target})


@pytest.mark.parametrize("occurrence,detection,ap,decision,allowed", [
    (6, 4, "H", "unassessed", False), (4, 5, "M", "unassessed", False),
    (6, 4, "H", "planned", False), (6, 4, "H", "sufficient", True),
    (4, 5, "M", "accepted", True), (2, 3, "L", "no-action", True),
], ids=["H-unassessed", "M-unassessed", "H-plan-only", "H-justified", "M-accepted", "L-reviewed"])
async def test_df07_disposition_is_per_chain(db, make_draft, admin_user, occurrence, detection, ap, decision, allowed):
    graph = pump_graph()
    add_chain_b(graph, occurrence, detection, ap)
    if decision == "planned":
        graph["nodes"].append({"id": "action-b", "type": "RecommendedAction", "name": "扩展验证",
                               "responsible": "试验组", "due_date": "2026-11-20", "status": "open"})
        graph["edges"].append({"source": "cause-b", "type": "OPTIMIZED_BY", "target": "action-b"})
    elif decision == "sufficient":
        node(graph, "cause-b")["control_sufficiency_reason"] = "DV-021 表明现有控制覆盖极限工况"
    elif decision == "accepted":
        node(graph, "cause-b")["risk_acceptance_reason"] = "依据 DV-022 验证结果，团队接受剩余风险"
    elif decision == "no-action":
        node(graph, "cause-b")["risk_acceptance_reason"] = "团队已评估低优先级，维持现行控制"
    document = await make_draft(graph)
    if allowed:
        result = await fmea_service.transition_fmea(db, document, "in_review", admin_user.user_id)
        assert result.status == "in_review"
        snapshot, = await versions(db, document)
        assert node(snapshot.snapshot, "cause-b") == node(graph, "cause-b")
    else:
        await assert_submit_blocked(db, document, admin_user.user_id, r"链\s*B|cause-b|材料压缩")


@pytest.mark.parametrize("occurrence,detection,ap", [(6, 4, "H"), (4, 1, "M")])
@pytest.mark.parametrize("disposition", ["verified", "justified"])
async def test_df08_high_severity_needs_management_review(db, make_draft, admin_user, occurrence, detection, ap, disposition):
    graph = pump_graph()
    node(graph, "effect")["severity"] = 9
    node(graph, "cause-a").update(occurrence=occurrence, ap=ap)
    node(graph, "dc-a")["detection"] = detection
    if disposition == "verified":
        node(graph, "action-a")["revised_severity"] = 9
    else:
        remove_node(graph, "action-a")
        reason = "control_sufficiency_reason" if ap == "H" else "risk_acceptance_reason"
        node(graph, "cause-a")[reason] = "DV-021 极限工况验证支持团队处置结论"
    document = await make_draft(graph)
    await assert_submit_blocked(db, document, admin_user.user_id, "管理层|management", CHAIN_A)
    reviewed = deepcopy(graph)
    node(reviewed, "cause-a")["management_review_evidence"] = "管理层评审 MR-04 确认处置充分"
    await fmea_service.update_fmea(db, document, None, reviewed, admin_user.user_id)
    result = await fmea_service.transition_fmea(db, document, "in_review", admin_user.user_id)
    assert result.status == "in_review"
    snapshot, = await versions(db, document)
    assert node(snapshot.snapshot, "cause-a")["management_review_evidence"] == node(reviewed, "cause-a")["management_review_evidence"]


@pytest.mark.parametrize("field,description", [
    ("action_taken", "实施|action_taken"), ("completion_date", "完成日期|completion_date"),
    ("verification_evidence", "验证|evidence"), ("revised_occurrence", "频度|revised_occurrence"),
    ("revised_detection", "探测度|revised_detection"),
], ids=["action-taken", "completion-date", "evidence", "revised-O", "revised-D"])
async def test_df09_verified_action_requires_actual_results(db, make_draft, admin_client, field, description):
    complete = pump_graph()
    # 验证尚未完成时，结果摘要中也不应有样件的验证结论。
    complete["result"] = "措施待验证"
    pending = deepcopy(complete)
    node(pending, "action-a")["status"] = "in_progress"
    for pending_field in ["action_taken", "completion_date", "verification_evidence", "revised_severity",
                          "revised_occurrence", "revised_detection", "revised_ap"]:
        del node(pending, "action-a")[pending_field]
    document = await make_draft(pending)
    del node(complete, "action-a")[field]
    response = await admin_client.put(f"/api/fmea/{document.fmea_id}", json={"graph_data": complete})
    assert response.status_code in {400, 422}, response.json().get("status", response.reason_phrase)
    assert re.search(description, str(response.json()["detail"]), re.I)
    await db.refresh(document)
    assert document.graph_data == pending


@pytest.mark.parametrize("resubmission", [False, True], ids=["first", "resubmit"])
@pytest.mark.parametrize("entry", ["http", "service"])
async def test_df11_submit_revalidates_changed_content(db, make_draft, admin_user, admin_client, entry, resubmission):
    document = await make_draft(pump_graph())
    if resubmission:
        await fmea_service.transition_fmea(db, document, "in_review", admin_user.user_id)
        await fmea_service.transition_fmea(db, document, "rework", admin_user.user_id, "补充验证")
    changed = deepcopy(document.graph_data)
    remove_node(changed, "effect")
    await fmea_service.update_fmea(db, document, None, changed, admin_user.user_id)
    await assert_submit_blocked(db, document, admin_user.user_id, "后果|影响|effect", CHAIN_A,
                                client=admin_client if entry == "http" else None)


async def test_df16_empty_completed_wizard_cannot_submit(db, make_draft, admin_user):
    document = await make_draft({"wizardScope": {"wizard_completed": True}, "nodes": [], "edges": []})
    await assert_submit_blocked(db, document, admin_user.user_id, "分析|结构|失效|analysis|structure|failure")
