"""CQ-08–14 acceptance gates through HTTP and the persisted return record.

The nested authorization, receipt, inventory, analysis and disposition operations
describe provisional wire shapes. Routes and field names can move when the
product contract lands. The existing create, edit, start-analysis, close and
cancel operations are exercised as shipped, including their effect on stored data.
"""

import asyncio
from datetime import date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.customer_quality import RMARecord

RMAS = "/api/rma-records"
BATCH = "PV42-P1102"
SERIALS = ("PV42-0201", "PV42-0202", "PV42-0203")
RECEIVING_ADDRESS = "A 工厂客户退货隔离仓"
QUARANTINE_LOCATION = "RMA-QA-01"
RECEIVED_DATE = date(2026, 11, 5)
RECEIVED_AT = "2026-11-05T09:30:00+08:00"
REJECTED = {400, 409, 422}

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


def path_for(rma: RMARecord):
    return f"{RMAS}/{rma.rma_id}"


def require_ok(response):
    assert response.is_success, (
        f"{response.request.method} {response.request.url.path}: HTTP {response.status_code}: {response.text}"
    )


async def read_rma(case, rma):
    response = await case.api.get(path_for(rma), headers=case.viewer)
    require_ok(response)
    return response.json()


async def create(case, *, headers=None, **fields):
    return await case.api.post(
        RMAS,
        headers=headers if headers is not None else case.engineer,
        json={
            "rma_no": f"CQ-RMA-{uuid4().hex[:10]}",
            "customer_id": case.customer_id,
            "product_line_code": case.product_line_code,
            "product_id": case.part_no,
            "product_revision": "B",
            "batch_no": BATCH,
            "return_qty": 3,
            "requested_qty": 3,
            "defect_type": "客户进货检验发现渗漏",
        } | fields,
    )


async def authorize(case, rma, **fields):
    response = await case.api.post(
        f"{path_for(rma)}/authorizations",
        headers=case.manager,
        json={
            "method": "physical_return",
            "reason": "分析客户反馈的 PV-42 B 版渗漏",
            "authorized_qty": 3,
            "serial_numbers": list(SERIALS),
            "receiving_address": RECEIVING_ADDRESS,
            "valid_from": "2026-11-02",
            "valid_until": "2026-11-15",
        } | fields,
    )
    require_ok(response)


async def post_receipt(case, rma, reference, serials, **fields):
    return await case.api.post(
        f"{path_for(rma)}/receipts",
        headers=case.warehouse | {"Idempotency-Key": reference},
        json={
            "receipt_reference": reference,
            "tracking_number": f"TRACK-{reference}",
            "received_at": RECEIVED_AT,
            "quantity": len(serials),
            "serial_numbers": list(serials),
            "receiving_address": RECEIVING_ADDRESS,
            "warehouse_location": QUARANTINE_LOCATION,
        } | fields,
    )


async def receive(case, rma, reference, serials, **fields):
    require_ok(await post_receipt(case, rma, reference, serials, **fields))


async def legacy_received_rma(case, **fields):
    """Stored pre-ledger single-piece receipt, with an explicit date and serial."""
    return await case.add_rma(**({
        "received_date": RECEIVED_DATE,
        "batch_no": BATCH,
        "serial_number": SERIALS[0],
        "return_qty": 1,
        "tracking_number": "LEGACY-RMA-01",
    } | fields))


async def record_analysis(case, rma, **fields):
    response = await case.api.post(
        f"{path_for(rma)}/analysis", headers=case.engineer,
        json={
            "observed_symptom": "客户报告渗漏", "serial_numbers": [SERIALS[0]],
            "condition": "0.5 MPa，保压 10 分钟", "method": "保压测漏",
            "raw_values": ["5 mL/min"], "outcome": "reproduced", "follow_up": "分析密封圈尺寸",
            "evidence_reference": "LAB-PV42-A1",
        } | fields,
    )
    require_ok(response)
    return response.json()


async def record_responsibility(case, rma, responsibility, evidence, **fields):
    response = await case.api.post(
        f"{path_for(rma)}/responsibility-decisions", headers=case.manager,
        json={
            "responsibility": responsibility, "serial_numbers": [SERIALS[0]],
            "evidence": evidence, "evidence_reference": "QA-EVIDENCE-901",
            "follow_up_owner_id": str(case.engineer_id),
        } | fields,
    )
    require_ok(response)
    return response.json()


