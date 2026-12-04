"""PFMEA 草稿、过程链、评分与送审门禁（PF-01–03、05、07–09、11、16）。"""

import re
from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.cp_sync_outbox import CPSyncOutbox
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.services import fmea_service
from tests.fmea.pfmea_contract_data import node, pump_graph, remove_node

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

CHAIN_A = r"OP20|链\s*A|cause-a|导向套|密封圈"
CHAIN_B = r"链\s*B|cause-b|受力不均"
PLANNING = r"策划|planning|wizardScope|步骤\s*1"
CUSTOMER = r"发运至工厂|客户|customer"
AUDIENCES = [
    pytest.param("customer", CUSTOMER, id="customer"),
    pytest.param("user", r"终端用户|最终用户|user", id="user"),
]


@pytest.fixture
def make_draft(db, default_factory, admin_user):
    """准备持久化草稿，包括带旧完成标记和缺字段的数据。"""

    async def create(graph):
        document = FMEADocument(
            document_no=f"PFMEA-PV42-{uuid4().hex[:12]}",
            fmea_type="PFMEA",
            title="PV-42 泵体装配",
            product_line_code="DC-DC-100",
            factory_id=default_factory.id,
            status="draft",
            graph_data=graph,
            created_by=admin_user.user_id,
        )
        db.add(document)
        await db.flush()
        return document

    return create


async def snapshots(db, document):
    query = select(FMEAVersion).where(FMEAVersion.fmea_id == document.fmea_id)
    return list(await db.scalars(query.order_by(FMEAVersion.created_at, FMEAVersion.version_id)))


async def review_state(db, document):
    await db.refresh(document)
    transitions = await db.scalars(
        select(AuditLog.log_id).where(AuditLog.record_id == document.fmea_id, AuditLog.action == "TRANSITION")
    )
    sync_requests = await db.scalars(select(CPSyncOutbox.id).where(CPSyncOutbox.fmea_id == document.fmea_id))
    _, pending = await fmea_service.list_fmeas(
        db, search=document.document_no, status="in_review", factory_id=document.factory_id
    )
    return {
        "status": document.status,
        "version": document.version,
        "snapshots": {v.version_id for v in await snapshots(db, document)},
        "transitions": set(transitions),
        "pending": pending,
        "sync_requests": set(sync_requests),
    }


async def submit(db, document, user_id, client=None):
    if client is None:
        return await fmea_service.transition_fmea(db, document, "in_review", user_id)
    return await client.post(f"/api/fmea/{document.fmea_id}/transition", json={"target_status": "in_review"})


async def assert_submit_blocked(db, document, user_id, issue, location, *, client=None):
    before = await review_state(db, document)
    if client is None:
        with pytest.raises(ValueError, match=re.compile(issue, re.I)) as rejected:
            await submit(db, document, user_id)
        detail = str(rejected.value)
    else:
        response = await submit(db, document, user_id, client)
        assert response.status_code in {400, 422}, f"送审应拦截，实际 {response.status_code}"
        detail = str(response.json()["detail"])
        assert re.search(issue, detail, re.I), detail
    assert re.search(location, detail, re.I), detail
    assert await review_state(db, document) == before


async def test_pf01_partial_draft_round_trips(db, default_factory, admin_user):
    document = await fmea_service.create_fmea(
        db,
        "PV-42 泵体装配",
        f"PFMEA-PV42-{uuid4().hex[:12]}",
        "PFMEA",
        admin_user.user_id,
        "DC-DC-100",
        factory_id=default_factory.id,
    )
    graph = {"nodes": [node(pump_graph(), "pump")], "edges": []}
    await fmea_service.update_fmea(db, document, None, graph, admin_user.user_id)
    doc_id = document.fmea_id
    db.expunge(document)

    reopened = await fmea_service.get_fmea(db, doc_id)
    assert reopened.fmea_type == "PFMEA"
    assert (reopened.title, reopened.factory_id, reopened.product_line_code) == (
        "PV-42 泵体装配",
        default_factory.id,
        "DC-DC-100",
    )
    assert reopened.graph_data == graph
    state = await review_state(db, reopened)
    assert state["status"] == "draft" and state["pending"] == 0
    assert not any(state[k] for k in ("snapshots", "transitions", "sync_requests"))


