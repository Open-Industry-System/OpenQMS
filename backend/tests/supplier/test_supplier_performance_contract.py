"""Supplier performance gates SUP-07–12 and SUP-14."""

from datetime import UTC, date, datetime
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Module, PermissionLevel
from app.database import get_db
from app.main import app
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier
from app.models.factory import UserFactory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.supplier import Supplier, SupplierEvaluation, SupplierSCAR
from app.models.user import User
from app.services.supplier_service import _calculate_evaluation
from tests.session_tokens import employee_token, seed_employee_session

PATH = "/api/suppliers"
DASHBOARD = f"{PATH}/quality/dashboard"
WINDOW = {"start_date": "2026-10-01", "end_date": "2026-10-31"}
PART = "OR-PV42"
PERIOD = "2026-Q4"
RULE = "SUP-V1"
PPM = 1_000_000 * 5 / 1500
API_TEST = pytest.mark.requires_db


@pytest.fixture
async def performance_scope(db, default_factory):
    tag = uuid4().hex[:8]
    main = ProductLine(code=f"SUP-P-{tag}", name="泵阀线", factory_id=default_factory.id)
    other = ProductLine(code=f"SUP-X-{tag}", name="其他线", factory_id=default_factory.id)
    db.add_all([main, other])
    actors = {}
    for name, permission in (
        ("engineer", PermissionLevel.EDIT),
        ("manager", PermissionLevel.APPROVE),
        ("viewer", PermissionLevel.VIEW),
    ):
        role = RoleDefinition(role_key=f"supplier-{name}-{tag}", name_zh=name, name_en=name)
        db.add(role)
        await db.flush()
        actor = User(
            username=role.role_key, display_name=name, role_id=role.id, legacy_role="viewer",
            password_hash="fixture", factory_id=default_factory.id,
        )
        db.add(actor)
        db.add(RolePermission(role_id=role.id, module=Module.SUPPLIER, permission_level=permission))
        await db.flush()
        await seed_employee_session(db, actor)
        db.add_all([
            UserFactory(user_id=actor.user_id, factory_id=default_factory.id),
            UserProductLine(user_id=actor.user_id, product_line_code=main.code),
        ])
        actors[name] = actor

    supplier = Supplier(
        supplier_no=f"PV42-{tag}", name="PV-42 密封圈供应商 A", short_name=f"密封圈 A {tag}",
        factory_id=default_factory.id, product_scope=main.code, created_by=actors["manager"].user_id, status="approved",
    )
    db.add(supplier)
    await db.flush()
    return SimpleNamespace(supplier=supplier, main=main, other=other, factory=default_factory, actors=actors)


@pytest.fixture
async def request_as(db, monkeypatch, performance_scope):
    connection = await db.connection()

    async def session():
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint",
        ) as txn:
            yield txn

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://supplier-performance-test",
    ) as client:
        async def send(method, path, *, actor="viewer", **kwargs):
            token = employee_token({"sub": str(performance_scope.actors[actor].user_id)})
            return await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)

        yield send


def payload(reply):
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    return reply.json()


@pytest.fixture
def inspect_lot(db, performance_scope):
    scope = performance_scope

    async def seed(*, quantity=1000, rejects=3, sample=None, result="rejected", inspected=date(2026, 10, 1), **extra):
        row = IqcInspection(
            **({
                "inspection_no": f"IQC-{uuid4().hex[:12]}", "supplier_id": scope.supplier.supplier_id,
                "part_no": PART, "lot_no": f"RCV-{uuid4().hex[:12]}", "lot_qty": quantity,
                "sample_qty": sample if sample is not None else quantity, "defect_qty": rejects,
                "inspection_result": result, "status": "pending" if result == "pending" else "completed",
                "inspection_date": inspected, "product_line_code": scope.main.code, "factory_id": scope.factory.id,
            } | extra)
        )
        db.add(row)
        await db.flush()
        return row

    return seed


