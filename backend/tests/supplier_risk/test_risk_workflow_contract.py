"""Supplier risk acceptance gates for assessment, response and authorization."""

import asyncio
from contextlib import asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.supplier import Supplier, SupplierCertification, SupplierEvaluation, SupplierSCAR
from app.models.supplier_risk import (
    SupplierRiskAlert,
    SupplierRiskConfig,
    SupplierRiskNotificationChannel,
)
from app.models.supplier_risk_capa_input import SupplierRiskCapaInput
from app.services.supplier_risk import notifier
from app.services.supplier_risk.risk_input_worker import claim_batch, process_one
from app.services.supplier_risk.service import evaluate_all_suppliers

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

RISK = "/api/supplier-risk"
ALERTS = f"{RISK}/alerts"
DENIED = {403, 404}
REJECTED = {400, 409, 412, 422}
LOT = "PV42-L1120"
EVIDENCE = {
    "containment": "隔离同批在途及库存",
    "affected_lots": [LOT],
    "verification": "核对三批复检与收货记录，未再出现同类缺陷",
    "follow_up": "林艳下月复核新批次",
}


def as_uuid(value):
    return UUID(str(value))


def json_ok(response, expected=200):
    assert response.status_code == expected, response.text
    return response.json()


async def seed_rule(case, rule_id, category, thresholds):
    return await case.add_rule(rule_id, thresholds, category=category, weight=100)


async def seed_inspection(case, *, lot=LOT, pending=False):
    return await case.add_inspection(
        lot_no=lot,
        lot_qty=1500,
        sample_qty=1500,
        defect_qty=0 if pending else 5,
        defect_description=None if pending else "已确认安全特性异常",
        has_safety_defect=not pending,
        status="inspecting" if pending else "judged",
        inspection_result="pending" if pending else "rejected",
    )


async def seed_alert(case, *, status="open", offset=0, line=None, scar_id=None):
    alert = SupplierRiskAlert(
        supplier_id=as_uuid(case.supplier_id),
        factory_id=as_uuid(case.factory_id),
        product_line_code=line or case.product_line_code,
        snapshot_date=date.today() - timedelta(days=offset),
        risk_level="high",
        risk_score=75,
        quality_score=100,
        delivery_score=50,
        compliance_score=50,
        rule_results=[{
            "rule_id": "R10",
            "triggered": True,
            "score": 100,
            "detail": f"已确认来料安全缺陷，批次 {LOT}",
            "source_refs": [{"lot_no": LOT}],
        }],
        status=status,
        linked_scar_id=scar_id,
    )
    case.db.add(alert)
    await case.db.flush()
    return alert


async def seed_scar(case, *, status="verified", source_id=None, source_type="manual"):
    scar = SupplierSCAR(
        supplier_id=as_uuid(case.supplier_id),
        factory_id=as_uuid(case.factory_id),
        product_line_code=case.product_line_code,
        issued_by=as_uuid(case.manager_id),
        issued_date=date.today() - timedelta(days=40),
        scar_no=f"SR-{uuid4().hex[:10]}",
        status=status,
        source_type=source_type,
        source_id=source_id,
        description="PV-42 密封圈批次 " + LOT,
    )
    case.db.add(scar)
    await case.db.flush()
    return scar


async def seed_email_channel(case, address, *, enabled=True, line=None):
    channel = SupplierRiskNotificationChannel(
        supplier_id=as_uuid(case.supplier_id),
        factory_id=as_uuid(case.factory_id),
        product_line_code=line or case.product_line_code,
        channel_type="email",
        config={"addresses": [address]},
        enabled=enabled,
        min_risk_level="high",
        created_by=as_uuid(case.manager_id),
    )
    case.db.add(channel)
    await case.db.flush()
    return channel


async def alerts_for(case, headers=None):
    response = await case.api.get(
        ALERTS, params={"supplier_id": case.supplier_id, "page_size": 100},
        headers=headers or case.viewer,
    )
    return json_ok(response)


async def detail(case, alert_id, headers=None):
    return json_ok(await case.api.get(f"{ALERTS}/{alert_id}", headers=headers or case.viewer))


async def handle(case, alert_id, action, *, headers=None, **evidence):
    return await case.api.post(
        f"{ALERTS}/{alert_id}/handle",
        headers=headers or case.engineer,
        json={"action": action, **evidence},
    )


def triggered_rules(assessment):
    return {rule["rule_id"] for rule in assessment["rule_results"] if rule["triggered"]}


@pytest.fixture
async def safety_case(risk_case, monkeypatch):
    # Default channels in an isolated test database must never send externally.
    monkeypatch.setattr(notifier, "_send_email", AsyncMock())
    monkeypatch.setattr(notifier, "_send_webhook", AsyncMock())
    await seed_rule(risk_case, "R10", "compliance", {"keywords": ["安全特性"]})
    return risk_case


