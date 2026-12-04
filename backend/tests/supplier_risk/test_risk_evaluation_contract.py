"""SR-01–07. Exercise recorded evidence and the existing risk entry point."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.models.customer_quality import Customer, CustomerComplaint
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier, ERPSyncJob
from app.models.supplier import SupplierCertification, SupplierEvaluation, SupplierSCAR
from app.models.supplier_risk import SupplierRiskConfig
from app.services.supplier_risk import rule_engine
from app.services.supplier_risk.rule_engine import RuleResult
from app.services.supplier_risk.scorer import calculate_risk_score

END = date(2026, 10, 31)
START = date(2026, 10, 1)
PPM = 1_000_000 * 5 / 1_500
API_TEST = pytest.mark.requires_db


@pytest.fixture
def october(monkeypatch):
    class EvaluationDate(date):
        current = END

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(rule_engine, "date", EvaluationDate)
    return EvaluationDate


async def value(case, **parameters):
    reply = await case.evaluate(**parameters)
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    return reply.json()


def rule(result, rule_id):
    candidates = [item for item in result["rule_results"] if item["rule_id"] == rule_id]
    assert len(candidates) == 1, (rule_id, result["rule_results"])
    return candidates[0]


def evidence(item, *fields):
    details = item.get("evidence")
    assert isinstance(details, dict), f"{item['rule_id']} lacks structured evidence: {item}"
    assert all(field in details for field in fields), details
    return tuple(details[field] for field in fields)


async def pv42_lots(case):
    return [
        await case.add_inspection(inspection_date=START),
        await case.add_inspection(inspection_date=END, lot_qty=500, sample_qty=500, defect_qty=2),
    ]


async def ppm_config(case, limit=1_000, **overrides):
    return await case.add_rule("R01", {"ppm_limit": limit, "window_days": 30}, **overrides)


@API_TEST
@pytest.mark.parametrize("wrong_scope", ["other-line", "other-factory", "unassigned", "wrong-part"])
async def test_sr01_unrelated_receipts_cannot_change_the_in_scope_result(risk_case, october, wrong_scope):
    case = risk_case
    await ppm_config(case, limit=4_000)
    await pv42_lots(case)
    before = rule(await value(case), "R01")
    assert not before["triggered"], before
    fields = {
        "other-line": {"product_line_code": case.other_line_code},
        "other-factory": {"factory_id": UUID(case.other_factory_id)},
        "unassigned": {"product_line_code": None},
        "wrong-part": {"part_no": "OR-OTHER"},
    }
    await case.add_inspection(inspection_date=END, defect_qty=100, **fields[wrong_scope])
    after = rule(await value(case, part_no="OR-PV42"), "R01")
    assert not after["triggered"], after
    if wrong_scope == "unassigned":
        assert (await value(case)).get("unassigned_receipt_count") == 1


@API_TEST
async def test_sr01_evaluation_discloses_manufacturing_site_and_exact_receipts(risk_case, october):
    case = risk_case
    await ppm_config(case)
    included = await pv42_lots(case)
    await case.add_inspection(inspection_date=END, product_line_code=case.other_line_code, defect_qty=80)
    result = await value(case, manufacturing_site="苏州制造点", part_no="OR-PV42")
    scope = result.get("supply_scope")
    assert isinstance(scope, dict), "Supply scope is missing from the evaluation"
    assert (scope["manufacturing_site"], scope["factory_id"], scope["product_line_code"], scope["part_no"]) == (
        "苏州制造点", case.factory_id, case.product_line_code, "OR-PV42",
    )
    (ids,) = evidence(rule(result, "R01"), "inspection_ids")
    assert set(ids) == {str(row.inspection_id) for row in included}


@API_TEST
async def test_sr02_rule_fallback_uses_nearest_enabled_config_or_explicit_stop(risk_case, october):
    case = risk_case
    existing_default = await case.db.scalar(select(SupplierRiskConfig).where(
        SupplierRiskConfig.rule_id == "R01", SupplierRiskConfig.product_line_code.is_(None),
        SupplierRiskConfig.supplier_id.is_(None),
    ))
    if existing_default is None:
        await ppm_config(case, 5_000, supplier_id=None, product_line_code=None)
    else:
        existing_default.enabled = True
        existing_default.thresholds = {"ppm_limit": 5_000, "window_days": 30}
        await case.db.flush()
    await pv42_lots(case)
    assert not rule(await value(case), "R01")["triggered"]
    await ppm_config(case, 1_000, supplier_id=None)
    assert rule(await value(case), "R01")["triggered"]
    await ppm_config(case, 4_000, product_line_code=None)
    assert not rule(await value(case), "R01")["triggered"]
    exact = await ppm_config(case, 1_000)
    assert rule(await value(case), "R01")["triggered"]
    response = await case.api.put(
        f"/api/supplier-risk/configs/{exact.config_id}", json={"enabled": False}, headers=case.config_admin,
    )
    assert response.is_success, response.text
    assert not any(row["rule_id"] == "R01" and row["triggered"] for row in (await value(case))["rule_results"])


@API_TEST
async def test_sr02_future_rule_revision_keeps_october_version_and_original_alert(risk_case, october):
    case = risk_case
    config = await ppm_config(case)
    await pv42_lots(case)
    await case.add_rule("R10", {}, category="compliance")
    await case.add_inspection(
        inspection_date=END, defect_qty=0, lot_qty=0, sample_qty=0,
        defect_description="安全特性异常已确认", has_safety_defect=True,
    )
    before = await value(case)
    assert rule(before, "R01")["triggered"] and before["alert_id"]
    reply = await case.api.put(
        f"/api/supplier-risk/configs/{config.config_id}",
        headers=case.config_admin,
        json={
            "thresholds": {"ppm_limit": 4_000, "window_days": 30},
            "effective_from": "2026-11-01", "reason": "采用客户确认的风险阈值",
        },
    )
    assert reply.is_success, reply.text
    replay = await value(case, as_of=END.isoformat())
    assert rule(replay, "R01")["triggered"], "Future-only threshold replaced October's effective version"
    october.current = date(2026, 11, 30)
    await case.add_inspection(inspection_date=date(2026, 11, 20))
    await case.add_inspection(inspection_date=october.current, lot_qty=500, sample_qty=500, defect_qty=2)
    current = await value(case)
    assert not rule(current, "R01")["triggered"]
    historical = await case.api.get(f"/api/supplier-risk/alerts/{before['alert_id']}", headers=case.viewer)
    assert historical.is_success, historical.text
    assert evidence(rule(historical.json(), "R01"), "threshold", "rule_version")[0] == 1_000


@API_TEST
@pytest.mark.parametrize(("rejected", "expected"), [(1, False), (2, True)])
async def test_sr03_ppm_threshold_equality_does_not_trigger(risk_case, october, rejected, expected):
    await ppm_config(risk_case)
    await risk_case.add_inspection(inspection_date=END, defect_qty=rejected)
    assert rule(await value(risk_case), "R01")["triggered"] is expected


@API_TEST
async def test_sr03_ppm_exports_window_and_reproducible_quantities(risk_case, october):
    await ppm_config(risk_case)
    await pv42_lots(risk_case)
    await risk_case.add_inspection(inspection_date=START - timedelta(days=1), defect_qty=300)
    await risk_case.add_inspection(inspection_date=END + timedelta(days=1), defect_qty=700)
    result = rule(await value(risk_case, start_date=START.isoformat(), end_date=END.isoformat()), "R01")
    assert result["triggered"]
    numerator, denominator, actual, threshold = evidence(result, "defect_qty", "receipt_qty", "ppm", "threshold")
    assert (numerator, denominator, threshold) == (5, 1_500, 1_000)
    assert actual == pytest.approx(PPM, abs=.01)


@API_TEST
async def test_sr03_sample_defects_do_not_become_confirmed_lot_ppm(risk_case, october):
    await ppm_config(risk_case)
    await risk_case.add_inspection(inspection_date=END, sample_qty=50, defect_qty=2)
    result = rule(await value(risk_case), "R01")
    assert not result["triggered"], result
    assert evidence(result, "sample_defect_rate", "ppm", "status") == (.04, None, "pending_verification")


@API_TEST
async def test_sr03_acceptance_rate_uses_distinct_final_batches(risk_case, october):
    case = risk_case
    await case.add_rule("R02", {"acceptance_rate_min": .60, "window_days": 31})
    accepted = await case.add_inspection(inspection_date=START, defect_qty=0, inspection_result="accepted")
    await case.add_inspection(inspection_date=END)
    await case.add_inspection(inspection_date=END, status="pending", inspection_result="pending")
    await case.add_inspection(
        inspection_date=END, lot_no=accepted.lot_no, defect_qty=0, inspection_result="accepted",
        re_inspection=True, parent_inspection_id=accepted.inspection_id,
    )
    result = rule(await value(case), "R02")
    assert result["triggered"], result
    assert evidence(result, "accepted_batches", "decided_batches", "acceptance_rate") == (1, 2, .50)


@API_TEST
@pytest.mark.parametrize(("middle", "reinspection", "expected"), [
    ("rejected", False, True), ("accepted", False, False), ("pending", False, True), ("pending", True, False),
])
async def test_sr03_counts_only_distinct_decided_lots(risk_case, october, middle, reinspection, expected):
    case = risk_case
    await case.add_rule("R03", {"consecutive_batches": 3, "batch_limit": 10})
    first = await case.add_inspection(inspection_date=END - timedelta(days=4))
    second = await case.add_inspection(inspection_date=END - timedelta(days=3))
    if middle != "rejected":
        await case.add_inspection(
            inspection_date=END - timedelta(days=2), inspection_result=middle,
            status="pending" if middle == "pending" else "judged",
        )
    extra = {"lot_no": first.lot_no, "re_inspection": True, "parent_inspection_id": first.inspection_id} if reinspection else {}
    last = await case.add_inspection(inspection_date=END, **extra)
    result = rule(await value(case), "R03")
    assert result["triggered"] is expected, result
    if middle == "pending" and not reinspection:
        (ids,) = evidence(result, "inspection_ids")
        assert set(ids) == {str(item.inspection_id) for item in (first, second, last)}


async def add_erp(case, *, sync_status="completed", complete_plans=True):
    connection = ERPConnection(
        name="PV-42 ERP", connector_type="rest", is_active=True, factory_id=UUID(case.factory_id),
        product_line_code=case.product_line_code, created_by=case.manager_id,
    )
    case.db.add(connection)
    await case.db.flush()
    case.db.add_all([
        ERPSupplier(
            connection_id=connection.connection_id, external_id=case.supplier_no,
            supplier_code=case.supplier_no, name="PV-42 密封圈供应商 A",
            openqms_supplier_id=UUID(case.supplier_id), link_status="linked",
            factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        ),
        ERPSyncJob(
            connection_id=connection.connection_id, factory_id=UUID(case.factory_id),
            data_type="purchase_orders", status=sync_status,
            checkpoint=datetime(2026, 10, 31, 23, tzinfo=UTC) if complete_plans else None,
            error_message=None if complete_plans else "采购计划仍在同步",
        ),
    ])
    await case.db.flush()
    return connection


async def add_purchase_plan(case, connection, index, *, received, actual, status):
    number = f"PO-PV42-{index:02}"
    record = ERPPurchaseOrder(
        connection_id=connection.connection_id, external_id=number, po_number=number,
        supplier_code=case.supplier_no, material_code="OR-PV42", quantity=100, received_quantity=received,
        delivery_date=date(2026, 10, 20), actual_delivery_date=actual, status=status,
        factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
        erp_raw_data={"cancellation_approved": status == "cancelled"},
    )
    case.db.add(record)
    await case.db.flush()
    return record


@API_TEST
@pytest.mark.parametrize(("complete_on_time", "late", "expected"), [(2, 2, True), (9, 1, False)])
async def test_sr04_actual_delivery_threshold_and_approved_cancellation(risk_case, october, complete_on_time, late, expected):
    case = risk_case
    await case.add_rule("R06", {"delivery_score_min": 90}, category="delivery")
    connection = await add_erp(case)
    for index in range(complete_on_time):
        await add_purchase_plan(
            case, connection, index, received=100, actual=date(2026, 10, 20), status="completed",
        )
    for index in range(late):
        await add_purchase_plan(
            case, connection, 30 + index, received=100 if index == 0 else 0,
            actual=date(2026, 10, 21) if index == 0 else None, status="completed" if index == 0 else "confirmed",
        )
    await add_purchase_plan(case, connection, 99, received=0, actual=None, status="cancelled")
    result = rule(await value(case), "R06")
    assert result["triggered"] is expected, result
    assert evidence(result, "on_time_lines", "due_lines", "on_time_rate", "source") == (
        complete_on_time, complete_on_time + late, complete_on_time / (complete_on_time + late), "erp",
    )


@API_TEST
@pytest.mark.parametrize("supplier_confirmed", [True, False])
async def test_sr04_reported_interruption_links_its_sources_and_counts_once(risk_case, october, supplier_confirmed):
    case = risk_case
    await ppm_config(case)
    customer = Customer(
        customer_code=f"SR-{uuid4().hex[:8]}", name="客户 A", factory_id=UUID(case.factory_id),
    )
    case.db.add(customer)
    await case.db.flush()
    complaint = CustomerComplaint(
        complaint_no=f"SR-CC-{uuid4().hex[:8]}", customer_id=customer.customer_id,
        product_line_code=case.product_line_code, factory_id=UUID(case.factory_id),
        supplier_id=UUID(case.supplier_id), supplier_responsibility=supplier_confirmed,
        received_date=END, occurred_date=END, batch_no="PV42-STOP-LINE", severity="严重",
        category="function", defect_desc="密封圈失效导致苏州泵阀线停线",
    )
    case.db.add(complaint)
    await case.db.flush()
    lot = await case.add_inspection(
        inspection_date=END, lot_no=complaint.batch_no, linked_customer_complaint_id=complaint.complaint_id,
    )
    result = await value(case)
    disruptions = result.get("disruption_events")
    assert isinstance(disruptions, list) and len(disruptions) == 1, result
    event = disruptions[0]
    assert event["counts_toward_risk"] is supplier_confirmed
    assert set(event["source_ids"]) == {str(complaint.complaint_id), str(lot.inspection_id)}


@API_TEST
@pytest.mark.parametrize(("previous_score", "current_score", "expected"), [(70, 55, False), (70, 54, True)])
async def test_sr05_grade_and_score_decline_are_independent(risk_case, october, previous_score, current_score, expected):
    case = risk_case
    await case.add_rule("R07", {"from_grades": ["A", "B"], "to_grades": ["C", "D"]}, category="delivery")
    await case.add_rule("R09", {"score_decline_limit": 15}, category="compliance")
    for number, grade, score in [(9, "B", previous_score), (10, "C", current_score)]:
        case.db.add(SupplierEvaluation(
            supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id),
            eval_period=f"2026-{number}", eval_type="quarterly", grade=grade,
            quality_score=90, delivery_score=85, service_score=80, total_score=score,
            created_at=datetime(2026, number, 26, tzinfo=UTC), evaluated_by=case.manager_id,
        ))
    await case.db.flush()
    result = await value(case)
    assert rule(result, "R07")["triggered"]
    assert rule(result, "R09")["triggered"] is expected
    assert result["risk_level"] in {"low", "medium", "high", "critical"}


@API_TEST
async def test_sr05_pending_evaluation_does_not_change_formal_grade_comparison(risk_case, october):
    case = risk_case
    await case.add_rule("R07", {"from_grades": ["A", "B"], "to_grades": ["C", "D"]}, category="delivery")
    formal = SupplierEvaluation(
        supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id),
        eval_period="2026-09", eval_type="quarterly", grade="B", quality_score=90, delivery_score=85,
        service_score=80, total_score=67, created_at=datetime(2026, 9, 30, tzinfo=UTC),
        evaluated_by=case.manager_id,
    )
    case.db.add(formal)
    await case.db.flush()
    reply = await case.api.post(
        f"/api/suppliers/{case.supplier_id}/evaluations", headers=case.engineer, json={
            "eval_period": "2026-10", "eval_type": "quarterly", "status": "pending_review",
            "quality_score": 40, "delivery_score": 40, "service_score": 40,
        },
    )
    assert reply.is_success, reply.text
    assert reply.json()["grade"] in {"C", "D"}
    result = rule(await value(case, as_of=END.isoformat()), "R07")
    assert not result["triggered"], result
    assert evidence(result, "formal_grade", "pending_evaluation_ids") == ("B", [reply.json()["eval_id"]])


@API_TEST
@pytest.mark.parametrize(("days_left", "wrong_scope", "expected"), [(90, False, False), (89, False, True), (0, False, True), (0, True, False)])
async def test_sr05_expiry_boundaries_and_mismatched_certificate_scope(risk_case, october, days_left, wrong_scope, expected):
    case = risk_case
    await case.add_rule("R08", {"warning_days": [90, 60, 30]}, category="compliance")
    case.db.add(SupplierCertification(
        supplier_id=UUID(case.supplier_id), factory_id=UUID(case.other_factory_id if wrong_scope else case.factory_id),
        cert_type="ISO 9001", cert_no="PV42-CERT", expiry_date=END + timedelta(days=days_left),
    ))
    await case.db.flush()
    assert rule(await value(case), "R08")["triggered"] is expected


@API_TEST
async def test_sr05_revoked_required_certificate_warns_even_before_expiry(risk_case, october):
    case = risk_case
    await case.add_rule("R08", {"warning_days": [90, 60, 30], "required_types": ["ISO 9001"]}, category="compliance")
    certificate = SupplierCertification(
        supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id),
        cert_no="PV42-CERT", cert_type="ISO 9001", expiry_date=END + timedelta(days=200),
    )
    case.db.add(certificate)
    await case.db.flush()
    assert not rule(await value(case), "R08")["triggered"]
    reply = await case.api.put(
        f"/api/suppliers/{case.supplier_id}/certifications/{certificate.cert_id}", headers=case.manager,
        json={"status": "revoked", "reason": "认证机构撤销证书", "effective_date": END.isoformat()},
    )
    assert reply.is_success, reply.text
    result = rule(await value(case), "R08")
    assert result["triggered"], result
    assert evidence(result, "cert_id", "status") == (str(certificate.cert_id), "revoked")


@API_TEST
@pytest.mark.parametrize(("status", "other_line", "expected_open", "expected_frequency"), [
    ("open", False, True, True), ("closed", False, False, True),
    ("draft", False, False, False), ("open", True, False, False),
])
async def test_sr05_scar_frequency_and_overdue_respect_status_and_scope(
    risk_case, october, status, other_line, expected_open, expected_frequency,
):
    case = risk_case
    await case.add_rule("R04", {"open_days_limit": 30})
    await case.add_rule("R05", {"scar_count_limit": 1, "window_days": 90})
    for age in (31, 32):
        case.db.add(SupplierSCAR(
            scar_no=f"SR-SCAR-{uuid4().hex[:8]}", supplier_id=UUID(case.supplier_id),
            factory_id=UUID(case.factory_id), product_line_code=case.other_line_code if other_line else case.product_line_code,
            source_type="manual", description="密封圈来料异常", status=status,
            issued_date=END - timedelta(days=age), issued_by=case.engineer_id,
        ))
    await case.db.flush()
    result = await value(case)
    assert rule(result, "R04")["triggered"] is expected_open
    assert rule(result, "R05")["triggered"] is expected_frequency


@API_TEST
@pytest.mark.parametrize("erp_status", ["unavailable", "partial", "no_activity"])
async def test_sr06_missing_delivery_does_not_hide_confirmed_quality(risk_case, october, erp_status):
    case = risk_case
    await ppm_config(case)
    await case.add_rule("R06", {"delivery_score_min": 90}, category="delivery")
    await pv42_lots(case)
    if erp_status == "partial":
        connection = await add_erp(case, sync_status="running", complete_plans=False)
        await add_purchase_plan(case, connection, 1, received=100, actual=date(2026, 10, 20), status="completed")
    elif erp_status == "no_activity":
        await add_erp(case)
    result = await value(case)
    assert rule(result, "R01")["triggered"]
    assert result["alert_id"] is not None, "A confirmed quality warning must remain actionable"
    if erp_status != "no_activity":
        assert result.get("evaluation_status") == "pending_verification"
    assert evidence(rule(result, "R06"), "status", "on_time_rate") == (erp_status, None)


@API_TEST
async def test_sr06_delivery_recovery_recalculates_without_erasing_initial_evidence(risk_case, october):
    case = risk_case
    await ppm_config(case)
    await case.add_rule("R06", {"delivery_score_min": 90}, category="delivery")
    await pv42_lots(case)
    incomplete = await value(case)
    assert incomplete["alert_id"], incomplete
    connection = await add_erp(case)
    await add_purchase_plan(case, connection, 1, received=100, actual=date(2026, 10, 20), status="completed")
    current = await value(case)
    assert evidence(rule(current, "R06"), "status", "on_time_rate") == ("available", 1)
    previous = await case.api.get(f"/api/supplier-risk/alerts/{incomplete['alert_id']}", headers=case.viewer)
    assert previous.is_success, previous.text
    assert evidence(rule(previous.json(), "R06"), "status", "on_time_rate") == ("unavailable", None)


@API_TEST
@pytest.mark.parametrize("receipts", [False, True])
async def test_sr06_no_receipts_and_observed_zero_defects_are_separate(risk_case, october, receipts):
    await ppm_config(risk_case)
    if receipts:
        await risk_case.add_inspection(inspection_date=END, defect_qty=0, inspection_result="accepted")
    item = rule(await value(risk_case), "R01")
    assert not item["triggered"]
    assert evidence(item, "ppm", "status") == ((0, "available") if receipts else (None, "no_activity"))


@API_TEST
@pytest.mark.parametrize(("confirmed", "enabled", "expected_alert"), [(True, True, True), (False, True, False), (True, False, False)])
async def test_sr07_confirmed_safety_defect_bypasses_score_only_when_enabled(
    risk_case, october, confirmed, enabled, expected_alert,
):
    await risk_case.add_rule("R10", {}, category="compliance", enabled=enabled)
    await risk_case.add_inspection(
        inspection_date=END, has_safety_defect=confirmed, defect_description="待确认安全特性异常",
        status="judged" if confirmed else "pending", inspection_result="rejected" if confirmed else "pending",
    )
    result = await value(risk_case)
    assert (result["risk_level"] in {"high", "critical"}) is expected_alert, result
    assert (result["alert_id"] is not None) is expected_alert


@pytest.mark.parametrize(("combined", "level"), [
    (30, "low"), (30.001, "medium"), (31, "medium"), (60, "medium"), (60.001, "high"),
    (61, "high"), (80, "high"), (80.001, "critical"), (81, "critical"),
])
def test_sr07_classifies_unrounded_scores(combined, level):
    categories = [("R01", "quality"), ("R06", "delivery"), ("R08", "compliance")]
    rules = [RuleResult(rule_id, True, combined, "验收得分", category) for rule_id, category in categories]
    configs = [
        SimpleNamespace(rule_id=rule_id, category=category, enabled=True, weight=1)
        for rule_id, category in categories
    ]
    score = calculate_risk_score(rules, configs)
    assert score.risk_score == round(combined, 2)
    assert score.risk_level == level


def test_sr07_untriggered_rules_remain_in_denominator_and_category_weights_are_distinct():
    configs = [
        SimpleNamespace(rule_id=rule_id, category=category, enabled=enabled, weight=weight)
        for rule_id, category, enabled, weight in [
            ("R01", "quality", True, 3), ("R02", "quality", True, 2), ("R03", "quality", False, 9),
            ("R06", "delivery", True, 1), ("R08", "compliance", True, 1),
        ]
    ]
    rules = [
        RuleResult("R01", True, 100, "PPM 命中", "quality"),
        RuleResult("R02", False, 0, "批次合格率未命中", "quality"),
        RuleResult("R06", True, 100, "交付风险", "delivery"),
        RuleResult("R08", False, 0, "资质风险未命中", "compliance"),
    ]
    weighted = calculate_risk_score(rules, configs)
    assert (weighted.quality_score, weighted.delivery_score, weighted.compliance_score) == (60, 100, 0)
    assert (weighted.risk_score, weighted.risk_level) == (60, "medium")
    rules[1] = RuleResult("R02", True, 100, "批次合格率命中", "quality")
    weighted = calculate_risk_score(rules, configs)
    assert (weighted.risk_score, weighted.risk_level) == (80, "high")
