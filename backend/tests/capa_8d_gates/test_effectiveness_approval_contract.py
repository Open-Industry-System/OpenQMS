"""8D-08–15 through the public CAPA API.

The corrective-actions, effectiveness-verifications and d3/containment-release
paths describe proposed contracts for evidence that has no dedicated API yet.
Stage transitions, prevention actions and document decisions use existing APIs.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.capa import CapaRootCauseVerification
from app.models.control_plan import ControlPlan
from app.models.control_plan_version import ControlPlanVersion
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.services.agent import provider_adapter
from app.services.version_service import compute_pg_jsonb_hash

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

OCCURRENCE = "定位销磨损导致错模"
ESCAPE = "未执行换模首件外径检查"
CORRECTION = "更换定位销并启用换模首件检查"
SCOPE = "OP20"
PART = "OR-PV42"
IMPLEMENTED = "2026-11-19T14:00:00+08:00"
REJECTED = {400, 409, 422}


def path(report):
    return f"/api/capa/{report.report_id}"


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


async def advance(case, report, target, *, actor="engineer", **fields):
    return await case.api.post(
        f"{path(report)}/advance", headers=getattr(case, actor), json={"target_state": target, **fields},
    )


async def state(case, report):
    return checked(await case.api.get(path(report), headers=case.viewer))["status"]


async def events(case, report, action):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == report.report_id, AuditLog.action == action,
    )))


async def corrective_case(case):
    report = await case.add_report(status="D5_CORRECTION", d4_root_cause=OCCURRENCE, d3_interim="L1120 500 件隔离")
    causes = [CapaRootCauseVerification(
        capa_id=report.report_id, factory_id=report.factory_id, root_cause_text=cause,
        method=method, result=f"现场记录已核实：{cause}", is_verified=True, conclusion="passed",
        evidence_attachments=[{"name": evidence, "url": f"/fixtures/{evidence}"}],
        verified_by=case.engineer_id, verified_at=datetime(2026, 11, 18, 8, tzinfo=UTC),
    ) for cause, method, evidence in (
        (OCCURRENCE, "reproduction", "TOOL-OP20.pdf"), (ESCAPE, "observation", "FIRST-ARTICLE-OP20.pdf"),
    )]
    case.db.add_all(causes)
    await case.db.flush()
    return report, causes


async def test_8d08_two_measures_retain_their_confirmed_causes_and_owned_verification(eightd_case):
    case = eightd_case
    report, causes = await corrective_case(case)
    endpoint = f"{path(report)}/corrective-actions"
    actions = []
    for cause, name, verification in zip(
        causes, ("更换定位销", "启用换模首件检查"), ("复核工装点检记录", "逐批核对首件实测值"), strict=True,
    ):
        action = checked(await case.api.post(endpoint, headers=case.engineer, json={
            "verification_id": str(cause.verification_id), "description": name,
            "owner_id": str(case.engineer_id), "planned_date": "2026-11-19",
            "process_step": SCOPE, "verification_method": verification,
        }))
        actions.append(action)
    stored = checked(await case.api.get(endpoint, headers=case.viewer))["items"]
    assert {row["verification_id"] for row in stored} == {str(cause.verification_id) for cause in causes}
    assert {row["description"] for row in stored} == {item["description"] for item in actions}
    assert all(row["owner_id"] == str(case.engineer_id) and row["verification_method"] for row in stored)
    assert checked(await advance(case, report, "D6_VERIFICATION"))["capa"]["status"] == "D6_VERIFICATION"


@pytest.mark.parametrize("draft", [None, "临时再分选一周", "只更换定位销，漏检控制未安排"], ids=["empty", "containment_only", "one_cause_left"])
async def test_8d08_text_cannot_complete_d5_without_a_measure_for_each_cause(eightd_case, draft):
    case = eightd_case
    report, _ = await corrective_case(case)
    if draft is not None:
        checked(await case.api.put(path(report), headers=case.engineer, json={"d5_correction": draft}))
    response = await advance(case, report, "D6_VERIFICATION")
    assert await state(case, report) == "D5_CORRECTION", response.text
    assert response.status_code in REJECTED, response.text


def effectiveness_payload():
    return {
        "implemented_at": IMPLEMENTED,
        "implementation_references": ["TOOL-CHANGE-OP20", "GAUGE-CHECK-OP20", "WI-OP20-V2"],
        "criteria": {"minimum_lots": 3, "minimum_sample_per_lot": 80, "max_nonconforming_per_lot": 0,
                     "spec_revision": "B", "process_step": SCOPE, "part_no": PART,
                     "diameter_lower_mm": 41.95, "diameter_upper_mm": 42.05},
        "lots": [{
            "lot_no": lot, "sample_qty": 80, "nonconforming_qty": 0, "measured_at": measured,
            "spec_revision": "B", "process_step": SCOPE, "part_no": PART,
            "first_article_diameter_mm": diameter, "reference": f"FA-{lot}",
        } for lot, measured, diameter in (
            ("L1121", "2026-11-20T09:00:00+08:00", 42.01),
            ("L1122", "2026-11-21T09:00:00+08:00", 42.00),
            ("L1123", "2026-11-22T09:00:00+08:00", 41.99),
        )],
    }


async def test_8d09_three_independent_post_change_lots_prove_effectiveness(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D6_VERIFICATION", d5_correction=CORRECTION)
    endpoint = f"{path(report)}/effectiveness-verifications"
    submitted = checked(await case.api.post(endpoint, headers=case.engineer, json=effectiveness_payload()))
    reviewed = checked(await case.api.get(endpoint, headers=case.viewer))["items"]
    saved, = [row for row in reviewed if row["verification_id"] == submitted["verification_id"]]
    assert saved["result"] == "passed"
    assert [lot["lot_no"] for lot in saved["lots"]] == ["L1121", "L1122", "L1123"]
    assert sum(lot["sample_qty"] for lot in saved["lots"]) == 240
    assert all(lot["nonconforming_qty"] == 0 and lot["reference"] for lot in saved["lots"])
    assert checked(await advance(case, report, "D7_PREVENTION"))["capa"]["status"] == "D7_PREVENTION"


@pytest.mark.parametrize("draft", [None, "已更换定位销并培训，见点检照片"], ids=["empty", "implementation_only"])
async def test_8d09_implementation_note_cannot_replace_effectiveness_evidence(eightd_case, draft):
    case = eightd_case
    report = await case.add_report(status="D6_VERIFICATION", d5_correction=CORRECTION)
    if draft is not None:
        checked(await case.api.put(path(report), headers=case.engineer, json={"d6_verification": draft}))
    response = await advance(case, report, "D7_PREVENTION")
    assert await state(case, report) == "D6_VERIFICATION", response.text
    assert response.status_code in REJECTED, response.text


@pytest.mark.parametrize("defect", ["duplicate_lot", "short", "before_change", "old_spec", "over_limit", "no_measurement"])
async def test_8d09_ineligible_lots_are_retained_with_a_failed_conclusion(eightd_case, defect):
    case = eightd_case
    report = await case.add_report(status="D6_VERIFICATION", d5_correction=CORRECTION)
    body = effectiveness_payload()
    lots = body["lots"]
    if defect == "short":
        lots.pop()
    else:
        bad_lot = {
            "duplicate_lot": {"lot_no": lots[0]["lot_no"]},
            "before_change": {"measured_at": "2026-11-18T09:00:00+08:00"},
            "old_spec": {"spec_revision": "A"},
            "over_limit": {"first_article_diameter_mm": 42.10},
            "no_measurement": {"first_article_diameter_mm": None},
        }[defect]
        lots[-1].update(bad_lot)
    endpoint = f"{path(report)}/effectiveness-verifications"
    failed = checked(await case.api.post(endpoint, headers=case.engineer, json=body))
    assert failed["result"] == "failed"
    assert checked(await case.api.get(endpoint, headers=case.viewer))["items"][-1]["verification_id"] == failed["verification_id"]
    assert (await advance(case, report, "D7_PREVENTION")).status_code in REJECTED
    assert await state(case, report) in {"D6_VERIFICATION", "D5_CORRECTION"}


async def test_8d10_release_records_lots_scope_authorizer_and_actual_execution(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D6_VERIFICATION", d5_correction=CORRECTION, d3_interim="隔离 500 件")
    verified = checked(await case.api.post(
        f"{path(report)}/effectiveness-verifications", headers=case.engineer, json=effectiveness_payload(),
    ))
    body = {"verification_id": verified["verification_id"], "product_line_code": case.product_line_code,
            "lots": ["L1121", "L1122", "L1123"], "effective_at": "2026-11-23T09:00:00+08:00",
            "execution_reference": "WH-PV42-RELEASE-01"}
    endpoint = f"{path(report)}/d3/containment-release"
    denied = await case.api.post(endpoint, headers=case.viewer, json=body)
    assert denied.status_code == 403, denied.text
    assert (await case.api.post(endpoint, headers=case.manager, json={**body, "lots": ["L1120"]})).status_code in REJECTED
    released = checked(await case.api.post(endpoint, headers=case.manager, json=body))
    assert (released["approved_by"], released["lots"], released["execution_reference"]) == (
        str(case.manager_id), body["lots"], body["execution_reference"],
    )


async def test_8d10_release_requires_an_eligible_verification_reference(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D6_VERIFICATION", d5_correction=CORRECTION, d3_interim="L1120 仍在隔离")
    response = await case.api.post(f"{path(report)}/d3/containment-release", headers=case.manager, json={
        "product_line_code": case.product_line_code, "lots": ["L1120"],
        "effective_at": "2026-11-23T09:00:00+08:00", "execution_reference": "WH-PV42-NOT-YET-APPROVED",
    })
    assert response.status_code in REJECTED, response.text
    assert await state(case, report) == "D6_VERIFICATION"


def fmea_graph(control="原点检要求", *, cause=True):
    nodes = [
        {"id": "fm-od", "type": "FailureMode", "name": "密封圈外径超差"},
        {"id": "op20", "type": "ProcessStep", "name": "换模", "prevention_control": control},
    ]
    if cause:
        nodes.append({"id": "fc-tool", "type": "FailureCause", "name": OCCURRENCE})
    edges = [{"source": "fc-tool", "target": "fm-od", "type": "CAUSE_OF"}] if cause else []
    return {"nodes": nodes, "edges": edges}


async def add_fmea(case, report, *, line=None):
    doc = FMEADocument(
        document_no=f"PFMEA-PV42-{uuid4().hex[:10]}", title="PV-42 换模过程风险", fmea_type="PFMEA",
        product_line_code=line or report.product_line_code, factory_id=report.factory_id, status="approved",
        created_by=case.engineer_id, graph_data=fmea_graph(),
    )
    case.db.add(doc)
    await case.db.flush()
    return doc


def d7_action(doc):
    return {"action": "confirmed", "fmea_id": str(doc.fmea_id), "failure_mode_node_id": "fm-od",
            "failure_cause_node_id": "fc-tool", "match_source": "linked"}


async def test_8d11_prevention_action_is_idempotent_pending_and_traceable_in_both_directions(eightd_case):
    case = eightd_case
    report = await case.add_report(status="D7_PREVENTION", d5_correction=CORRECTION, d7_prevention="按换模检查表预防")
    doc = await add_fmea(case, report)
    report.fmea_ref_id, report.fmea_node_id = doc.fmea_id, "fm-od"
    await case.db.flush()
    endpoint = f"{path(report)}/d7-node-actions"
    first = checked(await case.api.post(endpoint, headers=case.engineer, json=d7_action(doc)))
    replay = checked(await case.api.post(endpoint, headers=case.engineer, json=d7_action(doc)))
    assert replay["action_id"] == first["action_id"]
    row, = checked(await case.api.get(endpoint, headers=case.viewer))
    assert (row["status"], row["fmea_id"], row["failure_cause_node_id"]) == ("pending", str(doc.fmea_id), "fc-tool")
    backlinks = checked(await case.api.get(
        f"/api/capa/by-fmea-node/{doc.fmea_id}", headers=case.viewer, params={"fmea_node_id": "fc-tool"},
    ))
    assert any(item["document_no"] == report.document_no for item in backlinks)


@pytest.mark.parametrize("defect", ["wrong_line", "stale_node"])
async def test_8d11_prevention_action_rejects_wrong_line_or_obsolete_node(eightd_case, defect):
    case = eightd_case
    report = await case.add_report(status="D7_PREVENTION", d5_correction=CORRECTION)
    doc = await add_fmea(case, report, line=case.other_line_code if defect == "wrong_line" else None)
    if defect == "stale_node":
        doc.graph_data = fmea_graph(cause=False)
        report.fmea_ref_id, report.fmea_node_id = doc.fmea_id, "fm-od"
        await case.db.flush()
    endpoint = f"{path(report)}/d7-node-actions"
    response = await case.api.post(endpoint, headers=case.engineer, json=d7_action(doc))
    assert response.status_code in {400, 403, 409, 422}, response.text
    assert checked(await case.api.get(endpoint, headers=case.viewer)) == []


async def add_fmea_version(case, report, doc, *, number, snapshot, change_type="approve"):
    version = FMEAVersion(
        fmea_id=doc.fmea_id, factory_id=doc.factory_id, major_no=number, minor_no=0, snapshot=snapshot,
        sha256_hash=await compute_pg_jsonb_hash(case.db, snapshot), change_type=change_type,
        created_by=case.manager_id if change_type == "approve" else case.engineer_id,
        created_at=report.created_at + timedelta(days=number - 1 if number > 1 else -1),
    )
    case.db.add(version)
    await case.db.flush()
    return version


async def add_cp_version(case, report, doc, number, items):
    header = {"title": doc.title, "status": "approved"}
    version = ControlPlanVersion(
        cp_id=doc.cp_id, factory_id=doc.factory_id, major_no=number, minor_no=0, header_snapshot=header,
        items_snapshot=items, sha256_hash=await compute_pg_jsonb_hash(case.db, {"header": header, "items": items}),
        change_type="approve", created_by=case.manager_id,
        created_at=report.created_at + timedelta(days=number - 1 if number > 1 else -1),
    )
    case.db.add(version)
    await case.db.flush()
    return version


def impact_document(kind, doc_id, target, field):
    return {"doc_id": str(doc_id), "key_points": [{
        "target_kind": kind, "expected_action": "modify", "field": field, "target_key": target,
    }], "update_suggestion": "将换模首件外径检查纳入 OP20"}


def mock_provider(monkeypatch, *, affected_docs=()):
    """Only the external text provider is replaced. CAPA still writes review and audit rows."""
    async def client(_db):
        return provider_adapter.ProviderClient(provider="openai", client=object(), model="pv42-gate")

    async def complete_json(_client, _prompt, schema):
        properties = schema.get("properties", {})
        if "affected_docs" in properties:
            return {"affected_docs": list(affected_docs)}
        if "lesson_summary" in properties:
            return {"lesson_summary": "换模首件检查应覆盖关键外径", "tags": ["换模", "首件检查", "外径"]}
        return {"suggestions": []}

    monkeypatch.setattr(provider_adapter, "build_client", client)
    monkeypatch.setattr(provider_adapter, "complete_json", complete_json)


async def analyze(case, report, monkeypatch, affected_docs):
    mock_provider(monkeypatch, affected_docs=affected_docs)
    endpoint = f"{path(report)}/doc-gate/impact"
    submitted = checked(await case.api.post(endpoint, headers=case.engineer))
    assert submitted["status"] == "done", checked(await case.api.get(endpoint, headers=case.viewer))
    return checked(await case.api.get(endpoint, headers=case.viewer))


async def d8_case(case):
    report = await case.add_report(
        status="D8_GATE_PENDING", d4_root_cause=OCCURRENCE, d5_correction=CORRECTION,
        d6_verification="三个后续批各检验 80 件", d7_prevention="核对控制计划和 PFMEA",
    )
    await case.add_verified_cause(report)
    return report


async def test_8d12_impact_analysis_keeps_the_in_scope_document_baseline_and_requested_change(eightd_case, monkeypatch):
    case = eightd_case
    report = await d8_case(case)
    doc = await add_fmea(case, report)
    old = await add_fmea_version(case, report, doc, number=1, snapshot=fmea_graph())
    affected = impact_document("fmea_node", doc.fmea_id, "op20", "prevention_control")
    saved = await analyze(case, report, monkeypatch, [affected])
    entry, = saved["affected_docs"]
    assert (entry["doc_id"], entry["baseline_version_id"], entry["key_points"]) == (
        str(doc.fmea_id), str(old.version_id), affected["key_points"],
    )


async def test_8d12_impact_analysis_cannot_include_same_factory_other_line(eightd_case, monkeypatch):
    case = eightd_case
    report = await d8_case(case)
    outside = await add_fmea(case, report, line=case.other_line_code)
    await add_fmea_version(case, report, outside, number=1, snapshot=fmea_graph())
    mock_provider(monkeypatch, affected_docs=[impact_document("fmea_node", outside.fmea_id, "op20", "prevention_control")])
    endpoint = f"{path(report)}/doc-gate/impact"
    checked(await case.api.post(endpoint, headers=case.engineer))
    assert not checked(await case.api.get(endpoint, headers=case.viewer))["affected_docs"]
    assert (await advance(case, report, "D8_APPROVAL_PENDING")).status_code in REJECTED


async def test_8d12_empty_impact_requires_authorized_person_and_an_explanation(eightd_case, monkeypatch):
    case = eightd_case
    report = await d8_case(case)
    await analyze(case, report, monkeypatch, [])
    endpoint = f"{path(report)}/doc-gate/confirm-no-affected"
    assert (await advance(case, report, "D8_APPROVAL_PENDING")).status_code in REJECTED
    assert (await case.api.post(endpoint, headers=case.viewer)).status_code == 403
    assert (await case.api.post(endpoint, headers=case.engineer, json={"reason": " "})).status_code in REJECTED
    justification = "现有 OP20 控制已经覆盖该缺陷，核查清单 PV42-REVIEW-01"
    confirmed = checked(await case.api.post(endpoint, headers=case.engineer, json={"reason": justification}))
    assert confirmed["decision"] == "passed" and confirmed["no_affected_confirmed"] is True
    decision, = await events(case, report, "DOC_GATE_PASSED")
    assert decision.operated_by == case.engineer_id and decision.changed_fields["reason"] == justification


@pytest.mark.parametrize("revision", ["approved_control", "title_only", "draft_control"])
async def test_8d13_document_audit_requires_approved_content_covering_the_actual_change(eightd_case, monkeypatch, revision):
    case = eightd_case
    report = await d8_case(case)
    doc = await add_fmea(case, report)
    await add_fmea_version(case, report, doc, number=1, snapshot=fmea_graph())
    await analyze(case, report, monkeypatch, [impact_document("fmea_node", doc.fmea_id, "op20", "prevention_control")])
    edited = fmea_graph("启用换模首件外径及隔离反应计划")
    if revision == "title_only":
        edited = fmea_graph()
        edited["nodes"][0]["name"] = "重新命名的失效模式"
    if revision == "draft_control":
        doc.status = "draft"
    new = await add_fmea_version(case, report, doc, number=2, snapshot=edited,
                                 change_type="minor" if revision == "draft_control" else "approve")
    result = checked(await case.api.post(f"{path(report)}/doc-gate/audit", headers=case.engineer))
    audit, = result["audits"]
    if revision == "approved_control":
        assert result["decision"] == "passed" and audit["covered_count"] == 1
        assert audit["version_after"]["version_id"] == str(new.version_id)
        assert checked(await advance(case, report, "D8_APPROVAL_PENDING"))["capa"]["status"] == "D8_APPROVAL_PENDING"
    else:
        assert result["decision"] == "blocked", result
        assert (await advance(case, report, "D8_APPROVAL_PENDING")).status_code in REJECTED
        assert await state(case, report) == "D8_GATE_PENDING"


async def seed_waiver_case(case, monkeypatch):
    report = await d8_case(case)
    cp = ControlPlan(document_no=f"CP-PV42-{uuid4().hex[:10]}", title="OP20 控制计划", factory_id=report.factory_id,
                     product_line_code=report.product_line_code, status="approved", created_by=case.engineer_id)
    case.db.add(cp)
    await case.db.flush()
    previous = {"item_id": "old-od", "product_characteristic": "外径", "control_method": "旧巡检", "reaction_plan": "隔离"}
    await add_cp_version(case, report, cp, 1, [previous])
    first = impact_document("cp_item", cp.cp_id, "old-od", "control_method")
    second = {**first["key_points"][0], "field": "reaction_plan"}
    await analyze(case, report, monkeypatch, [{**first, "key_points": [*first["key_points"], second]}])
    replacement = {**previous, "item_id": "new-od", "control_method": "换模首件实测", "reaction_plan": "停机及隔离"}
    latest = await add_cp_version(case, report, cp, 2, [replacement])
    result = checked(await case.api.post(f"{path(report)}/doc-gate/audit", headers=case.engineer))
    assert result["decision"] == "blocked"
    items = [{"doc_type": "control_plan", "doc_id": str(cp.cp_id), "target_key": "old-od", "field": field}
             for field in ("control_method", "reaction_plan")]
    return report, cp, replacement, latest, items


async def test_8d14_defer_keeps_gate_closed_with_responsibility_and_deadline(eightd_case, monkeypatch):
    case = eightd_case
    report, *_ = await seed_waiver_case(case, monkeypatch)
    base = f"{path(report)}/doc-gate"
    deadline = (datetime.now(UTC).date() + timedelta(days=7)).isoformat()
    noted = checked(await case.api.post(f"{base}/defer", headers=case.engineer, json={
        "reason": "等现场反应计划签核", "owner_id": str(case.engineer_id), "deadline": deadline,
    }))
    recorded = checked(await case.api.get(f"{base}/decision", headers=case.viewer))
    assert noted["decision"] == recorded["decision"] == "deferred"
    assert (recorded["defer_owner"], recorded["defer_deadline"]) == (str(case.engineer_id), deadline)
    assert (await advance(case, report, "D8_APPROVAL_PENDING")).status_code in REJECTED
    assert await state(case, report) == "D8_GATE_PENDING"


@pytest.mark.parametrize("stale", [False, True], ids=["current_exact_waiver", "document_changed_after_waiver"])
async def test_8d14_waiver_covers_only_exact_items_and_cannot_follow_a_new_version(eightd_case, monkeypatch, stale):
    case = eightd_case
    report, cp, replacement, latest, items = await seed_waiver_case(case, monkeypatch)
    endpoint = f"{path(report)}/doc-gate/waiver"
    for request in ({"reason": "旧行已按现场确认替换"},
                    {"reason": "仅豁免一项", "items": items[:1]},
                    {"reason": "不适用类型", "items": [{**items[0], "doc_type": "fmea"}]}):
        response = await case.api.post(endpoint, headers=case.manager, json=request)
        assert response.status_code in REJECTED, response.text
    waived = checked(await case.api.post(endpoint, headers=case.manager, json={
        "reason": "两个修改点已在替换行落实，工序负责人确认表 ALT-OP20", "items": items,
    }))
    assert waived["decision"] == "passed"
    assert {item["field"] for item in waived["waiver_items"]} == {"control_method", "reaction_plan"}
    assert all(item["latest_version_id"] == str(latest.version_id) for item in waived["waiver_items"])
    if stale:
        await add_cp_version(case, report, cp, 3, [{**replacement, "reaction_plan": "复核后停机及隔离"}])
    response = await advance(case, report, "D8_APPROVAL_PENDING")
    if stale:
        assert response.status_code in REJECTED, response.text
        assert await state(case, report) == "D8_GATE_PENDING"
    else:
        assert checked(response)["capa"]["status"] == "D8_APPROVAL_PENDING"


async def approve_ready(case, monkeypatch):
    report = await d8_case(case)
    doc = await add_fmea(case, report)
    await add_fmea_version(case, report, doc, number=1, snapshot=fmea_graph())
    await analyze(case, report, monkeypatch, [impact_document("fmea_node", doc.fmea_id, "op20", "prevention_control")])
    await add_fmea_version(case, report, doc, number=2, snapshot=fmea_graph("已写入换模首件检查"))
    reviewed = checked(await case.api.post(f"{path(report)}/doc-gate/audit", headers=case.engineer))
    assert reviewed["decision"] == "passed"
    assert checked(await advance(case, report, "D8_APPROVAL_PENDING"))["capa"]["status"] == "D8_APPROVAL_PENDING"
    return report, doc


async def test_8d15_only_approver_closes_the_reviewed_record_and_leaves_an_audit(eightd_case, monkeypatch):
    case = eightd_case
    report, _ = await approve_ready(case, monkeypatch)
    review = await case.outcome_expectation(report)
    denied = await advance(case, report, "D8_CLOSURE", **review)
    assert denied.status_code == 403, denied.text
    assert await state(case, report) == "D8_APPROVAL_PENDING"
    conclusion = "确认后续 3 批、控制计划和 PFMEA 审核全部通过"
    approved = checked(await advance(
        case, report, "D8_CLOSURE", actor="manager", closure_conclusion=conclusion, **review,
    ))["capa"]
    assert approved["status"] == "D8_CLOSURE"
    decision, = await events(case, report, "D8_APPROVED")
    assert decision.operated_by == case.manager_id and decision.operated_at is not None
    assert decision.changed_fields["new_status"] == "D8_CLOSURE"
    assert decision.changed_fields["outcome_review"]["revision"] == review["expected_outcome_revision"]
    assert decision.changed_fields["outcome_review"]["round_id"] == review["expected_review_round_id"]
    stored = checked(await case.api.get(path(report), headers=case.viewer))
    assert stored["d8_closure"] == conclusion
    assert stored.get("closure_version"), "正式关闭必须有可回读的版本"


async def test_8d15_manager_cannot_jump_the_document_gate(eightd_case):
    case = eightd_case
    report = await d8_case(case)
    response = await advance(case, report, "D8_CLOSURE", actor="manager")
    assert response.status_code in REJECTED, response.text
    assert await state(case, report) == "D8_GATE_PENDING"
    assert not await events(case, report, "D8_APPROVED")


async def test_8d15_reject_requires_reason_and_invalidates_approval_until_resubmission(eightd_case, monkeypatch):
    case = eightd_case
    report, _ = await approve_ready(case, monkeypatch)
    review = await case.outcome_expectation(report)
    no_reason = await advance(case, report, "D7_PREVENTION", actor="manager", **review)
    assert no_reason.status_code in REJECTED, no_reason.text
    rejected = checked(await advance(
        case, report, "D7_PREVENTION", actor="manager", reject_reason="补审首件检查反应计划", **review,
    ))
    assert rejected["capa"]["status"] == "D7_PREVENTION"
    action, = await events(case, report, "D8_REJECTED")
    assert action.operated_by == case.manager_id and action.changed_fields["reject_reason"] == "补审首件检查反应计划"
    assert (await advance(case, report, "D8_CLOSURE", actor="manager")).status_code in REJECTED
    assert not await events(case, report, "D8_APPROVED")


async def test_8d15_approval_rechecks_version_when_document_changes_after_review(eightd_case, monkeypatch):
    case = eightd_case
    report, doc = await approve_ready(case, monkeypatch)
    review = await case.outcome_expectation(report)
    await add_fmea_version(case, report, doc, number=3, snapshot=fmea_graph("首件要求已被移除"))
    response = await advance(case, report, "D8_CLOSURE", actor="manager", **review)
    assert response.status_code in REJECTED, response.text
    assert await state(case, report) in {"D8_APPROVAL_PENDING", "D8_GATE_PENDING"}
    assert not await events(case, report, "D8_APPROVED")
