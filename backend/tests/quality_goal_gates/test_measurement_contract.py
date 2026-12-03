"""QG-06–11 measurement gates, using durable IQC, complaint and shipment records.

Period results, their version reads, and approved manual adjustments are proposed
contracts. The native stats and actual-value routes are exercised separately.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.customer_quality import Customer, CustomerComplaint, ShipmentRecord
from app.models.erp import ERPConnection, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier

pytestmark = pytest.mark.requires_db

GOALS = "/api/quality-goals"
PERIOD = "2026-11"
CUTOFF = "2026-11-30T16:00:00Z"
IQC_METRIC = "iqc.first_pass_batches"
CUSTOMER_PPM = "customer_quality.zero_km_ppm"
JUDGMENT = datetime(2026, 11, 13, 9, tzinfo=UTC)
REJECTED = {400, 409, 422}


def checked(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def path(goal, period=PERIOD):
    return f"{GOALS}/{goal.goal_id}/results/{period}"


async def calculate_result(case, goal, *, period=PERIOD, as_of=CUTOFF, headers=None):
    return await case.api.post(f"{path(goal, period)}/calculate", headers=headers or case.manager, json={"as_of": as_of})


async def add_supplier(case, *, line=None, factory_id=None):
    tag = uuid4().hex[:12]
    supplier = Supplier(
        supplier_no=f"QG-IQC-{tag}", name="密封圈供应商 A", short_name=f"PV42-{tag}",
        factory_id=factory_id or case.factory_id, status="approved", product_scope=line or case.line,
        created_by=case.manager_id,
    )
    case.db.add(supplier)
    await case.db.flush()
    return supplier


def inspection(case, supplier, result, *, lot=None, state="judged", at=JUDGMENT, imported_at=None, **overrides):
    tag = uuid4().hex[:12]
    return IqcInspection(**({
        "inspection_no": f"QG-IQC-{tag}", "lot_no": lot or f"QG-{tag}", "part_no": "OR-PV42",
        "supplier_id": supplier.supplier_id, "factory_id": supplier.factory_id,
        "product_line_code": supplier.product_scope, "lot_qty": 500, "sample_qty": 80,
        "defect_qty": int(result in {"rejected", "concession"}), "inspection_result": result,
        "inspection_date": date(2026, 11, 13), "judged_at": at if state == "judged" else None,
        "judged_by": case.manager_id if state == "judged" else None, "status": state,
        "created_at": imported_at or at, "updated_at": imported_at or at,
    } | overrides))


async def seed_iqc_result(case, *, accepted=48, rejected=1, concession=1, line=None, factory_id=None):
    supplier = await add_supplier(case, line=line, factory_id=factory_id)
    rows = [
        inspection(case, supplier, result, lot="L1120" if result == "rejected" and index == 0 else None)
        for result, quantity in (("accepted", accepted), ("rejected", rejected), ("concession", concession))
        for index in range(quantity)
    ]
    case.db.add_all(rows)
    await case.db.flush()
    return rows


async def seed_customer_ppm(case, *, shipments=None, defects=0, sync_status="completed", line=None):
    line = line or case.line
    customer = Customer(
        customer_code=f"QG-{uuid4().hex[:12]}", name="客户 A", factory_id=case.factory_id,
        created_by=case.manager_id, ppm_target=1000,
    )
    connection = ERPConnection(
        name="PV-42 月度发运数据", connector_type="mock", config={},
        product_line_code=line, factory_id=case.factory_id, created_by=case.manager_id,
    )
    case.db.add_all([customer, connection])
    await case.db.flush()
    case.db.add(ERPSyncJob(
        connection_id=connection.connection_id, factory_id=case.factory_id, data_type="shipments",
        status=sync_status, checkpoint=datetime.fromisoformat(CUTOFF) if sync_status == "completed" else None,
        error_message="发运同步未完成" if sync_status == "failed" else None,
    ))
    if shipments is not None:
        case.db.add(ShipmentRecord(
            customer_id=customer.customer_id, product_line_code=line, factory_id=case.factory_id,
            shipment_date=date(2026, 11, 5), quantity=shipments, batch_no="PV42-NOV",
        ))
    for index in range(defects):
        case.db.add(CustomerComplaint(
            complaint_no=f"QG-{uuid4().hex[:12]}", customer_id=customer.customer_id,
            product_line_code=line, factory_id=case.factory_id, product_id="PV-42",
            category="function", severity="轻微", status="closed", serial_number=f"PV42-NOV-{index}",
            impact_qty=1, defect_desc="客户 0 公里进货检验确认渗漏", received_date=date(2026, 11, 15),
            closed_at=datetime(2026, 11, 18, tzinfo=UTC), created_at=datetime(2026, 11, 15, tzinfo=UTC),
            created_by=case.manager_id,
        ))
    await case.db.flush()
    return customer


async def read_result(case, goal, *, period=PERIOD, version=None):
    params = {"version": version} if version is not None else None
    return checked(await case.api.get(path(goal, period), headers=case.manager, params=params))


def assert_value(result, numerator, denominator, actual, status):
    assert (result["numerator"], result["denominator"], result["status"]) == (numerator, denominator, status)
    if actual is None:
        assert result["actual_value"] is None
    else:
        assert Decimal(str(result["actual_value"])) == Decimal(actual)


def source_map(result):
    sources = result["sources"]
    by_id = {item["record_id"]: item for item in sources}
    assert len(by_id) == len(sources), "一个来源凭证只能计一次"
    return by_id


async def test_qg06_first_judgment_excludes_pending_cancelled_reinspection_and_duplicate(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    originals = await seed_iqc_result(qg)
    accepted, rejected, concession = originals[0], originals[48], originals[49]
    supplier = await qg.db.get(Supplier, rejected.supplier_id)
    reinspection = inspection(qg, supplier, "accepted", lot=rejected.lot_no, re_inspection=True,
                              parent_inspection_id=rejected.inspection_id, at=datetime(2026, 11, 18, tzinfo=UTC))
    pending = inspection(qg, supplier, "pending", state="pending")
    cancelled = inspection(qg, supplier, "pending", state="cancelled")
    duplicate = inspection(qg, supplier, "accepted", lot=accepted.lot_no,
                           imported_at=datetime(2026, 11, 13, 10, tzinfo=UTC))
    qg.db.add_all([reinspection, pending, cancelled, duplicate])
    foreign_line, = await seed_iqc_result(qg, accepted=1, rejected=0, concession=0, line=qg.other_line_code)
    foreign_factory, = await seed_iqc_result(
        qg, accepted=1, rejected=0, concession=0, line=qg.other_factory_line, factory_id=qg.other_factory_id,
    )

    result = checked(await calculate_result(qg, goal))
    assert_value(result, 48, 50, "96", "not_achieved")
    sources = source_map(result)
    included = {key for key, item in sources.items() if item["included_in_denominator"]}
    assert included == {str(row.inspection_id) for row in originals}
    assert {key for key, item in sources.items() if item["included_in_numerator"]} == {
        str(row.inspection_id) for row in originals[:48]
    }
    assert sources[str(rejected.inspection_id)]["judgment"] == "rejected"
    assert sources[str(concession.inspection_id)]["judgment"] == "concession"
    assert {str(foreign_line.inspection_id), str(foreign_factory.inspection_id)}.isdisjoint(sources)
    for row in (reinspection, pending, cancelled, duplicate):
        excluded = sources[str(row.inspection_id)]
        assert not excluded["included_in_denominator"] and not excluded["included_in_numerator"]
        assert excluded["exclusion_reason"]
    assert (await read_result(qg, goal))["result_id"] == result["result_id"]


async def test_qg06_counts_original_signed_result_after_concession_and_close(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    accepted, concession = await seed_iqc_result(qg, accepted=1, rejected=0, concession=1)
    accepted.status = concession.status = "closed"
    original = AuditLog(
        table_name="iqc_inspections", record_id=concession.inspection_id, action="UPDATE",
        factory_id=qg.factory_id, operated_by=qg.manager_id, operated_at=JUDGMENT,
        changed_fields={"status": {"after": "judged"}, "inspection_result": "rejected"},
    )
    qg.db.add(original)
    await qg.db.flush()

    result = checked(await calculate_result(qg, goal))
    assert_value(result, 1, 2, "50", "not_achieved")
    evidence = source_map(result)[str(concession.inspection_id)]
    assert evidence["judgment"] == "rejected"
    assert evidence["judgment_evidence_id"] == str(original.log_id)


@pytest.mark.parametrize(("passes", "failures", "actual", "status"), [
    (48, 2, "96", "not_achieved"),
    (49, 1, "98", "achieved"),
    (50, 0, "100", "achieved"),
])
async def test_qg07_calculated_iqc_value_respects_inclusive_threshold(qg, passes, failures, actual, status):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC, target_value="≥98%", unit="%")
    await seed_iqc_result(qg, accepted=passes, rejected=failures, concession=0)
    result = checked(await calculate_result(qg, goal))
    assert result["unit"] == "%"
    assert_value(result, passes, 50, actual, status)


@pytest.mark.parametrize(("target", "unit", "actual", "achieved"), [
    ("≥98%", "%", "97.999%", 0),
    ("≥98%", "%", "98%", 1),
    ("≥98%", "%", "98.001%", 1),
    ("<=1000", "PPM", "999", 1),
    ("<=1000", "PPM", "1000", 1),
    ("<=1000", "PPM", "1001", 0),
    ("<=1000", "PPM", "0", 1),
])
async def test_qg07_native_stats_apply_comparison_before_display_rounding(qg, target, unit, actual, achieved):
    goal = await qg.add_goal(target_value=target, unit=unit, actual_value=actual)
    detail = checked(await qg.api.get(f"{GOALS}/{goal.goal_id}", headers=qg.manager))
    assert detail["actual_value"] == actual and detail["unit"] == unit
    stats = checked(await qg.api.get(f"{GOALS}/stats", headers=qg.manager))
    assert stats["achieved"] == achieved


@pytest.mark.parametrize(("defects", "actual", "status"), [
    (1, "1000", "achieved"), (2, "2000", "not_achieved"),
])
async def test_qg07_customer_ppm_uses_confirmed_failures_per_actual_shipment(qg, defects, actual, status):
    goal = await qg.add_goal(name="客户 0 公里 PPM", data_source_formula=CUSTOMER_PPM, target_value="≤1000", unit="PPM")
    await seed_customer_ppm(qg, shipments=1000, defects=defects)
    result = checked(await calculate_result(qg, goal))
    assert result["unit"] == "PPM"
    assert_value(result, defects, 1000, actual, status)


async def test_qg07_wrong_unit_is_unusable_and_does_not_count_as_achieved(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC, target_value="≥98%", unit="%", actual_value="98 PPM")
    detail = checked(await qg.api.get(f"{GOALS}/{goal.goal_id}", headers=qg.manager))
    stats = checked(await qg.api.get(f"{GOALS}/stats", headers=qg.manager))
    assert stats["achieved"] == 0, detail


async def test_qg07_native_write_does_not_count_a_ppm_input_as_percent(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC, target_value="≥98%", unit="%", actual_value="96%")
    reply = await qg.api.post(f"{GOALS}/{goal.goal_id}/actual-value", headers=qg.engineer, json={
        "actual_value": "98", "unit": "PPM", "period": "月度",
    })
    detail = checked(await qg.api.get(f"{GOALS}/{goal.goal_id}", headers=qg.manager))
    stats = checked(await qg.api.get(f"{GOALS}/stats", headers=qg.manager))
    assert stats["achieved"] == 0, detail
    assert reply.status_code in REJECTED or (reply.is_success and reply.json().get("status") == "data_pending"), reply.text


@pytest.mark.parametrize(("shipments", "defects", "sync_status", "state", "actual"), [
    (None, 0, "failed", "data_pending", None),
    (600, 1, "failed", "data_pending", None),
    (None, 0, "completed", "no_activity", None),
    (1000, 0, "completed", "achieved", "0"),
])
async def test_qg08_source_coverage_distinguishes_missing_no_activity_and_true_zero(qg, shipments, defects, sync_status, state, actual):
    goal = await qg.add_goal(name="客户 0 公里 PPM", data_source_formula=CUSTOMER_PPM, target_value="≤1000", unit="PPM")
    await seed_customer_ppm(qg, shipments=shipments, defects=defects, sync_status=sync_status)
    result = checked(await calculate_result(qg, goal))

    if sync_status == "failed":
        assert result["status"] == "data_pending" and result["actual_value"] is None
        assert result["missing_sources"], result
        if shipments:
            assert (result["numerator"], result["denominator"]) == (defects, shipments)
            assert result["sources"], result
    else:
        assert_value(result, defects, shipments or 0, actual, state)
        assert not result["missing_sources"]


async def test_qg08_zero_accepted_is_a_real_zero_percent_when_final_inspections_exist(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC, target_value="≥98%", unit="%")
    await seed_iqc_result(qg, accepted=0, rejected=1, concession=1)
    result = checked(await calculate_result(qg, goal))
    assert_value(result, 0, 2, "0", "not_achieved")


async def test_qg09_native_update_cannot_replace_the_result_without_period_and_evidence(qg):
    goal = await qg.add_goal(actual_value="96%")
    response = await qg.api.post(f"{GOALS}/{goal.goal_id}/actual-value", headers=qg.engineer,
                                 json={"actual_value": "99%"})
    detail = checked(await qg.api.get(f"{GOALS}/{goal.goal_id}", headers=qg.manager))
    changes = list(await qg.db.scalars(select(AuditLog).where(
        AuditLog.record_id == goal.goal_id, AuditLog.action == "UPDATE",
    )))
    assert (response.status_code in REJECTED, detail["actual_value"], len(changes)) == (True, "96%", 0), response.text


def adjustment_body(source, *, value="96", numerator=48, reason="正式来料台账回补"):
    return {
        "actual_value": value, "unit": "%", "numerator": numerator, "denominator": 50,
        "reason": reason,
        "evidence": {"module": "iqc", "record_id": str(source.inspection_id)},
    }


async def propose_adjustment(case, goal, body, *, headers=None):
    return await case.api.post(f"{path(goal)}/manual-adjustments", headers=headers or case.engineer, json=body)


async def approve_adjustment(case, goal, adjustment, *, headers=None):
    url = f"{path(goal)}/manual-adjustments/{adjustment['adjustment_id']}/approve"
    return await case.api.post(url, headers=headers or case.manager)


async def test_qg09_owner_proposes_adjustment_then_reviewer_confirms_and_keeps_history(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    sources = await seed_iqc_result(qg, accepted=2, rejected=0, concession=0)
    initial_body = adjustment_body(sources[0])
    initial = checked(await propose_adjustment(qg, goal, initial_body))
    assert initial["status"] == "pending"
    pending = await qg.api.get(path(goal), headers=qg.manager)
    if pending.is_success:
        assert pending.json()["actual_value"] is None or pending.json()["status"] == "data_pending"
    else:
        assert pending.status_code == 404, pending.text
    denied = await approve_adjustment(qg, goal, initial, headers=qg.engineer)
    assert denied.status_code == 403, denied.text
    approved = checked(await approve_adjustment(qg, goal, initial))
    assert approved["status"] == "approved" and approved["reviewed_by"] == str(qg.manager_id)
    original = await read_result(qg, goal)
    assert_value(original, 48, 50, "96", "not_achieved")

    corrected_body = adjustment_body(sources[1], value="98", numerator=49, reason="核对补回一批首次合格记录")
    corrected = checked(await propose_adjustment(qg, goal, corrected_body))
    assert (await read_result(qg, goal))["version"] == original["version"]
    checked(await approve_adjustment(qg, goal, corrected))
    effective = await read_result(qg, goal)
    assert_value(effective, 49, 50, "98", "achieved")
    assert effective["version"] > original["version"]
    history = checked(await qg.api.get(f"{path(goal)}/manual-adjustments", headers=qg.manager))["items"]
    assert {(item["adjustment_id"], item["reason"]) for item in history} == {
        (initial["adjustment_id"], initial_body["reason"]), (corrected["adjustment_id"], corrected_body["reason"]),
    }
    old_version = await read_result(qg, goal, version=original["version"])
    assert_value(old_version, 48, 50, "96", "not_achieved")


@pytest.mark.parametrize("wrong", ["no_evidence", "foreign_line", "unassigned_user"])
async def test_qg09_missing_evidence_wrong_scope_and_unauthorized_adjustments_are_rejected(qg, wrong):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    source, = await seed_iqc_result(qg, accepted=1, rejected=0, concession=0)
    first = checked(await propose_adjustment(qg, goal, adjustment_body(source)))
    body = adjustment_body(source, value="98", numerator=49)
    actor = qg.engineer
    allowed_response = REJECTED
    if wrong == "no_evidence":
        del body["evidence"]
    elif wrong == "foreign_line":
        foreign, = await seed_iqc_result(qg, accepted=1, rejected=0, concession=0, line=qg.other_line_code)
        body["evidence"]["record_id"] = str(foreign.inspection_id)
        allowed_response = REJECTED | {403, 404}
    else:
        actor = qg.other_line
        allowed_response = {403, 404}
    rejected = await propose_adjustment(qg, goal, body, headers=actor)
    assert rejected.status_code in allowed_response, rejected.text
    history = checked(await qg.api.get(f"{path(goal)}/manual-adjustments", headers=qg.manager))["items"]
    assert [item["adjustment_id"] for item in history] == [first["adjustment_id"]]


async def test_qg09_same_adjustment_source_does_not_double_count_on_retry(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    source, = await seed_iqc_result(qg, accepted=1, rejected=0, concession=0)
    payload = adjustment_body(source)
    first = checked(await propose_adjustment(qg, goal, payload))
    retry = await propose_adjustment(qg, goal, payload)
    if retry.is_success:
        assert retry.json()["adjustment_id"] == first["adjustment_id"]
    else:
        assert retry.status_code == 409, retry.text
    history = checked(await qg.api.get(f"{path(goal)}/manual-adjustments", headers=qg.manager))["items"]
    assert [item["adjustment_id"] for item in history] == [first["adjustment_id"]]
    checked(await approve_adjustment(qg, goal, first))
    assert_value(await read_result(qg, goal), 48, 50, "96", "not_achieved")


async def test_qg09_automatic_backfill_conflict_cannot_silently_overwrite_approved_actual(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    proof, = await seed_iqc_result(qg, accepted=1, rejected=0, concession=0)
    adjustment = checked(await propose_adjustment(qg, goal, adjustment_body(proof)))
    checked(await approve_adjustment(qg, goal, adjustment))
    original = await read_result(qg, goal)

    await seed_iqc_result(qg, accepted=49, rejected=0, concession=0)
    attempt = await calculate_result(qg, goal, as_of="2026-12-02T04:00:00Z")
    if attempt.is_success:
        assert attempt.json()["status"] == "data_pending" and attempt.json()["conflicting_sources"]
    else:
        assert attempt.status_code == 409, attempt.text
    old = await read_result(qg, goal, version=original["version"])
    assert_value(old, 48, 50, "96", "not_achieved")
    assert old["result_id"] == original["result_id"]


async def test_qg10_local_month_boundary_and_late_evidence_preserve_original_cutoff(qg):
    goal = await qg.add_goal(data_source_formula=IQC_METRIC)
    supplier = await add_supplier(qg)
    before = inspection(qg, supplier, "accepted", at=datetime(2026, 11, 30, 15, 59, tzinfo=UTC))
    rejected = inspection(qg, supplier, "rejected")
    cancelled = inspection(qg, supplier, "pending", state="cancelled")
    december = inspection(qg, supplier, "accepted", at=datetime(2026, 11, 30, 16, tzinfo=UTC))
    qg.db.add_all([before, rejected, cancelled, december])
    await qg.db.flush()
    original = checked(await calculate_result(qg, goal))
    assert_value(original, 1, 2, "50", "not_achieved")
    assert datetime.fromisoformat(original["as_of"]) == datetime.fromisoformat(CUTOFF)
    assert str(december.inspection_id) not in source_map(original)

    late = inspection(qg, supplier, "accepted", at=datetime(2026, 11, 30, 15, 58, tzinfo=UTC),
                      imported_at=datetime(2026, 12, 2, 1, 0, tzinfo=UTC))
    qg.db.add(late)
    await qg.db.flush()
    refreshed = checked(await calculate_result(qg, goal, as_of="2026-12-02T02:00:00Z"))
    assert (refreshed["numerator"], refreshed["denominator"], refreshed["status"]) == (2, 3, "not_achieved")
    assert refreshed["period"] == PERIOD and refreshed["version"] > original["version"]
    assert source_map(refreshed)[str(late.inspection_id)]["included_in_denominator"]
    old = await read_result(qg, goal, version=original["version"])
    assert_value(old, 1, 2, "50", "not_achieved")
    assert old["result_id"] == original["result_id"] and str(late.inspection_id) not in source_map(old)

    next_month = checked(await calculate_result(qg, goal, period="2026-12", as_of="2026-12-31T16:00:00Z"))
    assert_value(next_month, 1, 1, "100", "achieved")
    assert source_map(next_month)[str(december.inspection_id)]["included_in_denominator"]


async def test_qg11_factory_ratio_rolls_up_weighted_line_counts_not_mean_of_percentages(qg):
    company = await qg.add_goal(level=1, data_source_formula=IQC_METRIC, target_value="≥99%")
    await qg.add_goal(parent_id=company.goal_id, data_source_formula=IQC_METRIC)
    await qg.add_goal(parent_id=company.goal_id, data_source_formula=IQC_METRIC, product_line_code=qg.other_line_code)
    await seed_iqc_result(qg)
    await seed_iqc_result(qg, accepted=950, rejected=0, concession=0, line=qg.other_line_code)
    await seed_iqc_result(qg, accepted=0, rejected=1, concession=0, line=qg.other_factory_line, factory_id=qg.other_factory_id)

    result = checked(await calculate_result(qg, company))
    assert_value(result, 998, 1000, "99.8", "achieved")
    assert result["scope_complete"] is True
    lines = {row["product_line_code"]: row for row in result["line_breakdown"]}
    assert set(lines) == {qg.line, qg.other_line_code}
    assert (lines[qg.line]["numerator"], lines[qg.line]["denominator"]) == (48, 50)
    assert (lines[qg.other_line_code]["numerator"], lines[qg.other_line_code]["denominator"]) == (950, 950)

    limited = checked(await calculate_result(qg, company, headers=qg.second_manager))
    assert (limited["numerator"], limited["denominator"], limited["scope_complete"]) == (48, 50, False)
    assert {row["product_line_code"] for row in limited["line_breakdown"]} == {qg.line}
    assert (await read_result(qg, company))["result_id"] == result["result_id"]


async def test_qg11_noncomparable_line_is_reported_separately(qg):
    company = await qg.add_goal(level=1, data_source_formula=IQC_METRIC)
    await qg.add_goal(parent_id=company.goal_id, data_source_formula=IQC_METRIC)
    await qg.add_goal(parent_id=company.goal_id, name="客户 0 公里 PPM", data_source_formula=CUSTOMER_PPM,
                      target_value="≤1000", unit="PPM", product_line_code=qg.other_line_code)
    await seed_iqc_result(qg)
    await seed_iqc_result(qg, accepted=3, rejected=0, concession=0, line=qg.other_line_code)

    result = checked(await calculate_result(qg, company))
    assert (result["numerator"], result["denominator"], result["scope_complete"]) == (48, 50, False)
    lines = {row["product_line_code"]: row for row in result["line_breakdown"]}
    assert lines[qg.line]["included_in_rollup"] is True
    assert lines[qg.other_line_code]["included_in_rollup"] is False
    assert lines[qg.other_line_code]["exclusion_reason"]


@pytest.mark.parametrize(("sync_status", "line_state", "scope_complete"), [
    ("completed", "no_activity", True), ("failed", "data_pending", False),
])
async def test_qg11_rollup_distinguishes_zero_activity_and_missing_line(qg, sync_status, line_state, scope_complete):
    definition = {"name": "客户 0 公里 PPM", "data_source_formula": CUSTOMER_PPM, "target_value": "≤1000", "unit": "PPM"}
    company = await qg.add_goal(level=1, **definition)
    await qg.add_goal(parent_id=company.goal_id, **definition)
    await qg.add_goal(parent_id=company.goal_id, product_line_code=qg.other_line_code, **definition)
    await seed_customer_ppm(qg, shipments=1000, defects=1)
    await seed_customer_ppm(qg, line=qg.other_line_code, sync_status=sync_status)

    result = checked(await calculate_result(qg, company))
    assert (result["numerator"], result["denominator"], result["scope_complete"]) == (1, 1000, scope_complete)
    lines = {row["product_line_code"]: row for row in result["line_breakdown"]}
    assert lines[qg.other_line_code]["status"] == line_state
    assert result["status"] == ("achieved" if scope_complete else "data_pending")