@pytest.fixture
async def confirmed_pump_lots(inspect_lot):
    return (
        await inspect_lot(quantity=1000, rejects=3, inspected=date(2026, 10, 1)),
        await inspect_lot(quantity=500, rejects=2, inspected=date(2026, 10, 31)),
    )


@pytest.fixture
async def approved_evaluation(db, performance_scope):
    scope = performance_scope
    row = SupplierEvaluation(
        supplier_id=scope.supplier.supplier_id, factory_id=scope.factory.id,
        eval_period=PERIOD, eval_type="quarterly", quality_score=90, delivery_score=88,
        service_score=100, total_score=72.9, grade="A", evaluated_by=scope.actors["manager"].user_id,
        created_at=datetime(2026, 10, 31, 23, tzinfo=UTC),
    )
    db.add(row)
    await db.flush()
    return row


def filters(scope, **extra):
    return WINDOW | {"product_line_code": scope.main.code, "factory_id": str(scope.factory.id)} | extra


def row_for(dashboard, scope):
    return next(row for row in dashboard["ranking"] if row["supplier_id"] == str(scope.supplier.supplier_id))


def evaluation_url(scope):
    return f"{PATH}/{scope.supplier.supplier_id}/evaluations"


def evaluation_request(**extra):
    return {
        "eval_period": PERIOD, "eval_type": "quarterly", "quality_score": 90,
        "delivery_score": 50, "service_score": 100, "rule_version": RULE,
    } | extra


@API_TEST
async def test_sup07_factory_line_and_period_filter_keeps_boundary_receipts(
    request_as, performance_scope, confirmed_pump_lots, inspect_lot,
):
    scope = performance_scope
    await inspect_lot(rejects=100, product_line_code=scope.other.code)
    await inspect_lot(rejects=90, inspected=date(2026, 9, 30))
    await inspect_lot(rejects=80, inspected=date(2026, 11, 1))
    result = payload(await request_as("GET", DASHBOARD, params=filters(scope)))
    assert result["kpi"]["overall_ppm"] == pytest.approx(PPM)
    assert result["ppm_trend"] == [{"month": "2026-10", "ppm": pytest.approx(PPM)}]


@API_TEST
@pytest.mark.parametrize("scenario", ["no-receipt", "pending-receipt", "zero-defect"])
async def test_sup07_missing_quantities_are_not_perfect_quality(
    request_as, performance_scope, inspect_lot, scenario,
):
    scope = performance_scope
    if scenario != "no-receipt":
        await inspect_lot(rejects=0, result="accepted" if scenario == "zero-defect" else "pending")
    result = payload(await request_as("GET", DASHBOARD, params=filters(scope)))["kpi"]
    if scenario == "zero-defect":
        assert result["overall_ppm"] == 0 and result["batch_acceptance_rate"] == 1
    else:
        assert result["overall_ppm"] is None, f"{scenario} 被呈现为 {result['overall_ppm']} PPM"


@API_TEST
async def test_sup07_material_filter_excludes_unrelated_part(
    request_as, performance_scope, confirmed_pump_lots, inspect_lot,
):
    scope = performance_scope
    await inspect_lot(quantity=1000, rejects=90, part_no="UNRELATED-PART")
    result = payload(await request_as("GET", DASHBOARD, params=filters(scope, part_no=PART)))
    assert result["kpi"]["overall_ppm"] == pytest.approx(PPM)


@API_TEST
async def test_sup08_full_inspection_preserves_ppm_and_real_numerator_denominator(
    request_as, performance_scope, confirmed_pump_lots,
):
    kpi = payload(await request_as("GET", DASHBOARD, params=filters(performance_scope)))["kpi"]
    assert kpi["overall_ppm"] == pytest.approx(PPM)
    assert (kpi.get("confirmed_nonconforming_qty"), kpi.get("received_qty")) == (5, 1500)