async def test_pf02_completion_and_submission_are_separate(db, make_draft, admin_user):
    document = await make_draft({"nodes": [], "edges": []})
    graph = pump_graph()
    await fmea_service.update_fmea(db, document, None, graph, admin_user.user_id)
    state = await review_state(db, document)
    assert state["status"] == "draft" and state["pending"] == 0
    assert not any(state[k] for k in ("snapshots", "transitions", "sync_requests"))

    await submit(db, document, admin_user.user_id)
    (snapshot,) = await snapshots(db, document)
    assert (snapshot.snapshot, snapshot.change_type, snapshot.created_by) == (
        graph,
        "submit",
        admin_user.user_id,
    )
    assert snapshot.created_at and document.approved_at is None
    state = await review_state(db, document)
    assert (state["status"], state["pending"]) == ("in_review", 1)
    assert not state["sync_requests"]


@pytest.mark.parametrize(
    "kind,key,issue,location",
    [
        ("scope", "purpose", r"目的|purpose", PLANNING),
        ("scope", "scope", r"边界|范围|scope|boundary", PLANNING),
        ("scope", "team", r"团队|team", PLANNING),
        ("scope", "timeframe", r"时[间期]|日期|time", PLANNING),
        ("scope", "task", r"任务|task", PLANNING),
        ("scope", "tool", r"工具|tool", PLANNING),
        ("field", ("op20", "process_number"), r"工序号|process_number", r"密封圈装配|op20"),
        ("edge", ("op20", "machine"), r"归属|关联|结构|parent|HAS_WORK_ELEMENT", CHAIN_A),
        ("field", ("machine", "classification"), r"类别|分类|classification|4M", CHAIN_A),
        ("node", "op20-function", r"功能|function", CHAIN_A),
        ("node", "machine-function", r"功能|function", CHAIN_A),
        ("field", ("machine-function", "requirement"), r"要求|requirement", CHAIN_A),
        ("edge", ("op20-function", "machine-function"), r"映射|关联|FUNCTION_MAPPED_TO", CHAIN_A),
        ("node", "mode", r"模式|failure.?mode", CHAIN_A),
        ("node", "effect", r"影响|后果|effect", CHAIN_A),
        ("node", "cause-a", r"原因|起因|cause", CHAIN_A),
        ("node", "pc-a", r"预防|prevention", CHAIN_A),
        ("node", "dc-a", r"探测|检测|detection", CHAIN_A),
        ("misplaced-detection", None, r"探测|检测|detection", CHAIN_A),
    ],
    ids=[
        "purpose",
        "boundary",
        "team",
        "timeframe",
        "task",
        "tool",
        "op20-number",
        "work-element-parent",
        "work-element-kind",
        "step-function",
        "work-element-function",
        "function-requirement",
        "function-mapping",
        "mode",
        "effect",
        "cause",
        "prevention",
        "detection",
        "detection-in-upstream-step",
    ],
)
async def test_pf03_submission_requires_process_and_failure_trace(
    db, make_draft, admin_user, kind, key, issue, location
):
    graph = pump_graph()
    if kind == "scope":
        del graph["wizardScope"][key]
    elif kind == "field":
        node_id, field = key
        del node(graph, node_id)[field]
    elif kind == "edge":
        graph["edges"].remove(next(edge for edge in graph["edges"] if (edge["source"], edge["target"]) == key))
    elif kind == "node":
        if key == "cause-a":
            # B remains valid, which must not conceal a missing A on the same mode.
            node(graph, key)["name"] = ""
        else:
            remove_node(graph, key)
    else:
        # An upstream incoming-material check cannot detect a failure created in OP20.
        node(graph, "dc-a").update(process_step_id="op10", name="OP10 接收扫描核对")
    document = await make_draft(graph)
    await assert_submit_blocked(db, document, admin_user.user_id, issue, location)


@pytest.mark.parametrize(
    "node_id,field,value,issue",
    [
        ("effect", "severity_plant", None, r"严重度|severity|\bS\b"),
        ("cause-a", "occurrence", 0, r"频度|发生度|occurrence|\bO\b"),
        ("dc-a", "detection", 11, r"探测度|detection|\bD\b"),
        ("effect", "severity_customer", 7.5, r"严重度|severity|\bS\b"),
    ],
    ids=["blank-S", "zero-O", "D-above-10", "fractional-S"],
)
async def test_pf05_invalid_ratings_block_submission(db, make_draft, admin_user, node_id, field, value, issue):
    graph = pump_graph()
    scores = node(graph, node_id)
    if value is None:
        del scores[field]
    else:
        scores[field] = value
    document = await make_draft(graph)
    await assert_submit_blocked(db, document, admin_user.user_id, issue, CHAIN_A)


def set_effect_decision(graph, audience, status, evidence=None):
    effect = node(graph, "effect")
    decision = {"status": status}
    if evidence:
        decision["evidence"] = evidence
    effect["effect_assessments"][audience] = decision
    del effect[f"severity_{audience}"]