async def approve_disposition(case, rma, reference, method, serials):
    response = await case.api.post(
        f"{path_for(rma)}/disposition-approvals", headers=case.manager,
        json={"decision_reference": reference, "method": method, "serial_numbers": list(serials), "quantity": len(serials)},
    )
    require_ok(response)


async def execute_disposition(case, rma, reference, method, serials, execution, **fields):
    return await case.api.post(
        f"{path_for(rma)}/dispositions", headers=case.warehouse | {"Idempotency-Key": execution},
        json={
            "decision_reference": reference, "method": method,
            "serial_numbers": list(serials), "quantity": len(serials),
            "execution_reference": execution, "executed_at": RECEIVED_AT,
        } | fields,
    )


async def transition_events(case, rma):
    return list(await case.db.scalars(select(AuditLog).where(
        AuditLog.table_name == "rma_records",
        AuditLog.record_id == rma.rma_id,
        AuditLog.action == "TRANSITION",
    )))


@pytest.mark.parametrize("source", ["complaint", "standalone", "samples_only", "documents_only"])
async def test_cq08_authorization_records_source_and_scope_without_receiving_goods(cq_case, source):
    complaint = await cq_case.add_complaint(batch_no=BATCH) if source == "complaint" else None
    quantity = {"documents_only": 0, "samples_only": 1}.get(source, 3)
    method = source if source in {"samples_only", "documents_only"} else "physical_return"
    authorization = {
        "method": method,
        "reason": "客户同意按约提供样件或发生证据",
        "authorized_qty": quantity,
        "serial_numbers": list(SERIALS[:quantity]),
        "receiving_address": RECEIVING_ADDRESS,
        "valid_until": "2026-11-15",
    }
    response = await create(
        cq_case,
        headers=cq_case.manager,
        complaint_id=str(complaint.complaint_id) if complaint else None,
        authorization=authorization,
    )
    require_ok(response)
    result = response.json()
    assert result["customer_id"] == cq_case.customer_id
    assert result["product_id"] == cq_case.part_no
    assert result["product_revision"] == "B"
    assert result["complaint_id"] == (str(complaint.complaint_id) if complaint else None)
    assert result["requested_qty"] == 3
    assert result["received_qty"] == 0 and result["received_date"] is None
    assert {key: result["authorization"][key] for key in authorization} == authorization


async def test_cq08_incomplete_authorization_keeps_a_return_request_for_review(cq_case):
    response = await create(cq_case, batch_no=None, serial_number=None, authorization=None)
    require_ok(response)
    result = response.json()
    assert result["requested_qty"] == 3
    assert result["received_qty"] == 0
    assert result["authorization_state"] == "pending_review"
    assert result["authorization"] is None


@pytest.mark.parametrize(("change", "expected_exception"), [
    ({"received_at": "2026-11-16T09:30:00+08:00"}, "authorization_expired"),
    ({"receiving_address": "未经确认的其他仓库地址"}, "address_mismatch"),
    ({"serial_numbers": ["OTHER-0001"]}, "out_of_scope"),
])
async def test_cq08_out_of_authorization_arrival_is_recorded_and_quarantined(cq_case, change, expected_exception):
    rma = await cq_case.add_rma(received_date=None)
    await authorize(cq_case, rma)
    await receive(cq_case, rma, "R-EXCEPTION", SERIALS[:1], **change)
    detail = await read_rma(cq_case, rma)
    assert detail["received_qty"] == 1
    assert detail["accepted_received_qty"] == 0
    assert detail["inventory"]["quarantined_qty"] == 1
    assert detail["inventory"]["available_qty"] == 0
    saved, = detail["receipts"]
    assert saved["exception_reason"] == expected_exception


async def test_cq09_partial_receipts_preserve_identity_warehouse_actor_and_time(cq_case):
    rma = await cq_case.add_rma(return_qty=3, received_date=None)
    await authorize(cq_case, rma)
    before = await read_rma(cq_case, rma)
    assert before["authorization"]["authorized_qty"] == 3
    assert before["received_qty"] == 0

    await receive(cq_case, rma, "RCPT-01", SERIALS[:2])
    partial = await read_rma(cq_case, rma)
    assert partial["received_qty"] == partial["accepted_received_qty"] == 2

    next_day = "2026-11-06T12:15:00+08:00"
    await receive(cq_case, rma, "RCPT-02", SERIALS[2:], received_at=next_day)
    completed = await read_rma(cq_case, rma)
    assert completed["received_qty"] == completed["accepted_received_qty"] == 3
    assert completed["authorization"]["authorized_qty"] == 3
    by_reference = {receipt["receipt_reference"]: receipt for receipt in completed["receipts"]}
    assert set(by_reference) == {"RCPT-01", "RCPT-02"}
    for reference, serials, received_at in (
        ("RCPT-01", SERIALS[:2], RECEIVED_AT),
        ("RCPT-02", SERIALS[2:], next_day),
    ):
        receipt = by_reference[reference]
        assert receipt["quantity"] == len(serials)
        assert receipt["serial_numbers"] == list(serials)
        assert receipt["tracking_number"] == f"TRACK-{reference}"
        assert receipt["received_by"] == str(cq_case.warehouse_id)
        assert datetime.fromisoformat(receipt["received_at"]) == datetime.fromisoformat(received_at)