@API_TEST
async def test_sup08_sampling_reports_four_percent_without_asserting_uninspected_lot_ppm(
    request_as, performance_scope, inspect_lot,
):
    await inspect_lot(quantity=1000, sample=50, rejects=2)
    kpi = payload(await request_as("GET", DASHBOARD, params=filters(performance_scope)))["kpi"]
    assert (kpi.get("sample_nonconformance_rate"), kpi.get("sample_qty"), kpi["overall_ppm"]) == (0.04, 50, None)


@API_TEST
async def test_sup08_reinspection_does_not_double_count_lot_or_defects(
    request_as, performance_scope, confirmed_pump_lots, inspect_lot,
):
    first, _ = confirmed_pump_lots
    await inspect_lot(
        quantity=1000, rejects=3, lot_no=first.lot_no, re_inspection=True,
        parent_inspection_id=first.inspection_id,
    )
    kpi = payload(await request_as("GET", DASHBOARD, params=filters(performance_scope)))["kpi"]
    assert kpi["overall_ppm"] == pytest.approx(PPM)


@API_TEST
async def test_sup08_pending_is_excluded_and_concession_is_reported_separately(
    request_as, performance_scope, inspect_lot,
):
    for result, rejects in (("accepted", 0), ("rejected", 2), ("concession", 1), ("pending", 0)):
        await inspect_lot(result=result, rejects=rejects)
    kpi = payload(await request_as("GET", DASHBOARD, params=filters(performance_scope)))["kpi"]
    assert kpi["batch_acceptance_rate"] == pytest.approx(1 / 3)
    assert kpi.get("batch_outcomes") == {"accepted": 1, "rejected": 1, "concession": 1, "pending": 1}


@pytest.fixture
async def erp_due_lines(db, performance_scope):
    scope = performance_scope
    connection = ERPConnection(
        name="PV42 交付日程", connector_type="mock", factory_id=scope.factory.id,
        product_line_code=scope.main.code, created_by=scope.actors["manager"].user_id,
    )
    db.add(connection)
    await db.flush()
    db.add(ERPSupplier(
        connection_id=connection.connection_id, external_id="PV42-SUP-A", supplier_code=scope.supplier.supplier_no,
        name=scope.supplier.name, openqms_supplier_id=scope.supplier.supplier_id, factory_id=scope.factory.id,
    ))
    for idx, (actual, received, status, evidence) in enumerate((
        (date(2026, 10, 9), 100, "completed", {}),
        (date(2026, 10, 10), 100, "completed", {
            "received_at": "2026-10-10T18:00:00+08:00",
        }),
        (date(2026, 10, 11), 100, "completed", {
            "receipts": [
                {"received_at": "2026-10-09T13:00:00+08:00", "quantity": 75},
                {"received_at": "2026-10-11T10:00:00+08:00", "quantity": 25},
            ],
        }),
        (None, 0, "open", {}),
        (None, 0, "cancelled", {"cancellation_approved": True}),
    ), 1):
        db.add(ERPPurchaseOrder(
            connection_id=connection.connection_id, external_id=f"PV42-L{idx}", po_number="PV42-ORD",
            line_number=str(idx), supplier_code=scope.supplier.supplier_no, material_code=PART,
            delivery_date=date(2026, 10, 10), quantity=100, received_quantity=received,
            actual_delivery_date=actual, status=status, product_line_code=scope.main.code,
            factory_id=scope.factory.id, erp_raw_data=evidence,
        ))
    await db.flush()


@API_TEST
async def test_sup09_delivery_rate_comes_from_due_lines_and_complete_receipts(
    request_as, performance_scope, approved_evaluation, erp_due_lines,
):
    result = payload(await request_as("GET", DASHBOARD, params=filters(performance_scope)))
    row = row_for(result, performance_scope)
    assert row["delivery_rate"] == pytest.approx(2 / 4), "两条按期交齐 / 四条到期，已批准取消的第五条排除"
    assert (row.get("on_time_lines"), row.get("due_lines")) == (2, 4)