async def test_sr08_iqc_adjudication_manual_and_scoped_batch_share_results(safety_case, monkeypatch):
    case = safety_case
    inspection = await seed_inspection(case, pending=True)
    completed = asyncio.Event()

    @asynccontextmanager
    async def background_database():
        # Keep the actual background worker and evaluation. Bind its DB boundary
        # to the same isolated transaction after the route has saved its inputs.
        try:
            yield case.db
        finally:
            completed.set()

    monkeypatch.setattr(database, "get_tenant_aware_session", background_database)
    judge_response = await case.api.post(
        f"/api/iqc/inspections/{inspection.inspection_id}/judge",
        headers=case.manager,
        json={
            "inspection_result": "rejected", "defect_qty": 5, "sample_qty": 1500,
            "defect_description": "已确认安全特性异常", "has_safety_defect": True,
        },
    )
    await case.db.refresh(inspection)
    assert inspection.status == "judged", judge_response.text
    await asyncio.wait_for(completed.wait(), timeout=3)
    event_rows = (await alerts_for(case))["items"]
    assert len(event_rows) == 1
    event = event_rows[0]
    manual = json_ok(await case.evaluate())
    batch = await evaluate_all_suppliers(case.db, product_line_code=case.product_line_code)
    scheduled = [
        value for value in batch if str(value["supplier_id"]) == str(case.supplier_id)
    ]
    assert len(scheduled) == 1
    assert event["product_line_code"] == case.product_line_code
    assert (
        event["alert_id"] == manual["alert_id"] == str(scheduled[0]["alert_id"])
    )
    assert triggered_rules(event) == triggered_rules(manual) == triggered_rules(scheduled[0])
    assert "R10" in triggered_rules(event)
    assert event["risk_score"] == manual["risk_score"] == scheduled[0]["risk_score"]
    assert json_ok(judge_response)["status"] == "judged"


async def test_sr08_scheduled_default_scan_preserves_manual_supply_scope(safety_case):
    case = safety_case
    await seed_inspection(case)
    manual = json_ok(await case.evaluate())
    assert "R10" in triggered_rules(manual)
    # Nightly scheduler invokes this entry point without a preselected line.
    batch = await evaluate_all_suppliers(case.db)
    assert any(str(row["alert_id"]) == manual["alert_id"] for row in batch), (
        "The unfiltered nightly scan must reevaluate the same supply-scope alert"
    )
    persisted = (await alerts_for(case))["items"]
    assert [row["alert_id"] for row in persisted] == [manual["alert_id"]], persisted
    alert = persisted[0]
    assert alert["product_line_code"] == case.product_line_code
    assert alert.get("rule_version"), "The completed assessment must identify its rule version"


async def test_sr08_scar_state_change_refreshes_linked_risk_without_manual_rescan(safety_case):
    case = safety_case
    await seed_rule(case, "R04", "quality", {"open_days_limit": 10})
    await seed_inspection(case)
    scar = await seed_scar(case)
    before = json_ok(await case.evaluate())
    assert {"R04", "R10"} <= triggered_rules(before)
    closed = json_ok(await case.api.post(
        f"/api/scars/{scar.scar_id}/transition",
        headers=case.manager,
        json={"action": "close", "resolution_summary": "供应商纠正项已完成"},
    ))
    assert closed["status"] == "closed"
    current = await detail(case, before["alert_id"])
    assert "R04" not in triggered_rules(current), "SCAR closure should refresh the overdue-rule evidence"
    assert "R10" in triggered_rules(current)
    assert current["status"] != "closed"


async def test_sr08_incomplete_rule_does_not_erase_history_and_retry_recovers(safety_case):
    case = safety_case
    historical = await seed_alert(case, offset=1)
    historical_id = str(historical.alert_id)
    # This persisted legacy rule cannot be evaluated, independently of whether
    # today's configuration API accepts such a threshold.
    rule = await seed_rule(case, "R01", "quality", {"ppm_limit": 0, "window_days": 90})
    await seed_inspection(case)
    response = await case.evaluate()
    assert (await detail(case, historical_id))["risk_score"] == 75
    assert response.status_code < 500, response.text
    unfinished = response.json()
    rule.thresholds = {"ppm_limit": 1000, "window_days": 90}
    await case.db.flush()
    retried = json_ok(await case.evaluate())
    assert {"R01", "R10"} <= triggered_rules(retried)
    assert (await detail(case, historical_id))["risk_score"] == 75
    assert unfinished.get("assessment_status") == "incomplete", (
        "The failed rule must be visible as an incomplete assessment, not a completed or low-risk result",
        unfinished,
    )