@pytest.mark.parametrize("repeat", ["same_receipt", "different_scan"])
async def test_cq09_receiver_retry_does_not_add_the_same_physical_units(cq_case, repeat):
    rma = await cq_case.add_rma(received_date=None)
    await authorize(cq_case, rma)
    await receive(cq_case, rma, "RCPT-01", SERIALS[:2])
    reference = "RCPT-01" if repeat == "same_receipt" else "RCPT-02"
    response = await post_receipt(cq_case, rma, reference, SERIALS[:2])
    assert response.is_success or response.status_code in REJECTED, response.text
    detail = await read_rma(cq_case, rma)
    assert detail["received_qty"] == detail["accepted_received_qty"] == 2
    assert sorted(unit["serial_number"] for unit in detail["units"]) == list(SERIALS[:2])
    if repeat == "same_receipt":
        assert len(detail["receipts"]) == 1


@pytest.mark.parametrize("arrival", ["excess", "wrong_item", "damaged_package"])
async def test_cq09_unmatched_and_damaged_items_remain_physical_but_unavailable(cq_case, arrival):
    rma = await cq_case.add_rma(received_date=None)
    await authorize(cq_case, rma)
    serials = {
        "excess": (*SERIALS, "PV42-0204"),
        "wrong_item": ("OTHER-0001",),
        "damaged_package": (SERIALS[0],),
    }[arrival]
    await receive(cq_case, rma, "RCPT-ABNORMAL", serials, package_damaged=arrival == "damaged_package")
    detail = await read_rma(cq_case, rma)
    assert detail["received_qty"] == len(serials)
    assert detail["accepted_received_qty"] <= 3
    if arrival == "wrong_item":
        assert detail["accepted_received_qty"] == 0
    if arrival == "excess":
        assert detail["accepted_received_qty"] == 3
    assert detail["inventory"]["available_qty"] == 0
    assert detail["inventory"]["quarantined_qty"] == len(serials)
    last = next(unit for unit in detail["units"] if unit["serial_number"] == serials[-1])
    assert last["exception_status"] == "pending_review"


async def test_cq09_tracking_number_does_not_create_a_receipt(cq_case):
    rma = await cq_case.add_rma(received_date=None, return_qty=3)
    response = await cq_case.api.put(
        path_for(rma), headers=cq_case.engineer, json={"tracking_number": "IN-TRANSIT-PV42-001"},
    )
    require_ok(response)
    saved = await read_rma(cq_case, rma)
    assert saved["tracking_number"] == "IN-TRANSIT-PV42-001"
    assert saved["received_date"] is None
    assert saved["received_qty"] == 0 and saved["receipts"] == []


async def test_cq09_only_scoped_warehouse_receipt_can_create_physical_inventory(cq_case):
    unverified = await create(cq_case, received_date=RECEIVED_DATE.isoformat(), serial_number=SERIALS[0])
    assert unverified.status_code in REJECTED, unverified.text
    rma = await cq_case.add_rma(received_date=None)
    edited = await cq_case.api.put(
        path_for(rma), headers=cq_case.manager,
        json={"received_date": RECEIVED_DATE.isoformat(), "serial_number": SERIALS[0]},
    )
    assert edited.status_code in REJECTED, edited.text
    denied = await cq_case.api.post(f"{path_for(rma)}/receipts", headers=cq_case.engineer, json={
        "receipt_reference": "R-UNAUTHORIZED", "tracking_number": "T-UNAUTHORIZED", "received_at": RECEIVED_AT,
        "quantity": 1, "serial_numbers": [SERIALS[0]], "warehouse_location": QUARANTINE_LOCATION,
    })
    assert denied.status_code == 403, denied.text
    detail = await read_rma(cq_case, rma)
    assert detail["received_qty"] == 0 and detail["receipts"] == []