@API_TEST
async def test_sup09_disconnected_erp_cannot_use_the_manual_score_as_actual_delivery(
    request_as, performance_scope, approved_evaluation,
):
    result = payload(await request_as("GET", DASHBOARD, params=filters(performance_scope)))
    row = row_for(result, performance_scope)
    assert row["delivery_rate"] is None, "缺收货或到期计划来源时准时率待补，88 分仍可保存在评价记录"


@API_TEST
async def test_sup10_one_confirmed_disruption_has_traceable_source_without_duplicate_penalty(
    db, request_as, performance_scope, inspect_lot,
):
    scope = performance_scope
    iqc = await inspect_lot()
    scar = SupplierSCAR(
        scar_no=f"PV42-SCAR-{uuid4().hex[:10]}", supplier_id=scope.supplier.supplier_id,
        factory_id=scope.factory.id, product_line_code=scope.main.code, source_type="iqc",
        source_id=iqc.inspection_id, description="同一密封圈缺陷停线", status="open",
    )
    db.add(scar)
    await db.flush()
    references = [
        {"source_type": "iqc", "source_id": str(iqc.inspection_id)},
        {"source_type": "scar", "source_id": str(scar.scar_id)},
    ]
    events = [
        {"event_id": "PV42-STOP-01", "kind": "customer_disruption", "status": "confirmed", **reference}
        for reference in references
    ]
    record = payload(await request_as(
        "POST", evaluation_url(scope), actor="manager",
        json=evaluation_request(
            customer_disruption_count=2,
            penalty_events=events,
            premium_freight_enabled=False,
            premium_freight_count=1,
        ),
    ))
    assert (record["customer_disruption_count"], record["customer_disruption_penalty"]) == (1, 5)
    assert record["premium_freight_penalty"] == 0
    assert record.get("penalty_events") == events


@pytest.mark.parametrize(("score", "total", "grade"), [
    (100, 80, "A"), (90, 72, "A"), (89.9, 71.92, "B"),
    (75, 60, "B"), (74.9, 59.92, "C"), (60, 48, "C"), (59.9, 47.92, "D"),
])
def test_sup11_initial_grade_thresholds(score, total, grade):
    _, _, _, _, _, actual, actual_grade = _calculate_evaluation(score, score, score, 0, 0)
    assert actual == pytest.approx(total)
    assert actual_grade == grade


def test_sup11_pump_example_compares_scores_before_and_after_deductions():
    result = _calculate_evaluation(90, 50, 100, 1, 1, 0, 1)
    assert result == (61.5, 2, 3, 0, 5, 51.5, "C")


@pytest.mark.parametrize(("scores", "total", "grade"), [((100, 100, 100), 40, "D"), ((20, 20, 20), 0, "D")])
def test_sup11_all_enabled_penalties_are_capped_and_nondecreasing(scores, total, grade):
    base, *adjustments, actual, result = _calculate_evaluation(*scores, 9, 9, 9, 9)
    assert base > 0 and adjustments == [10, 10, 10, 10]
    assert (actual, result) == (total, grade)


@API_TEST
@pytest.mark.parametrize(("field", "value", "remove"), [
    ("quality_score", -1, False), ("delivery_score", 101, False), ("service_score", None, True),
    ("capa_count", -1, False),
])
async def test_sup11_illegal_or_missing_values_do_not_create_a_score(
    request_as, performance_scope, field, value, remove,
):
    report = evaluation_request(**{field: value})
    if remove:
        del report[field]
    url = evaluation_url(performance_scope)
    reply = await request_as("POST", url, actor="manager", json=report)
    assert payload(await request_as("GET", url))["items"] == []
    assert reply.status_code in (400, 422), f"{field} 输入不合法，应报告校验原因，实际为 HTTP {reply.status_code}"