async def test_sr09_multiple_reasons_for_same_lot_are_in_one_active_alert(safety_case):
    case = safety_case
    await seed_rule(case, "R01", "quality", {"ppm_limit": 1000, "window_days": 90})
    await seed_rule(case, "R03", "quality", {"consecutive_batches": 1, "batch_limit": 10})
    await seed_inspection(case)
    first = json_ok(await case.evaluate())
    second = json_ok(await case.evaluate())
    assert first["alert_id"] == second["alert_id"]
    matching = (await alerts_for(case))["items"]
    assert [row["alert_id"] for row in matching] == [first["alert_id"]]
    assert {"R01", "R03", "R10"} <= triggered_rules(matching[0])


async def test_sr09_independent_certificate_problem_is_not_merged_into_lot(safety_case):
    case = safety_case
    await seed_rule(case, "R08", "compliance", {"warning_days": [90, 60, 30]})
    await seed_inspection(case)
    lot_alert = json_ok(await case.evaluate())["alert_id"]
    case.db.add(SupplierCertification(
        supplier_id=as_uuid(case.supplier_id),
        factory_id=as_uuid(case.factory_id),
        cert_type="ISO 9001", cert_no="PV42-RISK-CERT",
        expiry_date=date.today() + timedelta(days=5),
    ))
    await case.db.flush()
    assessment = json_ok(await case.evaluate())
    assert "R08" in triggered_rules(assessment)
    rows = (await alerts_for(case))["items"]
    certificate_alerts = [
        row for row in rows if row["alert_id"] != lot_alert and "R08" in triggered_rules(row)
    ]
    assert len(certificate_alerts) == 1, "Independent certificate risk must have its own alert and follow-up"


async def test_sr09_new_lot_after_closure_creates_a_linked_recurrence(safety_case):
    case = safety_case
    closed = await seed_alert(case, status="closed")
    await seed_inspection(case, lot="PV42-L1121")
    next_alert = json_ok(await case.evaluate())["alert_id"]
    assert (await detail(case, closed.alert_id))["status"] == "closed"
    assert next_alert != str(closed.alert_id), "A newly defective lot must not reuse a closed alert"
    next_state = await detail(case, next_alert)
    assert next_state["status"] == "open"
    assert next_state.get("prior_alert_id") == str(closed.alert_id)


async def test_sr10_alert_remains_one_owned_workbench_task_on_repeat_evaluation(safety_case):
    case = safety_case
    await seed_inspection(case)
    alert_id = json_ok(await case.evaluate())["alert_id"]
    assert json_ok(await case.evaluate())["alert_id"] == alert_id
    owner = json_ok(await case.api.get("/api/dashboard/summary", headers=case.engineer))
    owner_tasks = [task for task in owner.get("my_tasks", []) if task.get("alert_id") == alert_id]
    assert len(owner_tasks) == 1, "The quality engineer's workbench must contain one actionable task"
    task = owner_tasks[0]
    assert str(task.get("assignee_id")) == str(case.engineer_id)
    assert task.get("product_line_code") == case.product_line_code
    assert task.get("risk_level") == "high"
    assert task.get("due_at")
    assert task.get("evidence_url")
    reader = json_ok(await case.api.get("/api/dashboard/summary", headers=case.viewer))
    assert alert_id not in {item.get("alert_id") for item in reader.get("my_tasks", [])}


async def test_sr10_only_enabled_channel_is_used_and_reassessment_does_not_send_again(safety_case):
    case = safety_case
    active = await seed_email_channel(case, "risk-owner@example.invalid")
    await seed_email_channel(case, "disabled@example.invalid", enabled=False)
    await seed_email_channel(case, "other-line@example.invalid", line=case.other_line_code)
    await seed_inspection(case)
    first = json_ok(await case.evaluate())
    second = json_ok(await case.evaluate())
    assert first["alert_id"] == second["alert_id"]
    calls = notifier._send_email.await_args_list
    assert [(args[0].channel_id, str(args[1].alert_id)) for args, _ in calls] == [
        (active.channel_id, first["alert_id"]),
    ]


async def test_sr10_failed_delivery_is_traceable_and_can_retry_without_recreating_alert(risk_case, monkeypatch):
    case = risk_case
    transport = AsyncMock(side_effect=[OSError("fixture mail transport unavailable"), {}])
    monkeypatch.setattr(notifier, "aiosmtplib", SimpleNamespace(send=transport))
    await seed_rule(case, "R10", "compliance", {"keywords": ["安全特性"]})
    channel = await seed_email_channel(case, "risk-owner@example.invalid")
    await seed_inspection(case)
    result = json_ok(await case.evaluate())
    alert_id = result["alert_id"]
    transport.assert_awaited_once()
    pending = await detail(case, alert_id)
    assert pending["status"] == "open"
    deliveries = pending.get("notification_deliveries", [])
    failed = [row for row in deliveries if row.get("status") == "failed"]
    assert len(failed) == 1, "A failed outbound delivery must be visible on a still-actionable alert"
    delivery = failed[0]
    assert delivery["channel_id"] == str(channel.channel_id)
    retry = await case.api.post(
        f"{ALERTS}/{alert_id}/notifications/{delivery['id']}/retry", headers=case.manager,
    )
    assert retry.status_code in {200, 202}, retry.text
    assert transport.await_count == 2
    assert (await alerts_for(case))["total"] == 1