async def test_cq10_manual_quarantine_and_lab_handover_preserve_same_serial(cq_case):
    rma = await legacy_received_rma(cq_case)
    isolation = await cq_case.api.post(
        f"{path_for(rma)}/quarantine",
        headers=cq_case.warehouse,
        json={
            "serial_numbers": [SERIALS[0]], "location": QUARANTINE_LOCATION,
            "label": "HOLD-PV42-901", "execution_mode": "manual",
            "executed_at": RECEIVED_AT, "execution_reference": "WH-HOLD-901",
        },
    )
    require_ok(isolation)
    isolated = await read_rma(cq_case, rma)
    unit, = isolated["units"]
    assert unit["location"] == QUARANTINE_LOCATION
    assert unit["quarantine_label"] == "HOLD-PV42-901"
    assert unit["warehouse_custodian_id"] == str(cq_case.warehouse_id)
    assert isolated["inventory"]["quarantined_qty"] == 1
    handed_over = await cq_case.api.post(
        f"{path_for(rma)}/lab-transfers",
        headers=cq_case.warehouse,
        json={
            "serial_numbers": [SERIALS[0]], "destination": "质量分析实验室",
            "reference": "LAB-HANDOVER-901", "handed_over_at": "2026-11-05T10:05:00+08:00",
        },
    )
    require_ok(handed_over)
    detail = await read_rma(cq_case, rma)
    assert detail["inventory"]["available_qty"] == 0
    unit, = detail["units"]
    assert unit["serial_number"] == SERIALS[0]
    transfer, = detail["lab_transfers"]
    assert transfer["serial_numbers"] == [SERIALS[0]]
    assert transfer["reference"] == "LAB-HANDOVER-901"


@pytest.mark.parametrize("acknowledgement", ["pending", "failed", "timed_out", "unknown_source", "old_duplicate", "confirmed"])
async def test_cq10_only_matching_inventory_acknowledgement_confirms_isolation(cq_case, acknowledgement):
    rma = await legacy_received_rma(cq_case)
    reference = "ERP-HOLD-901"
    requested = await cq_case.api.post(
        f"{path_for(rma)}/quarantine",
        headers=cq_case.warehouse,
        json={
            "serial_numbers": [SERIALS[0]], "location": QUARANTINE_LOCATION,
            "label": "HOLD-PV42-901", "execution_mode": "integrated", "execution_reference": reference,
            "requested_at": RECEIVED_AT,
        },
    )
    require_ok(requested)
    ack_route = f"{path_for(rma)}/inventory-acknowledgements"
    if acknowledgement != "pending":
        receipt = {
            "acknowledgement_id": "ACK-901",
            "execution_reference": "UNKNOWN-REFERENCE" if acknowledgement == "unknown_source" else reference,
            "status": "succeeded" if acknowledgement in {"confirmed", "unknown_source", "old_duplicate"} else acknowledgement,
            "recorded_at": (
                "2026-11-04T09:30:00+08:00" if acknowledgement == "old_duplicate" else "2026-11-05T09:45:00+08:00"
            ),
        }
        response = await cq_case.api.post(ack_route, headers=cq_case.warehouse, json=receipt)
        if acknowledgement == "confirmed":
            require_ok(response)
        else:
            assert response.is_success or response.status_code in REJECTED, response.text
        if acknowledgement == "old_duplicate":
            retry = await cq_case.api.post(ack_route, headers=cq_case.warehouse, json=receipt)
            assert retry.is_success or retry.status_code in REJECTED, retry.text
    state = (await read_rma(cq_case, rma))["inventory"]
    assert state["available_qty"] == 0
    assert state["quarantined_qty"] + state["pending_confirmation_qty"] == 1
    assert state["pending_confirmation"] is (acknowledgement != "confirmed")
    if acknowledgement == "confirmed":
        assert (state["quarantined_qty"], state["pending_confirmation_qty"]) == (1, 0)


