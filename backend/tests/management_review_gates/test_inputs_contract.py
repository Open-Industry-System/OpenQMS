"""MR-01–08 through the authenticated management-review API and PostgreSQL.

The schedule, applicability checklist, conflict resolution and immutable snapshot
reads express the approved behavior for features without a native route yet.
Native create/update, aggregation and output routes remain separate controls.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram
from app.models.erp import ERPConnection, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.supplier import Supplier

pytestmark = pytest.mark.requires_db

REVIEWS = "/api/management-reviews"
RANGE = {"period_start": "2026-10-01", "period_end": "2026-11-30", "as_of": "2026-11-30T23:59:00+08:00"}
REVIEW_DAY = date(2026, 12, 8)
IN_SCOPE = datetime(2026, 11, 23, 4, tzinfo=UTC)
AFTER_CUTOFF = datetime(2026, 12, 1, 4, tzinfo=UTC)
INVALID = {400, 409, 422}
DENIED = {403, 404}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def path(review):
    return f"{REVIEWS}/{review.review_id}"


async def factory_review(mr, **overrides):
    return await mr.add_review(
        product_line_code=None, workflow_data={"product_line_codes": [mr.line, mr.other_line_code]}, **overrides,
    )


async def collect(case, review, *, action="collect-data", range_fields=None):
    return await case.api.post(f"{path(review)}/{action}", headers=case.manager, json=range_fields or RANGE)


async def events(case, record_id, table="management_reviews"):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == record_id, AuditLog.table_name == table,
    ).order_by(AuditLog.operated_at, AuditLog.log_id)))


def review_request(case, **overrides):
    return {
        "title": "PV-42 泵阀线管理评审", "review_date": REVIEW_DAY.isoformat(),
        "factory_id": str(case.factory_id), "product_line_code": case.line,
        "chair_person_id": str(case.chair_id), "participants": [{"user_id": str(case.engineer_id)}],
        **RANGE,
    } | overrides


async def audit_finding(case, *, line=None, factory=None, category="internal", when=IN_SCOPE, closed_at=None):
    factory = factory or case.factory_id
    line = line or case.line
    tag = uuid4().hex[:8]
    program = AuditProgram(
        program_no=f"MR-AP-{tag}", program_year=2026, audit_type="process", scope="PV-42 OP20",
        criteria="CP-PV42 V2", status="active", created_by=case.engineer_id, factory_id=factory,
        product_line_code=line,
    )
    case.db.add(program)
    await case.db.flush()
    audit = AuditPlan(
        plan_no=f"MR-AUD-{tag}", program_id=program.program_id, audit_scope="PV-42 泵阀线过程审核",
        audit_criteria="CP-PV42 V2", planned_date=when.date(), actual_date=when.date(), status="in_progress",
        checklist=[{"shift": "night", "result": "not_covered", "reason": "夜班待补审"}],
        created_by=case.engineer_id, created_at=when, factory_id=factory, product_line_code=line,
        audit_category=category,
    )
    case.db.add(audit)
    await case.db.flush()
    finding = AuditFinding(
        audit_id=audit.audit_id, factory_id=factory, finding_type="major_nc", description="IA-F01 首件验证缺证据",
        status="closed" if closed_at else "open", closed_at=closed_at, created_at=when, created_by=case.engineer_id,
    )
    case.db.add(finding)
    await case.db.flush()
    return audit, finding


async def iqc_records(case):
    tag = uuid4().hex[:8]
    supplier = Supplier(supplier_no=f"MR-SUP-{tag}", name="PV-42 密封圈供方", short_name=f"MR-{tag}",
                        factory_id=case.factory_id, product_scope=case.line, created_by=case.engineer_id)
    case.db.add(supplier)
    await case.db.flush()
    common = {"supplier_id": supplier.supplier_id, "factory_id": case.factory_id, "product_line_code": case.line,
              "part_no": "OR-PV42", "inspection_date": IN_SCOPE.date(), "judged_at": IN_SCOPE,
              "judged_by": case.engineer_id, "status": "judged", "created_at": IN_SCOPE}
    originals = [IqcInspection(
        inspection_no=f"MR-IQC-{tag}-{idx}", lot_no="L1120" if idx == 48 else f"LOT-{tag}-{idx}",
        inspection_result="accepted" if idx < 48 else "rejected" if idx == 48 else "concession", **common,
    ) for idx in range(50)]
    case.db.add_all(originals)
    await case.db.flush()
    repeat = IqcInspection(
        inspection_no=f"MR-IQC-{tag}-R1", lot_no="L1120", inspection_result="accepted", re_inspection=True,
        parent_inspection_id=originals[48].inspection_id, **common,
    )
    case.db.add(repeat)
    await case.db.flush()
    return originals, repeat


async def shipment_sync(case, status, *, checkpoint=None):
    connection = ERPConnection(name="PV-42 发运与保修", connector_type="mock", config={},
                               factory_id=case.factory_id, product_line_code=case.line, created_by=case.manager_id)
    case.db.add(connection)
    await case.db.flush()
    job = ERPSyncJob(connection_id=connection.connection_id, factory_id=case.factory_id, data_type="shipments",
                     status=status, checkpoint=checkpoint, error_message="发运来源未返回完整批次" if status == "failed" else None)
    case.db.add(job)
    await case.db.flush()
    return job


@pytest.mark.parametrize("state,covered", [("closed", True), ("draft", False)])
async def test_mr01_annual_coverage_counts_effective_reviews_only(mr, state, covered):
    scheduled = date(2026, 6, 19)
    review = await mr.add_review(status=state, review_date=scheduled,
                                 report_status="final" if covered else "none",
                                 actual_date=scheduled if covered else None,
                                 manual_inputs={"standards": ["IATF16949"]})
    schedule = checked(await mr.api.get(f"{REVIEWS}/schedule", headers=mr.manager,
                                       params={"year": 2026, "as_of": "2026-12-31", "product_line_code": mr.line}))
    entry, = [item for item in schedule["items"] if item["product_line_code"] == mr.line]
    assert entry["annual_requirement_met"] is covered
    if covered:
        assert str(review.review_id) in entry["completed_review_ids"]
    else:
        assert entry["state"] in {"due", "overdue"} and not entry["completed_review_ids"]


async def test_mr01_repeat_risk_assessment_preserves_one_decision_and_owner(mr):
    review = await mr.add_review()
    _, finding = await audit_finding(mr)
    endpoint = f"{path(review)}/additional-review-assessments"
    payload = {
        "risk_id": str(finding.finding_id), "source_type": "audit_finding", "decision": "schedule",
        "reason": "重大不符合重复，客户要求符合性风险升高", "owner_id": str(mr.chair_id),
        "scheduled_for": "2026-12-15",
    }
    first = checked(await mr.api.post(endpoint, headers=mr.manager, json=payload))
    repeated = await mr.api.post(endpoint, headers=mr.manager, json=payload)
    assert repeated.is_success or repeated.status_code == 409, repeated.text
    result, = checked(await mr.api.get(endpoint, headers=mr.manager))["items"]
    assert result["assessment_id"] == first["assessment_id"]
    assert all(result[key] == value for key, value in payload.items())


async def test_mr02_create_review_persists_chair_participants_scope_and_period(mr):
    payload = review_request(mr)
    created = checked(await mr.api.post(REVIEWS, headers=mr.manager, json=payload))
    assert created["status"] == "draft" and created["doc_no"]
    persisted = checked(await mr.api.get(f"{REVIEWS}/{created['review_id']}", headers=mr.manager))
    assert all(persisted[key] == payload[key] for key in ("product_line_code", "chair_person_id", "participants", "review_date"))
    assert persisted["period_start"] == payload["period_start"] and persisted["period_end"] == payload["period_end"]
    assert datetime.fromisoformat(persisted["as_of"]) == datetime.fromisoformat(payload["as_of"])


@pytest.mark.parametrize("invalid", ["reversed_period", "cutoff_after_review", "unauthorized_line"])
async def test_mr02_rejects_invalid_period_and_unauthorized_line_before_creating(mr, invalid):
    payload = review_request(mr)
    if invalid == "reversed_period":
        payload["period_start"] = "2026-12-01"
    elif invalid == "cutoff_after_review":
        payload["as_of"] = "2026-12-09T10:00:00+08:00"
    response = await mr.api.post(REVIEWS, headers=mr.other_line if invalid == "unauthorized_line" else mr.manager, json=payload)
    detail = response.json().get("detail") if response.status_code < 500 else response.text
    if invalid == "unauthorized_line":
        assert response.status_code in DENIED, detail
    else:
        assert response.status_code in INVALID, detail
        fragment = ("period", "期间", "起始", "结束") if invalid == "reversed_period" else ("as_of", "cutoff", "截止")
        assert any(value in str(detail).lower() for value in fragment), detail
    stored = await mr.db.scalar(select(ManagementReview).where(ManagementReview.title == payload["title"]))
    assert stored is None


async def test_mr02_draft_chair_change_is_audited_and_visible(mr):
    review = await mr.add_review(chair_person_id=mr.manager_id)
    response = checked(await mr.api.put(path(review), headers=mr.manager, json={"chair_person_id": str(mr.chair_id)}))
    assert response["chair_person_id"] == str(mr.chair_id)
    audit, = await events(mr, review.review_id)
    assert audit.operated_by == mr.manager_id
    assert audit.changed_fields["chair_person_id"] == {"before": str(mr.manager_id), "after": str(mr.chair_id)}


REQUIRED_TOPICS = {
    "previous_review_actions", "external_factors", "customer_satisfaction", "quality_goals", "process_performance",
    "product_conformity", "capa_stats", "equipment_monitoring", "internal_audits", "supplier_performance",
    "resource_adequacy", "risk_action_effectiveness", "improvement_opportunities", "copq", "process_efficiency",
    "manufacturing_feasibility", "maintenance_performance", "warranty_performance", "customer_scorecard",
    "fmea_risks", "field_failures",
}


async def test_mr03_iatf_review_exposes_required_and_applicable_input_topics(mr):
    review = await mr.add_review(manual_inputs={"standards": ["ISO9001", "IATF16949"]})
    checklist = checked(await mr.api.get(f"{path(review)}/input-checklist", headers=mr.manager))["items"]
    topics = {item["key"]: item for item in checklist}
    assert topics.keys() >= REQUIRED_TOPICS
    assert topics["quality_goals"]["source_type"] == "system"
    assert topics["copq"]["source_type"] in {"manual", "system_or_manual"}
    assert topics["warranty_performance"]["state"] in {"pending", "applicability_pending"}


@pytest.mark.parametrize("reason", [None, "合同不包含本产品的保修范围"])
async def test_mr03_not_applicable_needs_decision_maker_and_reason(mr, reason):
    review = await mr.add_review()
    endpoint = f"{path(review)}/input-checklist/warranty_performance"
    response = await mr.api.put(endpoint, headers=mr.manager, json={"state": "not_applicable", "reason": reason})
    if not reason:
        assert response.status_code in INVALID, response.text
        checklist = checked(await mr.api.get(f"{path(review)}/input-checklist", headers=mr.manager))["items"]
        assert next(item for item in checklist if item["key"] == "warranty_performance")["state"] != "not_applicable"
    else:
        decision = checked(response)
        assert (decision["state"], decision["reason"], decision["decided_by"]) == (
            "not_applicable", reason, str(mr.manager_id),
        )


async def test_mr04_named_line_collects_its_quality_goals_and_audit_rows_only(mr):
    review = await mr.add_review()
    own = await mr.add_goal(doc_no="QG-2026-014", actual_value="96%")
    await mr.add_goal(product_line_code=mr.other_line_code, actual_value="100%")
    await mr.add_goal(factory_id=mr.other_factory_id, product_line_code=mr.other_factory_line, actual_value="100%")
    audit, major = await audit_finding(mr)
    await audit_finding(mr, line=mr.other_line_code)
    await audit_finding(mr, factory=mr.other_factory_id, line=mr.other_factory_line)
    await audit_finding(mr, category="customer")
    collected = checked(await collect(mr, review))["data_package"]
    assert collected["scope"] == {"factory_id": str(mr.factory_id), "product_line_codes": [mr.line]}
    goals, = collected["inputs"]["quality_goals"]["items"]
    assert goals["record_id"] == str(own.goal_id)
    assert Decimal(str(goals["actual_value"])) == 96 and goals["status"] == "not_achieved"
    audits = collected["inputs"]["internal_audits"]
    assert audits["open_major_finding_ids"] == [str(major.finding_id)]
    assert audits["uncovered_scope"] == [{"audit_id": str(audit.audit_id), "shift": "night"}]


async def test_mr04_factory_level_audit_total_does_not_include_other_factories_or_categories(mr):
    review = await factory_review(mr)
    await audit_finding(mr)
    await audit_finding(mr, factory=mr.other_factory_id, line=mr.other_factory_line)
    await audit_finding(mr, category="customer")
    response = await collect(mr, review)
    await mr.db.refresh(review, attribute_names=("data_package",))
    snapshot = review.data_package or {}
    total = (snapshot.get("inputs") or snapshot).get("internal_audits", {}).get("total_findings")
    assert (response.is_success, total) == (True, 1), f"HTTP {response.status_code}; 持久化审核发现数 {total}"
    assert response.json()["data_package"] == snapshot


async def test_mr04_iqc_numerator_excludes_reinspection_and_keeps_sources_readable(mr):
    review = await mr.add_review()
    originals, duplicate = await iqc_records(mr)
    response = await collect(mr, review)
    await mr.db.refresh(originals[48])
    assert originals[48].inspection_result == "rejected"
    snapshot = checked(response)["data_package"]
    input_row = snapshot["inputs"]["product_conformity"]["iqc_first_pass_batches"]
    assert (input_row["numerator"], input_row["denominator"]) == (48, 50)
    assert Decimal(str(input_row["actual_value"])) == 96
    assert {row["record_id"] for row in input_row["sources"] if row["included"]} == {
        str(row.inspection_id) for row in originals
    }
    repeated, = [row for row in input_row["sources"] if row["record_id"] == str(duplicate.inspection_id)]
    assert repeated["included"] is False and repeated["exclusion_reason"]


async def test_mr05_collect_cannot_overwrite_an_active_review_package(mr):
    original = {**RANGE, "snapshot_id": str(uuid4()), "inputs": {"quality_goals": {"actual_value": 96}}}
    review = await mr.add_review(status="in_review", data_package=original)
    response = await collect(mr, review)
    assert response.status_code in INVALID, response.text
    await mr.db.refresh(review, attribute_names=("data_package", "status"))
    assert review.status == "in_review" and review.data_package == original


async def test_mr05_refresh_yields_new_snapshot_and_keeps_original_cutoff(mr):
    review = await factory_review(mr)
    _, known = await audit_finding(mr, closed_at=AFTER_CUTOFF)
    _, late = await audit_finding(mr, when=AFTER_CUTOFF)
    old = checked(await collect(mr, review))["data_package"]
    for key in ("period_start", "period_end"):
        assert old[key] == RANGE[key]
    assert datetime.fromisoformat(old["as_of"]) == datetime.fromisoformat(RANGE["as_of"])
    assert old["generated_at"]
    earlier = old["inputs"]["internal_audits"]
    assert earlier["open_major_finding_ids"] == [str(known.finding_id)]
    assert str(late.finding_id) not in str(earlier)

    latest = checked(await collect(mr, review, action="refresh-data", range_fields={
        **RANGE, "period_end": "2026-12-01", "as_of": "2026-12-01T23:59:00+08:00",
    }))["data_package"]
    assert latest["snapshot_id"] != old["snapshot_id"]
    assert latest["inputs"]["internal_audits"]["open_major_finding_ids"] == [str(late.finding_id)]
    original = checked(await mr.api.get(f"{path(review)}/input-snapshots/{old['snapshot_id']}", headers=mr.manager))
    assert original == old


async def test_mr05_failed_source_refresh_preserves_last_verified_snapshot(mr):
    snapshot_id = str(uuid4())
    original = {**RANGE, "snapshot_id": snapshot_id, "generated_at": "2026-12-01T09:00:00+08:00",
                "scope": {"factory_id": str(mr.factory_id), "product_line_codes": [mr.line]},
                "inputs": {"customer_performance": {"state": "available", "numerator": 5, "denominator": 1000}}}
    review = await mr.add_review(status="data_collected", data_package=original)
    failed_job = await shipment_sync(mr, "failed")
    response = await collect(mr, review, action="refresh-data")
    assert response.is_success or response.status_code in {409, 422, 503}, response.text
    if response.is_success:
        failure = response.json()["data_package"]["inputs"]["customer_performance"]
        assert failure["state"] in {"unavailable", "partial"}
        assert failure["last_verified_snapshot_id"] == snapshot_id
        assert failure["source_id"] == str(failed_job.job_id)
    else:
        await mr.db.refresh(review, attribute_names=("data_package",))
        assert review.data_package == original
    stored = checked(await mr.api.get(f"{path(review)}/input-snapshots/{snapshot_id}", headers=mr.manager))
    assert stored == original


@pytest.mark.parametrize("state", ["zero", "unavailable", "partial", "not_applicable"])
async def test_mr06_input_snapshot_distinguishes_zero_missing_partial_and_inapplicable(mr, state):
    warranty = {
        "zero": {"applicable": True, "value": 0, "source_ref": "WARRANTY-2026-11-CLOSED", "complete": True},
        "unavailable": {"applicable": True, "value": None, "required_for_conclusion": True,
                        "owner_id": str(mr.engineer_id), "due_date": "2026-12-04"},
        "partial": {"applicable": True, "value": 0, "source_ref": "WARRANTY-NOV-WEEK-1",
                    "complete": False, "coverage": "仅 11 月第 1 周"},
        "not_applicable": {"applicable": False, "reason": "无适用保修合同", "decided_by": str(mr.manager_id)},
    }[state]
    review = await factory_review(mr, manual_inputs={"warranty_performance": warranty})
    if state in {"unavailable", "partial"}:
        await shipment_sync(mr, "failed", checkpoint=IN_SCOPE if state == "partial" else None)
    snapshot = checked(await collect(mr, review))["data_package"]
    result = snapshot["inputs"]["warranty_performance"]
    assert result["state"] == ("available" if state == "zero" else state)
    if state == "zero":
        assert result["value"] == 0 and result["complete"] is True
        assert result["source_ref"] == warranty["source_ref"]
    elif state == "partial":
        assert result["coverage"] == warranty["coverage"] and result.get("final_value") is None
    else:
        assert result.get("value") is None
        if state == "unavailable":
            assert result["owner_id"] == warranty["owner_id"] and result["due_date"] == warranty["due_date"]
            assert snapshot["ready_to_finalize"] is False
        else:
            assert result["reason"] == warranty["reason"]


def manual_entry(case, *, value=98, evidence="IQC-QG-2026-11-REVIEW", period_end=None):
    return {
        "value": value, "unit": "%", "source_ref": evidence, "submitted_by": str(case.engineer_id),
        "factory_id": str(case.factory_id), "product_line_code": case.line,
        "period_start": RANGE["period_start"], "period_end": period_end or RANGE["period_end"],
    }


async def test_mr07_conflicting_manual_value_needs_explicit_resolution_and_keeps_original(mr):
    original = {**RANGE, "snapshot_id": str(uuid4()), "inputs": {
        "quality_goals": {"actual_value": 96, "source_ref": "QG-2026-014-v1"},
    }}
    review = await mr.add_review(status="data_collected", data_package=original)
    competing = manual_entry(mr)
    updated = checked(await mr.api.put(path(review), headers=mr.manager,
                                      json={"manual_inputs": {"quality_goals": competing}}))
    assert updated["data_package"]["inputs"]["quality_goals"]["actual_value"] == 96
    path_conflicts = f"{path(review)}/input-conflicts/quality_goals"
    conflict = checked(await mr.api.get(path_conflicts, headers=mr.manager))
    assert (conflict["system"]["value"], conflict["manual"]["value"], conflict["state"]) == (96, 98, "unresolved")
    decision = checked(await mr.api.post(f"{path_conflicts}/resolve", headers=mr.manager,
                                        json={"selected_source": "system", "reason": "首次判定采用 48／50"}))
    assert decision["resolved_by"] == str(mr.manager_id) and decision["reason"]
    assert decision["manual"]["source_ref"] == competing["source_ref"]


@pytest.mark.parametrize("kind", ["missing_evidence", "wrong_period"])
async def test_mr07_unusable_manual_material_is_not_marked_accepted(mr, kind):
    review = await mr.add_review(status="data_collected", data_package={**RANGE, "inputs": {
        "quality_goals": {"actual_value": 96, "source_ref": "QG-2026-014-v1"},
    }})
    entry = manual_entry(mr, evidence=None) if kind == "missing_evidence" else manual_entry(mr, period_end="2026-10-31")
    response = await mr.api.put(path(review), headers=mr.manager, json={"manual_inputs": {"quality_goals": entry}})
    if response.is_success:
        body = response.json()
        assert body["manual_inputs"]["quality_goals"].get("state") in {"needs_evidence", "period_mismatch", "pending"}
        assert body["data_package"]["inputs"]["quality_goals"]["actual_value"] == 96
    else:
        assert response.status_code in INVALID, response.text
        detail = str(response.json().get("detail", ""))
        assert any(word in detail.lower() for word in ("source", "period", "证据", "期间", "来源")), detail


async def test_mr08_native_output_list_keeps_pending_and_verified_distinct(mr):
    previous = await mr.add_review(status="closed", review_date=date(2026, 9, 15))
    pending = await mr.add_output(previous, status="in_progress", due_date=date(2026, 12, 6))
    verified = await mr.add_output(previous, status="verified", verified_by=mr.chair_id, verified_at=date(2026, 10, 22))
    items = checked(await mr.api.get(f"{path(previous)}/outputs", headers=mr.manager))
    states = {item["output_id"]: (item["status"], item["verified_by"]) for item in items}
    assert states == {str(pending.output_id): ("in_progress", None), str(verified.output_id): ("verified", str(mr.chair_id))}


async def test_mr08_prior_action_aggregation_excludes_future_and_cross_factory_outputs(mr):
    current = await factory_review(mr)
    previous = await mr.add_review(status="closed", review_date=date(2026, 9, 13))
    open_action = await mr.add_output(previous, status="in_progress", due_date=date(2026, 11, 20), created_at=IN_SCOPE)
    await mr.add_output(previous, status="completed", created_at=IN_SCOPE)
    await mr.add_output(previous, status="verified", verified_by=mr.chair_id, verified_at=IN_SCOPE.date(), created_at=IN_SCOPE)
    foreign = await mr.add_review(status="closed", factory_id=mr.other_factory_id, product_line_code=mr.other_factory_line)
    await mr.add_output(foreign, status="in_progress", created_at=IN_SCOPE)
    await mr.add_output(previous, status="pending", created_at=AFTER_CUTOFF)
    response = await collect(mr, current)
    await mr.db.refresh(current, attribute_names=("data_package",))
    package = current.data_package or {}
    actions = (package.get("inputs") or package).get("previous_review_actions", {})
    counts = tuple(actions.get(key) for key in ("total_outputs", "in_progress", "verified"))
    assert (response.is_success, counts) == (True, (3, 1, 1)), f"HTTP {response.status_code}; 持久化行动数 {counts}"
    assert actions["overdue_output_ids"] == [str(open_action.output_id)]


async def test_mr08_postponing_prior_action_preserves_original_owner_and_due_date(mr):
    previous = await mr.add_review(status="closed", review_date=date(2026, 9, 13))
    original = date(2026, 11, 20)
    new = date(2026, 12, 10)
    output = await mr.add_output(previous, status="in_progress", due_date=original, responsible_id=mr.engineer_id)
    revised = checked(await mr.api.put(f"{path(previous)}/outputs/{output.output_id}", headers=mr.manager, json={
        "due_date": new.isoformat(), "responsible_id": str(mr.chair_id), "reason": "需等待下一批复检",
    }))
    assert revised["due_date"] == new.isoformat() and revised["responsible_id"] == str(mr.chair_id)
    changes = [event for event in await events(mr, output.output_id, "review_outputs") if event.action == "UPDATE"]
    assert len(changes) == 1 and changes[0].operated_by == mr.manager_id
    assert changes[0].changed_fields["due_date"] == {"before": original.isoformat(), "after": new.isoformat()}
    assert changes[0].changed_fields["responsible_id"] == {"before": str(mr.engineer_id), "after": str(mr.chair_id)}
    await mr.db.refresh(output)
    assert output.status == "in_progress"


async def test_mr08_refresh_keeps_same_source_action_without_copying_it(mr):
    previous = await mr.add_review(status="closed", review_date=date(2026, 9, 13))
    output = await mr.add_output(previous, status="in_progress", created_at=IN_SCOPE)
    current = await factory_review(mr)
    old = checked(await collect(mr, current))["data_package"]
    new = checked(await collect(mr, current, action="refresh-data"))["data_package"]
    for package in (old, new):
        carried = package["inputs"]["previous_review_actions"]["items"]
        assert [row["source_output_id"] for row in carried] == [str(output.output_id)]
    stored = await mr.db.scalars(select(ReviewOutput).where(ReviewOutput.review_id.in_([previous.review_id, current.review_id])))
    assert [row.output_id for row in stored] == [output.output_id]