async def test_sr10_level_upgrade_keeps_original_alert_and_dispatches_one_escalation(safety_case):
    case = safety_case
    inspection = await seed_inspection(case)
    await seed_email_channel(case, "risk-owner@example.invalid")
    first = json_ok(await case.evaluate())
    assert first["risk_level"] == "high"

    for rule_id, category, thresholds in (
        ("R01", "quality", {"ppm_limit": 100, "window_days": 90}),
        ("R02", "quality", {"acceptance_rate_min": 0.9}),
        ("R03", "quality", {"consecutive_batches": 1}),
        ("R06", "delivery", {"delivery_score_min": 90}),
    ):
        await seed_rule(case, rule_id, category, thresholds)
    case.db.add(SupplierEvaluation(
        supplier_id=inspection.supplier_id, factory_id=inspection.factory_id,
        eval_period=date.today().strftime("%Y-%m"), eval_type="quarterly",
        quality_score=50, delivery_score=0, service_score=50, total_score=30, grade="D",
        evaluated_by=as_uuid(case.manager_id),
    ))
    await case.db.flush()
    # At least one severe rule per dimension remains active. Make those rules
    # dominant so a legitimate score increase can cross the configured 80 cutoff.
    for rule_id in ("R01", "R06", "R10"):
        selected = await case.db.scalar(select(SupplierRiskConfig).where(
            SupplierRiskConfig.supplier_id == as_uuid(case.supplier_id),
            SupplierRiskConfig.product_line_code == case.product_line_code,
            SupplierRiskConfig.rule_id == rule_id,
        ))
        selected.weight = 1000
        if rule_id == "R06":
            selected.thresholds = {"delivery_score_min": 90, "decline_ratio": 0.15}
    await case.db.flush()
    upgraded = json_ok(await case.evaluate())
    assert upgraded["risk_level"] == "critical", upgraded
    assert upgraded["alert_id"] == first["alert_id"]
    assert (await detail(case, first["alert_id"]))["alert_type"] == "escalated"
    await case.evaluate()
    assert notifier._send_email.await_count == 2


@pytest.mark.parametrize(
    "payload",
    [{}, {"note": "供应商已回复，会补有效性证据"}, {"affected_lots": [LOT]}],
    ids=["acknowledgement-only", "reply-only", "lots-without-validation"],
)
async def test_sr11_acknowledged_alert_requires_closure_evidence(risk_case, payload):
    case = risk_case
    alert = await seed_alert(case)
    acknowledged = json_ok(await handle(case, alert.alert_id, "acknowledge"))
    assert acknowledged["status"] == "acknowledged"
    assert acknowledged["handled_by"] == str(case.engineer_id)
    outcome = await handle(case, alert.alert_id, "close", headers=case.manager, **payload)
    current = await detail(case, alert.alert_id)
    assert current["status"] not in {"closed", "resolved"}, "Acknowledging or uploading a reply is not verification"
    assert outcome.status_code in REJECTED, outcome.text


async def test_sr11_completed_scar_leaves_alert_pending_effectiveness_review(risk_case):
    case = risk_case
    scar = await seed_scar(case)
    alert = await seed_alert(case, status="action_taken", scar_id=scar.scar_id)
    result = json_ok(await case.api.post(
        f"/api/scars/{scar.scar_id}/transition", headers=case.manager,
        json={"action": "close", "resolution_summary": "已确认供应商纠正项目执行"},
    ))
    assert result["status"] == "closed"
    current = await detail(case, alert.alert_id)
    assert current["status"] not in {"closed", "resolved"}, "SCAR closure alone cannot verify the risk scope"


async def test_sr11_completed_8d_update_cannot_bypass_risk_effectiveness_review(risk_case):
    case = risk_case
    completed = CAPAEightD(
        document_no=f"8D-SR-{uuid4().hex[:8]}",
        title="PV-42 已批准关闭的 8D",
        supplier_id=as_uuid(case.supplier_id), factory_id=as_uuid(case.factory_id),
        product_line_code=case.product_line_code,
        created_by=as_uuid(case.manager_id), status="D8_CLOSURE", severity="严重",
    )
    case.db.add(completed)
    await case.db.flush()
    alert = await seed_alert(case, status="action_taken")
    alert.linked_capa_id = completed.report_id
    await case.db.flush()
    updated = json_ok(await case.api.put(
        f"/api/capa/{completed.report_id}", headers=case.manager,
        json={"due_date": date.today().isoformat()},
    ))
    assert updated["status"] == "D8_CLOSURE"
    assert (await detail(case, alert.alert_id))["status"] not in {"closed", "resolved"}