@pytest.mark.parametrize(("outcome", "samples", "condition", "values", "follow_up"), [
    ("reproduced", [SERIALS[0]], "0.5 MPa，25 °C，保压 10 分钟", ["5 mL/min"], "核对失效件密封圈尺寸"),
    ("no_fault_found", [SERIALS[0]], "0.5 MPa，25 °C，保压 10 分钟", ["0 mL/min"], "请客户补充现场压力和温度"),
    ("insufficient_data", [], "缺少待分析样件", [], "请客户确认退回实物和序列号"),
    ("insufficient_data", [SERIALS[0]], "尚未取得约定工况", [], "补采工况后安排复测"),
])
async def test_cq11_analysis_distinguishes_measurements_missing_data_and_ntf(
    cq_case, outcome, samples, condition, values, follow_up,
):
    rma = await legacy_received_rma(cq_case, status="analysis", responsibility="unknown")
    payload = {
        "observed_symptom": "客户进货检验发现泵体渗漏",
        "serial_numbers": samples,
        "condition": condition,
        "method": "按双方约定进行保压测漏",
        "raw_values": values,
        "outcome": outcome,
        "follow_up": follow_up,
        "evidence_reference": "LAB-PV42-A1",
    }
    await record_analysis(cq_case, rma, **payload)
    detail = await read_rma(cq_case, rma)
    record, = detail["analysis_records"]
    assert {key: record[key] for key in payload} == payload
    assert record["analyst_id"] == str(cq_case.engineer_id)
    if outcome != "reproduced":
        assert detail["responsibility"] in {None, "unknown"}


async def test_cq11_analysis_transmission_is_tied_to_the_formal_report_version(cq_case):
    rma = await legacy_received_rma(cq_case, status="analysis")
    report = await record_analysis(cq_case, rma)
    for audience, reference in [("customer", "CUSTOMER-ACK-01"), ("internal", "INTERNAL-ACK-01")]:
        # Record previously exchanged correspondence, without delivering a test message.
        delivered = await cq_case.api.post(
            f"{path_for(rma)}/analysis/{report['analysis_id']}/deliveries", headers=cq_case.manager,
            json={
                "audience": audience, "version": report["version"],
                "mode": "reference_only", "delivered_at": RECEIVED_AT, "receipt_reference": reference,
            },
        )
        require_ok(delivered)
    record, = (await read_rma(cq_case, rma))["analysis_records"]
    assert {(row["audience"], row["receipt_reference"], row["version"]) for row in record["deliveries"]} == {
        ("customer", "CUSTOMER-ACK-01", report["version"]),
        ("internal", "INTERNAL-ACK-01", report["version"]),
    }


@pytest.mark.parametrize(("responsibility", "evidence"), [
    ("internal", "装配现场扭矩记录与失效件序列号吻合"),
    ("supplier", "来料批次和独立尺寸复测确认密封圈超差"),
    ("transport", "签收验货、运输冲击记录和包装破损的时间对上"),
    ("customer_misuse", "对比客户实际工况数据与有效的使用限值"),
])
async def test_cq12_authorized_responsibility_decision_preserves_approval_and_evidence(cq_case, responsibility, evidence):
    rma = await legacy_received_rma(cq_case, status="analysis", responsibility="unknown")
    await record_responsibility(cq_case, rma, responsibility, evidence)
    detail = await read_rma(cq_case, rma)
    assert detail["responsibility"] == responsibility
    recorded, = detail["responsibility_decisions"]
    assert recorded["evidence"] == evidence
    assert recorded["serial_numbers"] == [SERIALS[0]]
    assert recorded["approved_by"] == str(cq_case.manager_id)
    assert recorded["follow_up_owner_id"] == str(cq_case.engineer_id)


async def test_cq12_responsibility_correction_links_prior_evidence_and_follow_up(cq_case):
    rma = await legacy_received_rma(cq_case, status="analysis", responsibility="unknown")
    analysis = await record_analysis(cq_case, rma)
    first = await record_responsibility(cq_case, rma, "transport", "收货时外箱破损", analysis_id=analysis["analysis_id"])
    corrected = await record_responsibility(
        cq_case, rma, "internal", "复查装箱前检漏留档，已可证明出厂时不合格",
        analysis_id=analysis["analysis_id"], supersedes_decision_id=first["decision_id"],
        evidence_reference="QA-EVIDENCE-902", follow_up_reference="CQ-TASK-PV42-01",
    )
    detail = await read_rma(cq_case, rma)
    assert detail["responsibility"] == "internal"
    by_id = {row["decision_id"]: row for row in detail["responsibility_decisions"]}
    assert by_id[first["decision_id"]]["responsibility"] == "transport"
    current = by_id[corrected["decision_id"]]
    assert current["supersedes_decision_id"] == first["decision_id"]
    assert current["evidence_reference"] == "QA-EVIDENCE-902"
    assert current["approved_by"] == str(cq_case.manager_id)
    assert current["follow_up_reference"] == "CQ-TASK-PV42-01"