@API_TEST
async def test_sup12_a_periodic_evaluation_from_engineer_does_not_replace_a_reviewed_grade(
    request_as, performance_scope, approved_evaluation,
):
    scope = performance_scope
    draft = payload(await request_as(
        "POST", evaluation_url(scope), actor="engineer", json=evaluation_request(status="draft"),
    ))
    detail = payload(await request_as(
        "GET", f"{PATH}/quality/supplier/{scope.supplier.supplier_id}", params=filters(scope),
    ))
    assert draft.get("status") in {"draft", "pending_review"}
    assert detail["stats"]["grade"] == approved_evaluation.grade
    assert detail["stats"].get("evaluation_id") == str(approved_evaluation.eval_id)


@API_TEST
async def test_sup12_submitted_score_needs_an_authorized_versioned_approval(request_as, performance_scope, approved_evaluation):
    scope = performance_scope
    url = evaluation_url(scope)
    draft = payload(await request_as(
        "POST", url, actor="engineer", json=evaluation_request(status="pending_review", idempotency_key="submit-2026-10"),
    ))
    assert draft["status"] == "pending_review" and draft["rule_version"] == RULE
    assert draft["review_history"][0]["actor_id"] == str(scope.actors["engineer"].user_id)
    detail = f"{PATH}/quality/supplier/{scope.supplier.supplier_id}"
    assert payload(await request_as("GET", detail))["stats"]["evaluation_id"] == str(approved_evaluation.eval_id)
    decision = f"{url}/{draft['eval_id']}/decision"
    request = {"action": "approve", "version": draft["version"]}
    assert (await request_as("POST", decision, actor="engineer", json=request)).status_code == 403
    approved = payload(await request_as("POST", decision, actor="manager", json=request))
    assert approved["status"] == "approved"
    assert approved["review_history"][-1]["actor_id"] == str(scope.actors["manager"].user_id)
    assert (await request_as("POST", decision, actor="manager", json=request)).status_code == 409
    assert payload(await request_as("GET", detail))["stats"]["evaluation_id"] == draft["eval_id"]


@API_TEST
async def test_sup12_event_evaluation_keeps_its_trigger_separate_from_periodic_review(
    request_as, performance_scope, approved_evaluation, inspect_lot,
):
    scope = performance_scope
    trigger = await inspect_lot(rejects=30)
    record = payload(await request_as(
        "POST", evaluation_url(scope), actor="manager",
        json=evaluation_request(eval_type="event", source_type="iqc", source_id=str(trigger.inspection_id)),
    ))
    records = payload(await request_as("GET", evaluation_url(scope)))["items"]
    assert (record["eval_type"], record.get("source_id"), record.get("rule_version")) == (
        "event", str(trigger.inspection_id), RULE,
    )
    assert {item["eval_id"] for item in records} == {str(approved_evaluation.eval_id), record["eval_id"]}


@API_TEST
async def test_sup12_retried_periodic_submission_keeps_one_effective_version(
    request_as, performance_scope, approved_evaluation,
):
    scope = performance_scope
    url = evaluation_url(scope)
    report = evaluation_request(idempotency_key="PV42-2026-Q4-review", approved=True)
    first = await request_as("POST", url, actor="manager", json=report)
    second = await request_as("POST", url, actor="manager", json=report)
    assert all(reply.status_code in (200, 201, 409) for reply in (first, second)), (
        first.status_code, second.status_code,
    )
    records = payload(await request_as("GET", url))["items"]
    assert len([entry for entry in records if entry["eval_period"] == PERIOD]) == 1


@API_TEST
async def test_sup12_late_iqc_input_does_not_recalculate_historical_score(
    request_as, performance_scope, approved_evaluation, inspect_lot,
):
    url = evaluation_url(performance_scope)
    first = payload(await request_as("GET", url))["items"]
    await inspect_lot(quantity=100, rejects=40)
    later = payload(await request_as("GET", url))["items"]
    assert later == first
    assert (later[0]["total_score"], later[0]["grade"]) == (72.9, "A")


