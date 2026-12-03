"""CQ-01–07 through the customer complaint and workbench APIs.

Routes or payload fields for evidence, notification receipts, revisions and reopening
describe provisional wire shapes where the current operations do not expose them.
Delivery actions record a controlled manual handoff or a replayed receipt. These
tests never contact a customer or dispatch live mail.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.customer_quality import Customer, CustomerComplaint

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

COMPLAINTS = "/api/customer-complaints"
WORKBENCH = "/api/dashboard/summary"
LOT = "PV42-P1102"
SITE = "客户 A 苏州收货点"
RECEIVED_AT = "2026-11-06T09:00:00+08:00"
INITIAL_DUE = "2026-11-06T17:00:00+08:00"
FINAL_DUE = "2026-11-23T17:00:00+08:00"
SERIALS = [f"PV42-{index:03d}" for index in range(1, 5)]
REJECTED = {400, 403, 409, 422}


def ok(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def detail_url(complaint):
    return f"{COMPLAINTS}/{complaint.complaint_id}"


async def detail(case, complaint):
    return ok(await case.api.get(detail_url(complaint), headers=case.viewer))


async def post_action(case, complaint, action, *, actor=None, **data):
    return await case.api.post(
        f"{detail_url(complaint)}/{action}", headers=actor or case.manager, json=data
    )


async def update(case, complaint, *, actor=None, **data):
    return await case.api.put(detail_url(complaint), headers=actor or case.engineer, json=data)


async def audit_entries(case, complaint):
    return list(await case.db.scalars(
        select(AuditLog).where(
            AuditLog.record_id == complaint.complaint_id,
            AuditLog.table_name == "customer_complaints",
        )
    ))


async def create(case, **changes):
    payload = {
        "complaint_no": f"CQ-{uuid4().hex[:10]}",
        "customer_id": case.customer_id,
        "product_line_code": case.product_line_code,
        "product_id": case.part_no,
        "batch_no": LOT,
        "serial_number": SERIALS[0],
        "category": "function",
        "severity": "严重",
        "defect_desc": "进货检验发现 PV-42 B 版泵体渗漏，疑似 6 件",
        "impact_qty": 6,
        "received_date": "2026-11-06",
        "received_at": RECEIVED_AT,
        "customer_site": SITE,
        "customer_case_no": "A-NCR-1106",
        "product_revision": "B",
        "attachments": [{"name": "来件照片.pdf", "source_id": "A-EVIDENCE-01"}],
        "source": {"channel": "email", "reference": "A-MAIL-01"},
    } | changes
    return await case.api.post(COMPLAINTS, headers=case.engineer, json=payload)


async def customer_confirmation_policy(case, *, required):
    customer = await case.db.get(Customer, UUID(case.customer_id))
    customer.csr_list = [{
        "type": "complaint_closure",
        "customer_confirmation_required": required,
        "reference": "A-CONTRACT-2026-09",
    }]
    await case.db.flush()


def closure_packet(**changes):
    return {
        "final_reply": {
            "version": 2, "delivery_status": "delivered",
            "delivery_reference": "A-REPLY-V2", "delivered_at": "2026-11-20T13:00:00+08:00",
        },
        "disposition": {"status": "completed", "references": ["A-RMA-SCRAP-02", "A-RMA-RETAIN-01"]},
        "corrective_evidence": {"status": "verified", "reference": "A-PV42-EFFECTIVENESS-01"},
        "customer_confirmation": {
            "status": "accepted", "reference": "A-ACK-02", "reply_version": 2,
        },
        "closure_basis": "PV-42 处置及纠正证据已复核，符合客户结案约定",
    } | changes


async def record_closure_packet(case, complaint, packet, *, record_disposition=True):
    ok(await post_action(
        case, complaint, "replies", stage="final", text="试验、纠正与处置结果已复核后告知客户",
        channel="manual_record", recipient_customer_id=case.customer_id, **packet["final_reply"],
    ))
    if record_disposition:
        for reference in packet["disposition"]["references"]:
            ok(await post_action(case, complaint, "closure-evidence", kind="disposition", status="completed",
                                 reference=reference, reason="核对仓库正式执行凭证"))
    ok(await post_action(case, complaint, "closure-evidence", kind="corrective_evidence",
                         reason="核对通过的纠正效果报告", **packet["corrective_evidence"]))
    confirmation = packet["customer_confirmation"]
    if confirmation and confirmation["status"] == "accepted":
        ok(await post_action(case, complaint, "closure-evidence", kind="customer_confirmation",
                             reason="收到客户对该终稿的书面接受", **confirmation))


async def test_cq01_receipt_preserves_customer_original_and_actual_source(cq_case):
    record = ok(await create(cq_case))
    assert (record["customer_id"], record["product_id"], record["batch_no"], record["status"]) == (
        cq_case.customer_id, cq_case.part_no, LOT, "open",
    )
    assert (record["customer_case_no"], record["customer_site"]) == ("A-NCR-1106", SITE)
    assert datetime.fromisoformat(record["received_at"]) == datetime.fromisoformat(RECEIVED_AT)
    assert record["product_revision"] == "B"
    assert [item["source_id"] for item in record["attachments"]] == ["A-EVIDENCE-01"]


async def test_cq01_forwarded_message_extends_sources_without_duplicate_case(cq_case):
    initial = ok(await create(cq_case))
    forwarded = ok(await create(cq_case, source={"channel": "manual", "reference": "A-FORWARD-02"}))
    assert forwarded["complaint_id"] == initial["complaint_id"]
    assert {item["reference"] for item in forwarded["sources"]} == {"A-MAIL-01", "A-FORWARD-02"}
    rows = ok(await cq_case.api.get(COMPLAINTS, params={"customer_id": cq_case.customer_id}, headers=cq_case.viewer))
    assert [row["complaint_id"] for row in rows["items"]] == [initial["complaint_id"]]


async def test_cq01_same_external_number_for_other_customer_remains_separate(cq_case):
    initial = ok(await create(cq_case))
    separate = ok(await create(cq_case, customer_id=cq_case.other_customer_id))
    assert separate["complaint_id"] != initial["complaint_id"]
    assert separate["customer_case_no"] == initial["customer_case_no"]
    assert separate["customer_id"] == cq_case.other_customer_id


async def test_cq01_no_external_reference_enters_duplicate_review_without_merging(cq_case):
    initial = ok(await create(cq_case))
    candidate = ok(await create(cq_case, customer_case_no=None))
    assert candidate["complaint_id"] != initial["complaint_id"]
    assert candidate["status"] == "open"
    assert candidate["duplicate_review"]["status"] == "pending"
    assert initial["complaint_id"] in candidate["duplicate_review"]["candidate_ids"]


async def test_cq02_confirmed_units_preserve_original_six_and_unique_serial_evidence(cq_case):
    complaint = await cq_case.add_complaint(impact_qty=6)
    result = ok(await update(
        cq_case, complaint, actor=cq_case.manager, impact_qty=4,
        confirmed_serial_numbers=SERIALS + [SERIALS[0]],
        confirmation_evidence_ref="A-LAB-LEAK-001",
    ))
    assert result["impact_qty"] == 4
    logs = await audit_entries(cq_case, complaint)
    assert any(
        log.operated_by == cq_case.manager_id and log.changed_fields.get("impact_qty") == {"before": 6, "after": 4}
        for log in logs
    )
    assert result.get("reported_quantity") == 6, result
    assert result["confirmed_quantity"] == 4
    assert sorted(result["confirmed_serial_numbers"]) == SERIALS
    assert result["confirmation_evidence_ref"] == "A-LAB-LEAK-001"


@pytest.mark.parametrize("own_shipment_count", [0, 2], ids=["no-matching-source", "split-shipment"])
async def test_cq02_scope_matches_split_shipment_and_explains_unavailable_sources(cq_case, own_shipment_count):
    complaint = await cq_case.add_complaint(batch_no=LOT, impact_qty=6)
    own = [await cq_case.add_shipment(quantity=qty, destination=SITE) for qty in [2, 4][:own_shipment_count]]
    await cq_case.add_shipment(product_line_code=cq_case.other_line_code, quantity=100, destination=SITE)
    await cq_case.add_shipment(customer_id=UUID(cq_case.other_customer_id), quantity=70, destination=SITE)

    record = await detail(cq_case, complaint)
    trace = record.get("affected_scope")
    assert isinstance(trace, dict), record
    assert {item["shipment_id"] for item in trace["customer_shipments"]} == {str(row.shipment_id) for row in own}
    assert trace["shipment_quantity"] == (6 if own else None)
    if not own:
        assert trace["shipment_status"] == "pending_verification"
        assert trace["shipment_status_reason"]
    assert trace["supplier_lot_status"] == "pending_verification"
    assert trace["supplier_lot_status_reason"]


async def test_cq03_reclassification_and_reassignment_capture_prior_values(cq_case):
    complaint = await cq_case.add_complaint(category="appearance", severity="一般", assignee_id=cq_case.engineer_id)
    result = ok(await update(
        cq_case, complaint, actor=cq_case.manager, category="safety", severity="严重",
        assignee_id=str(cq_case.manager_id), due_date="2026-11-07",
        change_reason="现场确认泄漏影响扩大，重新评估风险与期限",
    ))
    assert (result["category"], result["severity"], result["assignee_id"]) == (
        "safety", "严重", str(cq_case.manager_id),
    )
    changed, = [entry for entry in await audit_entries(cq_case, complaint) if entry.action == "UPDATE"]
    assert changed.operated_by == cq_case.manager_id
    assert changed.changed_fields["severity"] == {"before": "一般", "after": "严重"}
    assert changed.changed_fields.get("change_reason") == "现场确认泄漏影响扩大，重新评估风险与期限"


async def test_cq03_existing_overdue_filter_excludes_due_today_and_closed(cq_case):
    today = date.today()
    late = await cq_case.add_complaint(status="investigating", due_date=today - timedelta(days=1))
    due_today = await cq_case.add_complaint(due_date=today)
    await cq_case.add_complaint(status="closed", due_date=today - timedelta(days=1), closed_at=datetime.now(UTC))
    late_list = ok(await cq_case.api.get(
        COMPLAINTS, params={"overdue": True, "customer_id": cq_case.customer_id}, headers=cq_case.viewer,
    ))
    ids = {row["complaint_id"] for row in late_list["items"]}
    assert ids == {str(late.complaint_id)}
    assert str(due_today.complaint_id) not in ids


async def test_cq03_start_investigation_preserves_assignee_and_records_actor(cq_case):
    complaint = await cq_case.add_complaint(assignee_id=cq_case.engineer_id)
    response = await post_action(cq_case, complaint, "start-investigation", actor=cq_case.engineer)
    updated = ok(response)
    assert (updated["status"], updated["assignee_id"], updated["closed_at"]) == (
        "investigating", str(cq_case.engineer_id), None,
    )
    entry, = [item for item in await audit_entries(cq_case, complaint) if item.action == "TRANSITION"]
    assert entry.operated_by == cq_case.engineer_id
    assert entry.changed_fields["status"] == {"before": "open", "after": "investigating"}


@pytest.mark.parametrize(("checked_at", "stage_status"), [
    ("2026-11-06T16:59:59+08:00", "pending"),
    ("2026-11-06T17:00:00+08:00", "pending"),
    ("2026-11-06T17:00:01+08:00", "overdue"),
])
async def test_cq03_stage_cutoff_and_repeated_scheduling_project_one_current_task(cq_case, checked_at, stage_status):
    complaint = await cq_case.add_complaint(status="investigating", assignee_id=cq_case.engineer_id)
    ok(await post_action(
        cq_case, complaint, "replies", stage="acknowledgement", text="已收到客户反馈并登记调查",
        recipient_customer_id=cq_case.customer_id, delivery_status="delivered",
        delivery_reference="REAL-ACK-STAGE-01", delivered_at=RECEIVED_AT,
    ))
    request = {
        "factory_timezone": "Asia/Shanghai",
        "checked_at": checked_at,
        "deadlines": {"acknowledge": "2026-11-06T12:00:00+08:00", "preliminary": INITIAL_DUE, "final": FINAL_DUE},
        "completed_stages": ["acknowledge"],
    }
    first = ok(await post_action(cq_case, complaint, "schedule-replies", **request))
    replay = ok(await post_action(cq_case, complaint, "schedule-replies", **request))
    assert first["task_id"] == replay["task_id"]
    response = ok(await cq_case.api.get(WORKBENCH, headers=cq_case.engineer, params={"as_of": checked_at}))
    tasks = [task for task in response["my_tasks"] if task["source_id"] == str(complaint.complaint_id)]
    task, = tasks
    assert (task["id"], task["owner_id"], task["stage"], task["status"]) == (
        first["task_id"], str(cq_case.engineer_id), "preliminary", stage_status,
    )
    assert datetime.fromisoformat(task["due_at"]) == datetime.fromisoformat(INITIAL_DUE)


async def record_notification(case, complaint, **changes):
    return await post_action(case, complaint, "shipment-notifications", **({
        "channel": "manual_record",
        "recipient_customer_id": case.customer_id,
        "recipient_site": SITE,
        "recipient_address": "pv42-quality@example.test",
        "notice_version": 1,
        "notice_text": "PV-42 渗漏，确认数量及批次见通知附件，请暂时隔离",
        "notified_at": RECEIVED_AT,
        "affected_quantity": 4,
        "delivery_reference": "MANUAL-NOTICE-01",
    } | changes))


async def test_cq04_confirmed_shipment_notification_retains_one_delivery_and_containment_reference(cq_case):
    complaint = await cq_case.add_complaint(impact_qty=4, batch_no=LOT, assignee_id=cq_case.engineer_id)
    shipped = await cq_case.add_shipment(quantity=6, destination=SITE)
    evidence = {"shipment_id": str(shipped.shipment_id), "status": "confirmed", "confirmed_serial_numbers": SERIALS}
    first = ok(await record_notification(cq_case, complaint, shipment_evidence=evidence, delivery_status="delivered"))
    repeat = ok(await record_notification(cq_case, complaint, shipment_evidence=evidence, delivery_status="delivered"))
    assert first["notice_id"] == repeat["notice_id"]
    notice, = (await detail(cq_case, complaint))["shipment_notices"]
    assert notice["recipient_customer_id"] == cq_case.customer_id
    assert notice["shipment_id"] == str(shipped.shipment_id)
    assert notice["affected_quantity"] == 4 and notice["containment_task_id"]
    assert (notice["delivery_status"], notice["delivery_reference"], notice["notice_version"]) == (
        "delivered", "MANUAL-NOTICE-01", 1,
    )


@pytest.mark.parametrize("shipment_state", ["pending_verification", "in_plant_only", "returned_mail", "delivery_unknown"])
async def test_cq04_unverified_shipment_or_delivery_is_not_recorded_as_confirmed(cq_case, shipment_state):
    complaint = await cq_case.add_complaint(batch_no=LOT, impact_qty=4)
    shipment_result = shipment_state in {"returned_mail", "delivery_unknown"}
    evidence = {"status": shipment_state}
    if shipment_result:
        shipped = await cq_case.add_shipment(quantity=6, destination=SITE)
        evidence = {"shipment_id": str(shipped.shipment_id), "status": "confirmed", "confirmed_serial_numbers": SERIALS}
    response = await record_notification(
        cq_case, complaint, shipment_evidence=evidence,
        delivery_status=shipment_state if shipment_result else "pending_verification",
    )
    if not shipment_result and response.status_code in REJECTED:
        record = await detail(cq_case, complaint)
        assert all(not notice.get("recipient_confirmed_at") for notice in record["shipment_notices"])
        return
    result = ok(response)
    assert result["delivery_status"] == (shipment_state if shipment_result else "pending_verification")
    assert result["recipient_confirmed_at"] is None
    assert result["requires_follow_up"] == (shipment_state != "in_plant_only")


async def test_cq05_draft_text_does_not_mark_customer_as_responded(cq_case):
    complaint = await cq_case.add_complaint(status="investigating")
    draft = ok(await update(cq_case, complaint, preliminary_response="当前仅确认 4 件，持续排查其余序列号"))
    assert draft["status"] == "investigating"
    denied = await post_action(cq_case, complaint, "mark-responded", actor=cq_case.engineer)
    persisted = await detail(cq_case, complaint)
    assert denied.status_code in REJECTED and persisted["status"] == "investigating", denied.text


async def test_cq05_preliminary_final_and_late_receipt_stay_with_their_versions(cq_case):
    complaint = await cq_case.add_complaint(status="investigating")
    preliminary = ok(await post_action(
        cq_case, complaint, "replies", stage="preliminary", version=1,
        text="已确认 4 件，隔离库存，11 月 9 日答复", delivery_status="sent",
        channel="manual_record", recipient_customer_id=cq_case.customer_id, delivery_reference="A-PRELIM-V1",
    ))
    final = ok(await post_action(
        cq_case, complaint, "replies", stage="final", version=2,
        text="分析、纠正与三件处置证据见正式报告", report_reference="A-8D-D8-V2",
        delivery_status="returned_mail", channel="manual_record",
        recipient_customer_id=cq_case.customer_id, delivery_reference="A-FINAL-V2",
    ))
    assert preliminary["reply_id"] != final["reply_id"]
    for revision, state, reference in [(1, "delivered", "A-PRELIM-V1"), (2, "delivered", "A-FINAL-V2-RETRY")]:
        reply = ok(await post_action(
            cq_case, complaint, "reply-receipts", version=revision,
            delivery_status=state, delivery_reference=reference,
        ))
        assert reply["version"] == revision
        if revision == 1:
            current = (await detail(cq_case, complaint))["reply_history"]
            assert [row["delivery_status"] for row in current if row["version"] == 2] == ["returned_mail"]
    history = (await detail(cq_case, complaint))["reply_history"]
    assert [(row["version"], row["stage"], row["delivery_status"]) for row in history] == [
        (1, "preliminary", "delivered"), (2, "final", "delivered"),
    ]
    assert history[1]["report_reference"] == "A-8D-D8-V2"


@pytest.mark.parametrize("failure", ["reply-draft", "unsettled-disposition", "unverified-correction", "waiting", "rejected", "no-response"])
async def test_cq06_missing_required_closure_evidence_preserves_investigation(cq_case, failure):
    complaint = await cq_case.add_complaint(status="responded")
    await customer_confirmation_policy(cq_case, required=True)
    await record_closure_packet(cq_case, complaint, closure_packet())
    changes = {
        "reply-draft": {"final_reply": {"version": 2, "delivery_status": "draft"}},
        "unsettled-disposition": {"disposition": {"status": "pending"}},
        "unverified-correction": {"corrective_evidence": {"status": "pending"}},
        "waiting": {"customer_confirmation": {"status": "awaiting"}},
        "rejected": {"customer_confirmation": {"status": "rejected", "reference": "A-REJECTION-02"}},
        "no-response": {"customer_confirmation": None},
    }
    response = await post_action(cq_case, complaint, "close", **closure_packet(**changes[failure]))
    persisted = await detail(cq_case, complaint)
    assert response.status_code in REJECTED and persisted["status"] == "responded", response.text
    assert persisted["closed_at"] is None


@pytest.mark.parametrize("customer_confirmation_required", [True, False])
async def test_cq06_authorized_closure_keeps_basis_and_actual_reply_version(cq_case, customer_confirmation_required):
    complaint = await cq_case.add_complaint(status="responded")
    await customer_confirmation_policy(cq_case, required=customer_confirmation_required)
    packet = closure_packet()
    if not customer_confirmation_required:
        packet["customer_confirmation"] = {"status": "not_required", "reference": "A-CONTRACT-2026-09"}
    await record_closure_packet(cq_case, complaint, packet)
    result = ok(await post_action(cq_case, complaint, "close", **packet))
    assert result["status"] == "closed" and result["closed_at"]
    recorded = [entry for entry in await audit_entries(cq_case, complaint) if entry.action == "TRANSITION"]
    closure, = recorded
    assert closure.operated_by == cq_case.manager_id
    assert closure.changed_fields["status"] == {"before": "responded", "after": "closed"}
    assert closure.changed_fields.get("closure_basis") == packet["closure_basis"]
    assert closure.changed_fields["final_reply_version"] == 2
    assert closure.changed_fields["customer_confirmation"] == packet["customer_confirmation"]


async def test_cq06_closure_payload_cannot_stand_in_for_saved_evidence(cq_case):
    complaint = await cq_case.add_complaint(status="responded")
    await customer_confirmation_policy(cq_case, required=True)
    response = await post_action(cq_case, complaint, "close", **closure_packet())
    assert response.status_code in REJECTED, response.text
    persisted = await detail(cq_case, complaint)
    assert persisted["status"] == "responded" and not persisted["closure_history"] and not persisted["reply_history"]


async def test_cq06_linked_rma_must_reconcile_before_complaint_can_close(cq_case):
    case = cq_case
    complaint = await case.add_complaint(status="responded")
    rma = await case.add_rma(complaint_id=complaint.complaint_id, status="action_pending", received_date=date(2026, 11, 12),
                             responsibility="internal", analysis_result="在同样工况复现密封泄漏")
    packet = closure_packet(disposition={"status": "completed", "references": ["EXEC-SCRAP-3"]})
    await record_closure_packet(case, complaint, packet)
    blocked = await post_action(case, complaint, "close", **packet)
    assert blocked.status_code in REJECTED, blocked.text
    closed_rma = await case.api.post(f"/api/rma-records/{rma.rma_id}/close", headers=case.manager, json={
        "received_qty": 3, "receipt_reference": "RECEIVED-3", "disposed_qty": 3,
        "disposition_reference": "EXEC-SCRAP-3", "conclusion": "实际三件已报废并核对执行单",
    })
    assert closed_rma.is_success, closed_rma.text
    closed = ok(await post_action(case, complaint, "close", **packet))
    assert closed["status"] == "closed" and closed["closure_history"][0]["disposition"] == packet["disposition"]


async def test_cq07_closed_case_reopens_for_new_serial_without_erasing_prior_closure(cq_case):
    old_close = datetime(2026, 11, 23, 9, tzinfo=UTC)
    complaint = await cq_case.add_complaint(status="closed", closed_at=old_close, impact_qty=4)
    evidence = {
        "reason": "客户补充同一批次新失效序列号",
        "new_serial_numbers": ["PV42-005"],
        "customer_evidence_ref": "A-ADDENDUM-01",
    }
    refused = await post_action(cq_case, complaint, "reopen", actor=cq_case.viewer, **evidence)
    assert refused.status_code in {403, 404}, refused.text
    assert (await detail(cq_case, complaint))["status"] == "closed"
    result = ok(await post_action(cq_case, complaint, "reopen", **evidence))
    assert result["complaint_id"] == str(complaint.complaint_id)
    assert result["status"] == "investigating"
    historical = result["previous_closures"]
    assert [datetime.fromisoformat(entry["closed_at"]) for entry in historical] == [old_close]
    assert result["additional_reported_serial_numbers"] == ["PV42-005"]


async def test_cq07_new_lot_recurrence_links_to_closed_case_once(cq_case):
    original = await cq_case.add_complaint(status="closed", closed_at=datetime(2026, 11, 23, 9, tzinfo=UTC), batch_no=LOT)
    provenance = {
        "prior_complaint_id": str(original.complaint_id), "batch_no": "PV42-P1129",
        "serial_number": "PV42-088", "customer_case_no": "A-NCR-1129",
        "received_date": "2026-11-29", "received_at": "2026-11-29T09:00:00+08:00",
        "source": {"channel": "email", "reference": "A-RECURRENCE-01"},
    }
    first = ok(await create(cq_case, **provenance))
    repeated = ok(await create(cq_case, **provenance))
    assert first["complaint_id"] == repeated["complaint_id"] != str(original.complaint_id)
    assert first["prior_complaint_id"] == str(original.complaint_id)
    assert (await detail(cq_case, original))["status"] == "closed"
    persisted = list(await cq_case.db.scalars(select(CustomerComplaint).where(
        CustomerComplaint.customer_id == UUID(cq_case.customer_id), CustomerComplaint.batch_no == "PV42-P1129",
    )))
    assert len(persisted) == 1


async def test_cq07_cancellation_captures_customer_withdrawal_reason(cq_case):
    complaint = await cq_case.add_complaint(status="investigating")
    result = ok(await post_action(
        cq_case, complaint, "cancel", reason="客户撤回重复误报", customer_evidence_ref="A-WITHDRAWAL-01",
    ))
    assert result["status"] == "cancelled"
    transition, = [entry for entry in await audit_entries(cq_case, complaint) if entry.action == "TRANSITION"]
    assert transition.changed_fields.get("reason") == "客户撤回重复误报"
    assert transition.changed_fields.get("customer_evidence_ref") == "A-WITHDRAWAL-01"


async def test_cq07_cancellation_with_received_goods_keeps_disposition_visible(cq_case):
    complaint = await cq_case.add_complaint(status="investigating", has_rma=True)
    rma = await cq_case.add_rma(complaint_id=complaint.complaint_id, received_date=date(2026, 11, 12), status="analysis")
    response = await post_action(
        cq_case, complaint, "cancel", reason="客户撤回重复误报", customer_evidence_ref="A-WITHDRAWAL-01",
    )
    persisted_rma = ok(await cq_case.api.get(f"/api/rma-records/{rma.rma_id}", headers=cq_case.viewer))
    assert persisted_rma["status"] == "analysis" and persisted_rma["complaint_id"] == str(complaint.complaint_id)
    persisted_complaint = await detail(cq_case, complaint)
    if response.is_success:
        assert persisted_complaint.get("open_disposition_ids") == [str(rma.rma_id)], persisted_complaint
    else:
        assert response.status_code in REJECTED and persisted_complaint["status"] == "investigating", response.text