async def test_sr11_quality_review_keeps_evidence_actor_and_time(risk_case):
    case = risk_case
    alert = await seed_alert(case, status="acknowledged")
    sent = await handle(case, alert.alert_id, "submit_review", **EVIDENCE)
    assert sent.status_code in {200, 202}, sent.text
    result = json_ok(await handle(
        case, alert.alert_id, "close", headers=case.manager,
        note="已复核受影响批次及后续监视安排",
    ))
    assert result["status"] in {"closed", "resolved"}
    assert result["handled_by"] == str(case.manager_id)
    assert result["handled_at"]
    assert result.get("handle_note") == "已复核受影响批次及后续监视安排"
    review = (await detail(case, alert.alert_id)).get("closure_evidence", {})
    assert all(review.get(key) == value for key, value in EVIDENCE.items())


@pytest.mark.parametrize("headers_name,reason,statuses", [
    ("engineer", "同一批已由 IQC 复核", DENIED),
    ("manager", " ", REJECTED),
    ("manager", "可能是来源重复，尚未核对原始记录", REJECTED),
], ids=["quality-authority-required", "exclusion-reason-required", "exclusion-evidence-required"])
async def test_sr11_false_alarm_exclusion_requires_quality_authority_and_reason(
    risk_case, headers_name, reason, statuses,
):
    case = risk_case
    alert = await seed_alert(case)
    result = await handle(case, alert.alert_id, "ignore", headers=getattr(case, headers_name), note=reason)
    assert (await detail(case, alert.alert_id))["status"] == "open"
    assert result.status_code in statuses, result.text


@pytest.mark.parametrize(
    "kind,document_route,id_key,link_key",
    [("scar", "scars", "scar_id", "linked_scar_id"), ("capa", "capa", "capa_id", "linked_capa_id")],
    ids=["supplier-correction", "cross-functional-8d"],
)
async def test_sr12_creating_linked_corrective_action_keeps_draft_and_scope(
    risk_case, kind, document_route, id_key, link_key,
):
    case = risk_case
    alert = await seed_alert(case)
    created = json_ok(await case.api.post(f"{ALERTS}/{alert.alert_id}/{kind}", headers=case.engineer))
    record = json_ok(await case.api.get(f"/api/{document_route}/{created[id_key]}", headers=case.engineer))
    assert record["supplier_id"] == str(case.supplier_id)
    assert record["product_line_code"] == case.product_line_code
    assert (await detail(case, alert.alert_id))[link_key] == created[id_key]
    assert record.get("submission_status", record["status"]) == "draft", record
    assert LOT in record.get("affected_lots", record.get("d3_affected_lots", []))


async def test_sr12_existing_scar_for_same_alert_is_reused_on_repeat_submit(risk_case):
    case = risk_case
    alert = await seed_alert(case)
    original = await seed_scar(case, status="open", source_id=alert.alert_id, source_type="risk_alert")
    endpoint = f"{ALERTS}/{alert.alert_id}/scar"
    for _ in range(2):
        outcome = await case.api.post(endpoint, headers=case.engineer)
        assert outcome.status_code in {200, 201, 409}, outcome.text
    persisted = list(await case.db.scalars(select(SupplierSCAR.scar_id).where(
        SupplierSCAR.source_type == "risk_alert", SupplierSCAR.source_id == alert.alert_id,
    )))
    assert persisted == [original.scar_id], persisted
    assert (await detail(case, alert.alert_id))["linked_scar_id"] == str(original.scar_id)


async def test_sr12_evaluating_high_risk_does_not_automatically_change_supply_status(safety_case):
    case = safety_case
    supplier = await case.db.get(Supplier, as_uuid(case.supplier_id))
    original = supplier.status
    await seed_inspection(case)
    result = json_ok(await case.evaluate())
    assert result["risk_level"] in {"high", "critical"}
    await case.db.refresh(supplier)
    current = await detail(case, result["alert_id"])
    assert supplier.status == original == "approved"
    assert current["linked_scar_id"] is None
    assert current["linked_capa_id"] is None


@pytest.fixture
async def d7_input(risk_case):
    case = risk_case
    await seed_rule(case, "R11", "quality", {
        "base_score": 10, "severe_bonus": 10, "repeat_bonus": 10,
    })
    report = CAPAEightD(
        document_no=f"8D-SR-{uuid4().hex[:8]}",
        title="PV-42 密封圈重复异常",
        supplier_id=as_uuid(case.supplier_id), factory_id=as_uuid(case.factory_id),
        product_line_code=case.product_line_code,
        created_by=as_uuid(case.engineer_id), status="D7_COMPLETED", severity="严重",
        d2_description=f"来料批次 {LOT}",
    )
    case.db.add(report)
    await case.db.flush()
    # The D7-to-outbox producer is already exercised in the dedicated 8D tests.
    # Replay its real persisted event through the worker and both product views.
    event = SupplierRiskCapaInput(
        capa_id=report.report_id,
        supplier_id=report.supplier_id,
        factory_id=report.factory_id,
        product_line_code=report.product_line_code,
        created_by=report.created_by,
        severity=report.severity,
        disposition="退货",
        repeat_confirmed=True,
        repeat_detection_status="matched",
        matched_capa_nos=["8D-PV42-001"],
    )
    case.db.add(event)
    await case.db.flush()
    return case, report, event