@pytest.mark.parametrize(("actor", "description"), [
    ("engineer", "客诉原文提到某供应商"),
    ("manager", "在测试条件内未发现故障，未取得批次追溯"),
    ("manager", "只有物流标签，无来料和制造证据"),
])
async def test_cq12_direct_edit_cannot_assign_supplier_without_formal_evidence(cq_case, actor, description):
    rma = await legacy_received_rma(cq_case, status="analysis", responsibility="unknown")
    response = await cq_case.api.put(
        path_for(rma), headers=getattr(cq_case, actor),
        json={"responsibility": "supplier", "analysis_result": description},
    )
    detail = await read_rma(cq_case, rma)
    assert detail["responsibility"] == "unknown", f"HTTP {response.status_code}: {response.text}"
    assert detail["assignee_id"] == str(cq_case.engineer_id)


@pytest.mark.parametrize("authorization", ["absent", "wrong_serial", "over_quantity"])
async def test_cq13_disposition_cannot_execute_beyond_its_approved_units(cq_case, authorization):
    rma = await legacy_received_rma(cq_case, status="action_pending")
    reference = "DISP-PV42-901"
    if authorization != "absent":
        await approve_disposition(cq_case, rma, reference, "scrap", SERIALS[:1])
    serials = ("OTHER-0001",) if authorization == "wrong_serial" else SERIALS[:1]
    response = await execute_disposition(
        cq_case, rma, reference, "scrap", serials, "WH-SCRAP-901", quantity=2 if authorization == "over_quantity" else 1,
    )
    assert response.status_code in REJECTED, response.text
    saved = await read_rma(cq_case, rma)
    assert saved["disposed_qty"] == 0
    assert saved["inventory"]["quarantined_qty"] == 1


async def test_cq13_executed_scrap_retention_and_compensation_are_reconciled_separately(cq_case):
    rma = await cq_case.add_rma(received_date=None, return_qty=3, status="action_pending")
    await authorize(cq_case, rma)
    await receive(cq_case, rma, "RCPT-01", SERIALS)
    for method, serials, reference, execution in (
        ("scrap", SERIALS[:2], "SCRAP-01", "WH-SCRAP-901"),
        ("retain_sample", SERIALS[2:], "RETAIN-01", "LAB-RETENTION-901"),
    ):
        await approve_disposition(cq_case, rma, reference, method, serials)
        retained = {"location": "LAB-SAMPLE-01", "custodian_id": str(cq_case.warehouse_id)} if method == "retain_sample" else {}
        first = await execute_disposition(cq_case, rma, reference, method, serials, execution, **retained)
        require_ok(first)
        retry = await execute_disposition(cq_case, rma, reference, method, serials, execution, **retained)
        assert retry.is_success or retry.status_code in REJECTED, retry.text
    compensation = await cq_case.api.post(
        f"{path_for(rma)}/compensation-records", headers=cq_case.manager,
        json={"quantity": 1, "decision_reference": "FIN-APPROVAL-901", "execution_reference": "CREDIT-901"},
    )
    require_ok(compensation)
    detail = await read_rma(cq_case, rma)
    assert (detail["received_qty"], detail["disposed_qty"], detail["compensated_qty"]) == (3, 3, 1)
    assert detail["inventory"]["quarantined_qty"] == 0 and detail["inventory"]["available_qty"] == 0
    by_method = {item["method"]: item for item in detail["dispositions"]}
    assert len(detail["dispositions"]) == 2
    assert {kind: value["quantity"] for kind, value in by_method.items()} == {"scrap": 2, "retain_sample": 1}
    assert by_method["retain_sample"]["location"] == "LAB-SAMPLE-01"
    assert by_method["retain_sample"]["executed_by"] == str(cq_case.warehouse_id)


@pytest.mark.parametrize("method", ["return_to_customer", "rework", "replace"])
async def test_cq13_optional_disposition_proof_is_distinct_from_approval(cq_case, method):
    rma = await legacy_received_rma(cq_case, status="action_pending")
    await approve_disposition(cq_case, rma, "DISP-ALTERNATIVE-01", method, SERIALS[:1])
    pending = await read_rma(cq_case, rma)
    assert pending["disposed_qty"] == 0
    assert pending["inventory"]["available_qty"] == 0
    applied = await execute_disposition(cq_case, rma, "DISP-ALTERNATIVE-01", method, SERIALS[:1], "WH-EXEC-01")
    require_ok(applied)
    saved = await read_rma(cq_case, rma)
    assert saved["disposed_qty"] == 1
    item, = saved["dispositions"]
    assert (item["method"], item["decision_reference"], item["execution_reference"], item["serial_numbers"]) == (
        method, "DISP-ALTERNATIVE-01", "WH-EXEC-01", [SERIALS[0]],
    )