@pytest.mark.parametrize("audience,location", AUDIENCES)
async def test_pf05_pending_audience_can_be_saved_but_blocks_submission(db, make_draft, admin_user, audience, location):
    document = await make_draft(pump_graph())
    graph = deepcopy(document.graph_data)
    set_effect_decision(graph, audience, "pending_verification")
    await fmea_service.update_fmea(db, document, None, graph, admin_user.user_id)
    assert document.status == "draft"
    assert node(document.graph_data, "effect")["effect_assessments"][audience]["status"] == "pending_verification"
    await assert_submit_blocked(db, document, admin_user.user_id, r"待核实|待确认|pending|verify", location)


@pytest.mark.parametrize("outcome", ["not_applicable", "no_impact"])
@pytest.mark.parametrize("reason", [None, "顾客与工艺联合评审 PV-CR-04"])
async def test_pf05_no_impact_or_inapplicability_requires_a_reason(db, make_draft, admin_user, outcome, reason):
    graph = pump_graph()
    set_effect_decision(graph, "customer", outcome, reason)
    node(graph, "effect")["severity"] = 6
    node(graph, "action-a")["revised_severity"] = 6
    document = await make_draft(graph)
    if reason:
        await submit(db, document, admin_user.user_id)
        (snapshot,) = await snapshots(db, document)
        assert node(snapshot.snapshot, "effect")["severity"] == 6
        assert node(snapshot.snapshot, "effect")["effect_assessments"]["customer"]["evidence"] == reason
    else:
        await assert_submit_blocked(db, document, admin_user.user_id, r"依据|理由|reason|evidence", CUSTOMER)


@pytest.mark.parametrize(
    "occurrence,detection,disposition,allowed",
    [
        (6, 4, "unassessed", False),
        (4, 5, "unassessed", False),
        (6, 4, "planned", False),
        (6, 4, "sufficient", True),
        (4, 5, "accepted", True),
        (2, 4, "maintained", True),
    ],
    ids=["H-unassessed", "M-unassessed", "H-planned", "H-justified", "M-accepted", "L-maintained"],
)
async def test_pf07_every_risk_keeps_its_own_disposition(
    db, make_draft, admin_user, occurrence, detection, disposition, allowed
):
    graph = pump_graph()
    cause = node(graph, "cause-b")
    cause["occurrence"] = occurrence
    node(graph, "dc-b")["detection"] = detection
    original_reason = cause.pop("risk_acceptance_reason")
    if disposition == "planned":
        graph["nodes"].append(
            {
                "id": "action-b",
                "type": "RecommendedAction",
                "name": "补做返工试验",
                "responsible": "试验组",
                "due_date": "2026-11-20",
                "status": "in_progress",
            }
        )
        graph["edges"].append({"source": "cause-b", "type": "OPTIMIZED_BY", "target": "action-b"})
    elif disposition == "sufficient":
        cause["control_sufficiency_reason"] = "重复装配试验 PV-022 表明现行控制有效"
    elif disposition == "accepted":
        cause["risk_acceptance_reason"] = "PV-022 记录团队接受剩余风险"
    elif disposition == "maintained":
        cause["risk_acceptance_reason"] = original_reason
    document = await make_draft(graph)
    if allowed:
        await submit(db, document, admin_user.user_id)
        (snapshot,) = await snapshots(db, document)
        assert node(snapshot.snapshot, "cause-b") == cause
    else:
        await assert_submit_blocked(
            db, document, admin_user.user_id, r"处置|评估|行动|措施|disposition|action", CHAIN_B
        )


@pytest.mark.parametrize("occurrence,detection,priority", [(6, 4, "H"), (4, 1, "M")])
@pytest.mark.parametrize("disposition", ["verified", "justified"])
async def test_pf08_management_review_is_required_for_high_severity_h_or_m(
    db, make_draft, admin_user, occurrence, detection, priority, disposition
):
    graph = pump_graph()
    node(graph, "effect").update(severity=9, severity_customer=9)
    node(graph, "cause-a")["occurrence"] = occurrence
    node(graph, "dc-a")["detection"] = detection
    if disposition == "verified":
        node(graph, "action-a")["revised_severity"] = 9
    else:
        remove_node(graph, "action-a")
        field = "control_sufficiency_reason" if priority == "H" else "risk_acceptance_reason"
        node(graph, "cause-a")[field] = "PV-021 覆盖极限装配条件"
    document = await make_draft(graph)
    await assert_submit_blocked(db, document, admin_user.user_id, r"管理层|management", CHAIN_A)

    reviewed = deepcopy(document.graph_data)
    evidence = "管理层 PV-MR-04 审阅 OP20 处置并批准"
    node(reviewed, "cause-a")["management_review_evidence"] = evidence
    await fmea_service.update_fmea(db, document, None, reviewed, admin_user.user_id)
    await submit(db, document, admin_user.user_id)
    (snapshot,) = await snapshots(db, document)
    assert node(snapshot.snapshot, "cause-a")["management_review_evidence"] == evidence