async def send_d7_input(case, event):
    claimed = await claim_batch(case.db, batch_size=20)
    record = next(row for row in claimed if str(row["input_id"]) == str(event.input_id))
    await process_one(case.db, record)
    await case.db.refresh(event)
    assert event.status == "processed", event.last_error
    return record


async def test_sr13_duplicate_d7_delivery_is_counted_once_with_original_input_evidence(d7_input):
    case, report, event = d7_input
    claim = await send_d7_input(case, event)
    await process_one(case.db, claim)
    projection = json_ok(await case.api.get(f"/api/capa/{report.report_id}", headers=case.engineer))
    assert projection["supplier_risk_input"]["input_id"] == str(event.input_id)
    assert projection["supplier_risk_input"]["repeat_confirmed"] is True
    alert_id = projection["supplier_risk_input"]["linked_alert"]["alert_id"]
    assert alert_id == str(event.linked_alert_id)
    risk = await detail(case, alert_id)
    assert risk["product_line_code"] == case.product_line_code
    assert [rule["rule_id"] for rule in risk["rule_results"] if rule["triggered"]].count("R11") == 1
    assert (await alerts_for(case))["total"] == 1
    sent = list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == report.report_id, AuditLog.action == "SUPPLIER_RISK_INPUT_SENT",
    )))
    assert len(sent) == 1
    for key, value in {"severity": "严重", "disposition": "退货", "repeat_confirmed": True}.items():
        assert sent[0].changed_fields[key] == value


async def test_sr13_repeat_correction_preserves_prior_decision_and_links_current_risk(d7_input):
    case, report, event = d7_input
    await send_d7_input(case, event)
    original_alert = str(event.linked_alert_id)
    revised = json_ok(await case.api.post(
        f"/api/capa/{report.report_id}/confirm-repeat",
        headers=case.engineer,
        json={"repeat_confirmed": False},
    ))
    risk_input = revised["supplier_risk_input"]
    assert risk_input["repeat_confirmed"] is False
    assert risk_input["linked_alert"]["alert_id"] == original_alert
    assert (await alerts_for(case))["total"] == 1
    decisions = list(await case.db.scalars(
        select(AuditLog).where(
            AuditLog.record_id == report.report_id,
            AuditLog.action.in_(["SUPPLIER_RISK_INPUT_SENT", "SUPPLIER_RISK_CHANGED"]),
        ).order_by(AuditLog.operated_at, AuditLog.action.desc())
    ))
    assert {row.action: row.changed_fields["repeat_confirmed"] for row in decisions} == {
        "SUPPLIER_RISK_INPUT_SENT": True, "SUPPLIER_RISK_CHANGED": False,
    }
    risk = await detail(case, original_alert)
    assert any(
        str(source.get("capa_id")) == str(report.report_id)
        for source in risk.get("sources", [])
    ), "The risk side also needs a traceable link to the original 8D"


async def test_sr13_d7_return_from_linked_8d_keeps_original_alert_and_source(d7_input):
    case, report, event = d7_input
    await seed_rule(case, "R10", "compliance", {"keywords": ["安全特性"]})
    await seed_inspection(case)
    alert = await seed_alert(case)
    alert.linked_capa_id = report.report_id
    await case.db.flush()
    await send_d7_input(case, event)
    assert str(event.linked_alert_id) == str(alert.alert_id)
    assert (await alerts_for(case))["total"] == 1
    risk = await detail(case, alert.alert_id)
    assert risk["linked_capa_id"] == str(report.report_id)
    assert {"R10", "R11"} <= triggered_rules(risk), "New D7 evidence must not erase the initial cause"
    safety_rule = next(item for item in risk["rule_results"] if item["rule_id"] == "R10")
    assert {"lot_no": LOT} in safety_rule.get("source_refs", []), "The original lot must remain traceable"


@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
async def test_sr16_list_and_dashboard_do_not_include_out_of_scope_alerts(risk_case, actor):
    case = risk_case
    alert = await seed_alert(case)
    visible = await alerts_for(case)
    assert visible["total"] == 1
    assert visible["items"][0]["alert_id"] == str(alert.alert_id)
    other = getattr(case, actor)
    foreign = await alerts_for(case, headers=other)
    assert foreign["total"] == 0
    assert foreign["items"] == []
    own_totals = json_ok(await case.api.get(f"{RISK}/dashboard", headers=case.viewer))
    foreign_totals = json_ok(await case.api.get(f"{RISK}/dashboard", headers=other))
    assert own_totals["high_risk_count"] == 1
    assert foreign_totals["high_risk_count"] == 0
    assert foreign_totals["open_alert_count"] == 0
    assert foreign_totals["supplier_risk_points"] == []