@API_TEST
async def test_sup14_dashboard_detail_export_share_the_date_filter(
    request_as, performance_scope, confirmed_pump_lots, approved_evaluation, inspect_lot,
):
    scope = performance_scope
    await inspect_lot(quantity=1000, rejects=100, inspected=date(2026, 11, 1))
    params = filters(scope)
    summary = payload(await request_as("GET", DASHBOARD, params=params))
    detail = payload(await request_as(
        "GET", f"{PATH}/quality/supplier/{scope.supplier.supplier_id}", params=params,
    ))
    export = await request_as("GET", f"{PATH}/quality/export", params=params)
    assert export.is_success, export.text
    assert "spreadsheetml" in export.headers["content-type"]
    with BytesIO(export.content) as stream:
        workbook = load_workbook(stream, read_only=True, data_only=True)
        try:
            headers, *rows = workbook["供应商质量排名"].values
            record, = [dict(zip(headers, row, strict=True)) for row in rows if scope.supplier.supplier_no in row]
        finally:
            workbook.close()
    assert summary["kpi"]["overall_ppm"] == pytest.approx(PPM)
    assert detail["stats"]["ppm"] == pytest.approx(PPM)
    assert row_for(summary, scope)["ppm"] == pytest.approx(PPM), "排名应与详情使用同一日期范围"
    assert record["PPM"] == pytest.approx(PPM, abs=0.01)


@API_TEST
async def test_sup14_supplier_comparison_can_reproduce_period_rule_and_source(
    request_as, performance_scope, confirmed_pump_lots, approved_evaluation,
):
    scope = performance_scope
    result = payload(await request_as(
        "GET", f"{PATH}/quality/compare",
        params=filters(scope, supplier_ids=str(scope.supplier.supplier_id), part_no=PART),
    ))
    record, = result["suppliers"]
    assert record["ppm"] == pytest.approx(PPM)
    assert (record.get("eval_period"), record.get("rule_version"), record.get("part_no")) == (PERIOD, RULE, PART)
    assert set(record.get("source_inspections", [])) == {str(row.inspection_id) for row in confirmed_pump_lots}


@API_TEST
async def test_sup14_export_enforces_one_scoped_evidence_budget_before_encoding(
    request_as, performance_scope, confirmed_pump_lots, approved_evaluation, erp_due_lines, monkeypatch, db,
):
    from app.services import excel_jobs, supplier_quality_service
    from app.services.report_budget import ReportBudget

    async def forbidden(_):
        pytest.fail("an oversized report must be rejected before XLSX encoding")

    monkeypatch.setattr(excel_jobs, "write_workbook", forbidden)
    url = f"{PATH}/quality/export"
    for dates in ({"start_date": "2025-01-01"}, {"end_date": "2025-01-01"}):
        rejected = await request_as("GET", url, params=filters(performance_scope, **dates))
        assert rejected.status_code == 422 and rejected.json()["detail"] == "REPORT_LIMIT"

    # Two receipts and five delivery lines share the same budget.
    for budget in (ReportBudget(rows=1), ReportBudget(rows=6), ReportBudget(size=8)):
        monkeypatch.setattr(supplier_quality_service, "ReportBudget", lambda b=budget: b)
        rejected = await request_as("GET", url, params=filters(performance_scope))
        assert rejected.status_code == 422 and rejected.json()["detail"] == "REPORT_LIMIT"

    approved_evaluation.review_data = {"penalty_details": [{}] * 20}
    await db.flush()
    monkeypatch.setattr(supplier_quality_service, "ReportBudget", lambda: ReportBudget(rows=20))
    rejected = await request_as("GET", url, params=filters(performance_scope))
    assert rejected.status_code == 422 and rejected.json()["detail"] == "REPORT_LIMIT"