@pytest.mark.parametrize(
    "field,issue",
    [
        ("action_taken", r"实施|action_taken"),
        ("completion_date", r"完成日期|completion_date"),
        ("verification_evidence", r"验证|evidence"),
        ("revised_occurrence", r"频度|revised_occurrence"),
        ("revised_detection", r"探测度|revised_detection"),
    ],
    ids=["implementation", "date", "evidence", "revised-O", "revised-D"],
)
async def test_pf09_verified_action_requires_actual_results(db, make_draft, admin_client, field, issue):
    complete = pump_graph()
    complete["result"] = "措施待验证"
    pending = deepcopy(complete)
    action = node(pending, "action-a")
    action["status"] = "in_progress"
    for part in (
        "action_taken",
        "completion_date",
        "verification_evidence",
        "revised_severity",
        "revised_occurrence",
        "revised_detection",
        "revised_ap",
    ):
        del action[part]
    draft = await make_draft(pending)
    del node(complete, "action-a")[field]

    response = await admin_client.put(f"/api/fmea/{draft.fmea_id}", json={"graph_data": complete})
    assert response.status_code in {400, 422}, f"不完整的措施不能置为完成，实际 {response.status_code}"
    assert re.search(issue, str(response.json()["detail"]), re.I)
    await db.refresh(draft)
    assert draft.graph_data == pending


async def test_pf09_verified_update_keeps_evidence_and_both_ratings(db, make_draft, admin_client):
    graph = pump_graph()
    # The free-text action description deliberately has no evidence identifier.
    pending = deepcopy(graph)
    node(pending, "action-a")["status"] = "in_progress"
    del node(pending, "action-a")["verification_evidence"]
    draft = await make_draft(pending)

    response = await admin_client.put(f"/api/fmea/{draft.fmea_id}", json={"graph_data": graph})
    assert response.status_code == 200, response.json().get("detail")
    reopened = await admin_client.get(f"/api/fmea/{draft.fmea_id}")
    assert reopened.status_code == 200
    saved = reopened.json()["graph_data"]
    action = node(saved, "action-a")
    assert action["status"] == "completed"
    assert (
        node(saved, "effect")["severity"],
        node(saved, "cause-a")["occurrence"],
        node(saved, "dc-a")["detection"],
    ) == (8, 4, 5)
    assert (
        action["revised_severity"],
        action["revised_occurrence"],
        action["revised_detection"],
        action["revised_ap"],
    ) == (8, 2, 3, "L")
    assert "PV-017" in str(action), "重新打开后应能查到该措施的验证证据"


@pytest.mark.parametrize("resubmission", [False, True], ids=["first-submit", "resubmit"])
@pytest.mark.parametrize("entry", ["http", "service"])
async def test_pf11_checks_current_revision_at_every_submit_entry(
    db, make_draft, admin_user, admin_client, entry, resubmission
):
    document = await make_draft(pump_graph())
    if resubmission:
        await submit(db, document, admin_user.user_id)
        await fmea_service.transition_fmea(db, document, "rework", admin_user.user_id, "补充验证")
    changed = deepcopy(document.graph_data)
    remove_node(changed, "effect")
    await fmea_service.update_fmea(db, document, None, changed, admin_user.user_id)
    await assert_submit_blocked(
        db,
        document,
        admin_user.user_id,
        r"影响|后果|effect",
        CHAIN_A,
        client=admin_client if entry == "http" else None,
    )


async def test_pf16_completed_flag_cannot_substitute_for_analysis(db, make_draft, admin_user):
    document = await make_draft({"wizardScope": {"wizard_completed": True}, "nodes": [], "edges": []})
    await assert_submit_blocked(
        db, document, admin_user.user_id, r"分析|analysis|过程|process", r"结构|功能|失效|structure|function|failure"
    )


@pytest.mark.parametrize("flag", [None, False], ids=["missing", "false"])
async def test_pf16_unfinished_wizard_is_rejected(db, make_draft, admin_user, admin_client, flag):
    graph = pump_graph()
    if flag is None:
        del graph["wizardScope"]["wizard_completed"]
    else:
        graph["wizardScope"]["wizard_completed"] = flag
    document = await make_draft(graph)
    await assert_submit_blocked(
        db,
        document,
        admin_user.user_id,
        r"未完成|incomplete|must.*complet",
        r"向导|wizard",
        client=admin_client,
    )