@pytest.mark.parametrize("physical_state", ["in_transit", "awaiting_analysis", "awaiting_disposition", "reply_only"])
async def test_cq14_manager_cannot_close_with_incomplete_physical_handling(cq_case, physical_state):
    complaint = None
    if physical_state == "reply_only":
        complaint = await cq_case.add_complaint(status="responded", preliminary_response="客户已收到最终答复")
    rma = await cq_case.add_rma(
        status="action_pending",
        complaint_id=complaint.complaint_id if complaint else None,
        tracking_number="TRACK-PV42-001",
        received_date=None if physical_state == "in_transit" else RECEIVED_DATE,
        analysis_result="保压试验复现渗漏" if physical_state == "awaiting_disposition" else None,
        responsibility="internal" if physical_state == "awaiting_disposition" else "unknown",
    )
    response = await cq_case.api.post(f"{path_for(rma)}/close", headers=cq_case.manager)
    await cq_case.db.refresh(rma)
    actual = (response.status_code, rma.status, rma.closed_at, len(await transition_events(cq_case, rma)))
    assert response.status_code in REJECTED and actual[1:] == ("action_pending", None, 0), actual


MANUAL_CLOSURE_EVIDENCE = {
    "received_qty": 2,
    "receipt_reference": "WH-RECEIPT-901",
    "disposed_qty": 2,
    "disposition_reference": "WH-SCRAP-901",
    "conclusion": "完成分析与内部归责，两件实收失效件已报废",
}


@pytest.mark.parametrize(("record_fields", "evidence_fields"), [
    ({"received_date": None}, {}),
    ({"received_date": date.max}, {}),
    ({"analysis_result": "   "}, {}),
    ({"responsibility": "unknown"}, {}),
    ({}, {"receipt_reference": "   "}),
    ({}, {"disposition_reference": "   "}),
    ({}, {"disposed_qty": 1}),
    ({}, {"disposed_qty": 3}),
])
async def test_cq14_closure_rejects_unsubstantiated_or_unreconciled_evidence(cq_case, record_fields, evidence_fields):
    rma = await cq_case.add_rma(**({
        "status": "action_pending", "received_date": RECEIVED_DATE,
        "analysis_result": "保压试验复现渗漏", "responsibility": "internal",
        "corrective_action": "已提交报废申请", "attachments": [{"file_name": "analysis.pdf"}],
    } | record_fields))
    response = await cq_case.api.post(
        f"{path_for(rma)}/close", headers=cq_case.manager, json=MANUAL_CLOSURE_EVIDENCE | evidence_fields,
    )
    await cq_case.db.refresh(rma)
    assert response.status_code in REJECTED, response.text
    assert (rma.status, rma.closed_at) == ("action_pending", None)
    assert await transition_events(cq_case, rma) == []


async def test_cq14_manager_closes_with_reconciled_manual_evidence(cq_case):
    rma = await cq_case.add_rma(
        status="action_pending", received_date=RECEIVED_DATE, return_qty=3,
        analysis_result="保压试验复现渗漏", responsibility="internal",
    )
    close_path = f"{path_for(rma)}/close"
    closed = await cq_case.api.post(close_path, headers=cq_case.manager, json=MANUAL_CLOSURE_EVIDENCE)
    require_ok(closed)
    assert closed.json()["status"] == "closed"
    retry = await cq_case.api.post(close_path, headers=cq_case.manager, json=MANUAL_CLOSURE_EVIDENCE)
    assert retry.status_code in REJECTED, retry.text

    await cq_case.db.refresh(rma)
    assert (rma.status, rma.return_qty) == ("closed", 3)
    assert rma.closed_at is not None
    event, = await transition_events(cq_case, rma)
    assert event.operated_by == cq_case.manager_id
    assert event.changed_fields["closure"] == MANUAL_CLOSURE_EVIDENCE | {
        "received_date": RECEIVED_DATE.isoformat(),
        "analysis_result": rma.analysis_result,
        "responsibility": rma.responsibility,
    }


async def test_cq14_concurrent_approvals_keep_one_closure(cq_committed_case):
    case = cq_committed_case
    rma = await case.add_rma(
        status="action_pending", received_date=RECEIVED_DATE,
        analysis_result="保压试验复现渗漏", responsibility="internal",
    )
    await case.db.commit()
    close_path = f"{path_for(rma)}/close"
    responses = await asyncio.gather(
        case.api.post(close_path, headers=case.manager, json=MANUAL_CLOSURE_EVIDENCE),
        case.api.post(close_path, headers=case.second_manager, json=MANUAL_CLOSURE_EVIDENCE),
    )
    assert sum(response.is_success for response in responses) == 1
    assert all(response.is_success or response.status_code in REJECTED for response in responses)
    await case.db.refresh(rma)
    assert rma.status == "closed"
    event, = await transition_events(case, rma)
    assert event.changed_fields["closure"]["conclusion"] == MANUAL_CLOSURE_EVIDENCE["conclusion"]