@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
@pytest.mark.parametrize("action", ["detail", "acknowledge", "scar", "capa"])
async def test_sr16_direct_alert_requests_recheck_factory_and_line(risk_case, actor, action):
    case = risk_case
    alert = await seed_alert(case)
    target = f"{ALERTS}/{alert.alert_id}"
    auth = getattr(case, actor)
    if action == "detail":
        response = await case.api.get(target, headers=auth)
    elif action == "acknowledge":
        response = await handle(case, alert.alert_id, action, headers=auth)
    else:
        response = await case.api.post(f"{target}/{action}", headers=auth)
    state = await detail(case, alert.alert_id)
    assert state["status"] == "open", state
    assert state["linked_scar_id"] is None and state["linked_capa_id"] is None, state
    assert response.status_code in DENIED, response.text


async def test_sr16_viewer_reads_but_cannot_acknowledge_or_launch_evaluation(risk_case):
    case = risk_case
    alert = await seed_alert(case)
    assert (await detail(case, alert.alert_id))["alert_id"] == str(alert.alert_id)
    denied = await handle(case, alert.alert_id, "acknowledge", headers=case.viewer)
    assert denied.status_code == 403
    evaluation = await case.api.post(
        f"{RISK}/evaluate/{case.supplier_id}", headers=case.viewer,
        params={"product_line_code": case.product_line_code},
    )
    assert evaluation.status_code == 403
    assert (await detail(case, alert.alert_id))["status"] == "open"


@pytest.mark.parametrize("action", ["list", "update"])
async def test_sr16_same_factory_rule_configuration_id_cannot_be_used_from_another_line(risk_case, action):
    case = risk_case
    rule = await seed_rule(case, "R01", "quality", {"ppm_limit": 1000})
    if action == "list":
        foreign_rules = json_ok(await case.api.get(f"{RISK}/configs", headers=case.other_line))
        assert str(rule.config_id) not in {row["config_id"] for row in foreign_rules}
    else:
        modification = await case.api.put(
            f"{RISK}/configs/{rule.config_id}", headers=case.other_line,
            json={"thresholds": {"ppm_limit": 4000}},
        )
        await case.db.refresh(rule)
        assert rule.thresholds["ppm_limit"] == 1000
        assert modification.status_code in DENIED, modification.text


async def test_sr16_scoped_config_admin_can_configure_rules_but_has_no_quality_decision(risk_case):
    case = risk_case
    rule = await seed_rule(case, "R01", "quality", {"ppm_limit": 1000})
    allowed = json_ok(await case.api.put(
        f"{RISK}/configs/{rule.config_id}", headers=case.config_admin,
        json={"thresholds": {"ppm_limit": 4000}},
    ))
    assert allowed["thresholds"]["ppm_limit"] == 4000
    alert = await seed_alert(case, status="acknowledged")
    denied = await handle(
        case, alert.alert_id, "close", headers=case.config_admin,
        note="配置员试图关闭", **EVIDENCE,
    )
    assert (await detail(case, alert.alert_id))["status"] == "acknowledged"
    assert denied.status_code in DENIED, denied.text


@pytest.mark.parametrize("action", ["list", "update"])
async def test_sr16_same_factory_notification_channel_is_hidden_and_protected_outside_line(risk_case, action):
    case = risk_case
    channel = await seed_email_channel(case, "authorized@example.invalid")
    own = json_ok(await case.api.get(f"{RISK}/channels", headers=case.manager))
    assert str(channel.channel_id) in {row["channel_id"] for row in own}
    if action == "list":
        foreign = json_ok(await case.api.get(f"{RISK}/channels", headers=case.other_line))
        assert str(channel.channel_id) not in {row["channel_id"] for row in foreign}
    else:
        update = await case.api.put(
            f"{RISK}/channels/{channel.channel_id}", headers=case.other_line,
            json={"enabled": False},
        )
        await case.db.refresh(channel)
        assert channel.enabled
        assert update.status_code in DENIED, update.text