async def test_cq14_outstanding_physical_return_cannot_cancel_and_lose_the_disposition(cq_case):
    rma = await legacy_received_rma(cq_case, status="analysis")
    response = await cq_case.api.post(
        f"{path_for(rma)}/cancel", headers=cq_case.manager,
        json={"reason": "客户撤回退货申请", "customer_evidence_ref": "CUSTOMER-WITHDRAWAL-901"},
    )
    await cq_case.db.refresh(rma)
    assert response.status_code in REJECTED and rma.status == "analysis", f"HTTP {response.status_code}: {response.text}"
    assert (rma.received_date, rma.serial_number, rma.return_qty) == (RECEIVED_DATE, SERIALS[0], 1)


async def test_cq14_manager_closes_after_inspection_responsibility_and_disposition(cq_case):
    rma = await legacy_received_rma(cq_case, status="analysis", responsibility="unknown")
    analysis = await record_analysis(cq_case, rma)
    await record_responsibility(cq_case, rma, "internal", "装配记录确认密封接触面损伤", analysis_id=analysis["analysis_id"])
    mark_action = await cq_case.api.post(f"{path_for(rma)}/mark-action-pending", headers=cq_case.engineer)
    require_ok(mark_action)
    await approve_disposition(cq_case, rma, "DISP-CLOSE-01", "scrap", SERIALS[:1])
    require_ok(await execute_disposition(cq_case, rma, "DISP-CLOSE-01", "scrap", SERIALS[:1], "WH-CLOSE-01"))
    conclusion = "已完成保压分析与内部归责，退回的失效件已报废"
    closed = await cq_case.api.post(
        f"{path_for(rma)}/close", headers=cq_case.manager, json={"conclusion": conclusion},
    )
    require_ok(closed)
    detail = await read_rma(cq_case, rma)
    assert detail["status"] == "closed" and detail["closed_at"] is not None
    assert (detail["received_qty"], detail["disposed_qty"], detail["responsibility"]) == (1, 1, "internal")
    assert detail["closure"]["conclusion"] == conclusion
    assert detail["closure"]["approved_by"] == str(cq_case.manager_id)


async def test_cq14_approved_cancellation_without_receipt_retains_customer_and_logistics_evidence(cq_case):
    rma = await cq_case.add_rma(status="open", received_date=None)
    response = await cq_case.api.post(
        f"{path_for(rma)}/cancel", headers=cq_case.manager,
        json={
            "reason": "客户同意仅提供资料，物流未收件",
            "customer_evidence_ref": "CUSTOMER-WITHDRAWAL-901", "logistics_evidence_ref": "CARRIER-NO-COLLECTION-901",
        },
    )
    require_ok(response)
    detail = await read_rma(cq_case, rma)
    assert detail["status"] == "cancelled" and detail["received_date"] is None
    event, = await transition_events(cq_case, rma)
    assert event.operated_by == cq_case.manager_id
    assert "CUSTOMER-WITHDRAWAL-901" in str(event.changed_fields)
    assert "CARRIER-NO-COLLECTION-901" in str(event.changed_fields)


@pytest.mark.parametrize("actor", ["viewer", "engineer", "warehouse"])
async def test_cq14_actual_close_endpoint_requires_quality_approval(cq_case, actor):
    rma = await legacy_received_rma(cq_case, status="action_pending")
    response = await cq_case.api.post(f"{path_for(rma)}/close", headers=getattr(cq_case, actor))
    assert response.status_code == 403, response.text
    detail = await read_rma(cq_case, rma)
    assert detail["status"] == "action_pending" and detail["closed_at"] is None
    assert await transition_events(cq_case, rma) == []


async def test_cq14_differs_from_simple_status_edit_and_retains_audit(cq_case):
    rma = await cq_case.add_rma(status="action_pending", received_date=None)
    response = await cq_case.api.put(path_for(rma), headers=cq_case.manager, json={"status": "closed"})
    assert response.status_code in REJECTED, response.text
    detail = await read_rma(cq_case, rma)
    assert detail["status"] == "action_pending" and detail["closed_at"] is None
    assert await transition_events(cq_case, rma) == []