async def test_webhook_channel_capabilities_never_cross_the_read_boundary(risk_case, monkeypatch):
    from cryptography.fernet import Fernet
    from app.services.supplier_risk.notifier import _open_webhook

    case = risk_case
    route = f"{RISK}/channels"
    config = {"url": "https://notify.invalid/capability-a?token=capability-b", "secret": "signing-secret",
              "basic_username": "example", "basic_password": "private-password"}
    payload = {"channel_type": "webhook", "config": config, "product_line_code": case.product_line_code}
    monkeypatch.delenv("RISK_ENCRYPTION_KEY", raising=False)
    assert (await case.api.post(route, json=payload, headers=case.manager)).status_code == 503
    monkeypatch.setenv("RISK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    for url in ("https://user:password@notify.invalid/path", "https://notify.invalid/#secret",
                "http://notify.invalid/hook", "https://notify.invalid:999999"):
        response = await case.api.post(route, json={**payload, "config": {"url": url}}, headers=case.manager)
        assert response.status_code == 422 and url not in response.text
    created = json_ok(await case.api.post(route, json=payload, headers=case.manager))
    safe = {"url": "***", "requires_reconfiguration": False}
    assert created["config"] == safe
    channel_id = UUID(created["channel_id"])
    row = await case.db.get(SupplierRiskNotificationChannel, channel_id)
    assert set(row.config) == {"webhook_encrypted"}
    assert "capability" not in str(row.config) and "private-password" not in str(row.config)
    assert _open_webhook(row).basic_password == config["basic_password"]
    changed = json_ok(await case.api.put(f"{route}/{channel_id}", headers=case.manager, json={
        "config": {"url": "https://other.invalid/secret", "bearer_token": "replacement"},
    }))
    assert changed["config"] == safe
    await case.db.refresh(row)
    assert _open_webhook(row).basic_password is None and _open_webhook(row).bearer_token == "replacement"
    assert json_ok(await case.api.get(route, headers=case.viewer))[0]["config"] == safe
    monkeypatch.setenv("RISK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(RuntimeError):
        _open_webhook(row)
    row.config = config
    await case.db.flush()
    legacy = json_ok(await case.api.get(route, headers=case.viewer))
    assert legacy[0]["config"] == {"url": "***", "requires_reconfiguration": True}


@pytest.mark.parametrize("scope", ["TENANT", "FACTORY", "SUPPLIER", "PRODUCT_LINE", "SCOPE"])
async def test_sr10_channel_quota_counts_disabled_rows_and_releases_on_delete(risk_case, monkeypatch, scope):
    from cryptography.fernet import Fernet

    from app.api import supplier_risk as routes

    case = risk_case
    route = f"{RISK}/channels"
    monkeypatch.setenv("RISK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(routes, f"_{scope}_CHANNEL_LIMIT", 1)
    payload = {"channel_type": "webhook", "config": {"url": "https://example.invalid/hook"},
               "product_line_code": case.product_line_code, "supplier_id": case.supplier_id}
    row = json_ok(await case.api.post(route, json={**payload, "enabled": False}, headers=case.manager))
    assert (await case.api.post(route, json=payload, headers=case.manager)).status_code == 429
    deleted = await case.api.delete(f"{route}/{row['channel_id']}", headers=case.manager)
    assert deleted.status_code in {200, 204}
    assert json_ok(await case.api.post(route, json=payload, headers=case.manager))["enabled"]


async def test_sr10_legacy_fanout_is_filtered_before_limit_and_deduplicated(risk_case, monkeypatch):
    case = risk_case
    monkeypatch.setattr(notifier, "_MAX_CHANNELS_PER_ALERT", 2)
    sender = AsyncMock()
    monkeypatch.setattr(notifier, "_send_email", sender)
    alert = await seed_alert(case)
    for _ in range(3):
        await seed_email_channel(case, "other@example.invalid", line=case.other_line_code)
        critical = await seed_email_channel(case, "critical@example.invalid")
        critical.min_risk_level = "critical"
    channels = [await seed_email_channel(case, f"{i}@example.invalid") for i in range(5)]
    await case.db.commit()
    for _ in range(2):
        await notifier.send_notifications(case.db, alert, case.product_line_code)
    delivered = {args[0].channel_id for args, _ in sender.await_args_list}
    assert sender.await_count == len(delivered) == 2
    assert delivered <= {channel.channel_id for channel in channels}


async def test_sr10_shared_deadline_stops_fanout_and_records_timeout(risk_case, monkeypatch):
    case = risk_case
    alert = await seed_alert(case)
    for _ in range(3):
        await seed_email_channel(case, "risk@example.invalid")
    await case.db.commit()

    async def stall(*args):
        await asyncio.Event().wait()

    sender = AsyncMock(side_effect=stall)
    monkeypatch.setattr(notifier, "_send_email", sender)
    # The outer fixture maps commit to flush. Give dispatch real savepoint commits.
    async with AsyncSession(
        bind=await case.db.connection(), expire_on_commit=False, join_transaction_mode="create_savepoint",
    ) as session:
        async with asyncio.timeout(3):
            await notifier.send_notifications_by_alert_id(
                session, alert.alert_id, case.product_line_code, deadline=asyncio.get_running_loop().time() + 0.5,
            )
        sender.assert_awaited_once()
        assert not session.in_transaction()
    await case.db.refresh(alert)
    deliveries = alert.workflow_data["notification_deliveries"]
    assert [(attempt["status"], attempt["error"]) for attempt in deliveries] == [("failed", "TimeoutError")]
