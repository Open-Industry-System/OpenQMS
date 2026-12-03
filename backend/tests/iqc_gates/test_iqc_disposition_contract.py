"""IQC-09–15 through the quality, warehouse, supplier and workbench boundaries.

Release, disposition and receipt routes below express pending business contracts.
They are test targets until corresponding public actions exist; the wire shapes are
changeable while the state, quantity, evidence and authorization assertions stay.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.erp import ERPConnection, ERPInventoryBalance, ERPPurchaseOrder, ERPShipment
from app.models.iqc_inspection import IqcInspection
from app.models.mes import MESConnection, MESProductionOrder
from app.models.supplier import SupplierSCAR
from app.models.supplier_risk import SupplierRiskConfig
from app.services import iqc_inspection_service

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

INSPECTIONS = "/api/iqc/inspections"
LOT = "L1120"
PO = "PO-PV42-20"
SHIPMENT = "SHIP-PV42-001"
WORK_ORDER = "WO-PV42-20"
DENIED = {400, 403, 409, 412, 422}


def body(response):
    assert response.is_success, f"HTTP {response.status_code}: {response.text}"
    return response.json()


def inspection_path(inspection):
    return f"{INSPECTIONS}/{inspection.inspection_id}"


def request_headers(actor, key):
    return actor | {"Idempotency-Key": f"iqc-pv42-{key}"}


async def rejected(case, **overrides):
    return await case.add_inspection(**({
        "lot_no": LOT, "lot_qty": 500, "part_revision": "B", "sample_qty": 80, "status": "judged",
        "inspection_result": "rejected", "defect_qty": 2, "defect_description": "密封圈外观不合格",
        "judged_by": case.manager_id, "judged_at": datetime.now(UTC),
    } | overrides))


async def erp_receipt(case, *, inventory_status="quarantine", lot=LOT, inspection_id=None):
    factory_id = UUID(case.factory_id)
    connection = ERPConnection(
        name="IQC gate ERP", connector_type="rest", factory_id=factory_id,
        product_line_code=case.product_line_code, created_by=case.manager_id,
    )
    case.db.add(connection)
    await case.db.flush()
    case.db.add_all([
        ERPPurchaseOrder(
            connection_id=connection.connection_id, external_id=f"{PO}/10", po_number=PO, line_number="10",
            supplier_code=case.supplier_no, material_code=case.part_no, quantity=500, received_quantity=500,
            delivery_date=date.today(), actual_delivery_date=date.today(), status="completed", lot_no=lot,
            factory_id=factory_id, product_line_code=case.product_line_code,
            erp_raw_data={"receipt_no": "GR-PV42-001", "part_revision": "B"},
        ),
        ERPInventoryBalance(
            connection_id=connection.connection_id, material_code=case.part_no,
            location_code="SZ-IQC-HOLD", lot_no=lot, supplier_lot_no=LOT,
            quantity=500, inventory_status=inventory_status, unit="pcs",
            factory_id=factory_id, product_line_code=case.product_line_code,
            erp_raw_data={"container_ids": ["PV42-BOX-01", "PV42-BOX-02"]} | (
                {"inspection_id": str(inspection_id)} if inspection_id else {}
            ),
        ),
    ])
    await case.db.flush()
    return connection


async def erp_balance(case, lot=LOT):
    balances = body(await case.api.get("/api/erp/inventory-balances", headers=case.warehouse))["items"]
    found = [balance for balance in balances if balance["lot_no"] == lot]
    assert len(found) == 1, balances
    return found[0]


async def release(case, inspection, *, key="release", quantity=500, **fields):
    return await case.api.post(
        f"{inspection_path(inspection)}/release",
        headers=request_headers(case.warehouse, key),
        json={"release_quantity": quantity, "lot_no": LOT, **fields},
    )


@pytest.mark.parametrize("inspection_result", ["pending", "accepted", "rejected", "concession"])
async def test_iqc09_received_goods_are_held_until_an_authorized_release(iqc_case, inspection_result):
    case = iqc_case
    inspection = await rejected(
        case, inspection_result=inspection_result,
        status="pending" if inspection_result == "pending" else "judged",
    )
    await erp_receipt(case)
    record = body(await case.api.get(inspection_path(inspection), headers=case.warehouse))
    assert record["inspection_result"] == inspection_result
    balance = await erp_balance(case)
    assert balance["inventory_status"] == "quarantine" and balance["quantity"] == 500
    assert balance.get("available_quantity", 0) == 0


async def test_iqc09_warehouse_records_local_release_and_repeat_is_idempotent(iqc_case):
    case = iqc_case
    inspected = await rejected(case, inspection_result="accepted", defect_qty=0)
    initial = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    first = body(await release(case, inspected, execution_mode="local"))
    repeat = await release(case, inspected, execution_mode="local")
    assert repeat.is_success or repeat.status_code == 409, repeat.text
    detail = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    assert detail["inspection_result"] == initial["inspection_result"] == "accepted"
    execution = detail["release"]
    assert execution["release_id"] == first["release_id"]
    assert execution["executed_by"] == str(case.warehouse_id) and execution["executed_at"]
    assert execution["released_quantity"] == execution["available_quantity"] == 500


@pytest.mark.parametrize("delivery_status", ["timeout", "failed"])
async def test_iqc09_external_failure_holds_stock_until_matching_acknowledgement(iqc_case, delivery_status):
    case = iqc_case
    inspected = await rejected(case, inspection_result="accepted", defect_qty=0)
    connection = await erp_receipt(case)
    requested = body(await release(case, inspected, execution_mode="erp"))
    receipt_path = f"{inspection_path(inspected)}/release/{requested['release_id']}/receipts"
    initial = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    assert initial["release"]["state"] == "pending_confirmation"
    assert initial["release"]["available_quantity"] == 0
    receipt = {"connection_id": str(connection.connection_id), "lot_no": LOT, "release_quantity": 500}
    failed = body(await case.api.post(
        receipt_path, headers=case.manager, json=receipt | {"event_id": "ERP-01", "status": delivery_status},
    ))
    assert failed["state"] == "pending_confirmation" and failed["available_quantity"] == 0
    assert (await erp_balance(case))["inventory_status"] == "quarantine"
    repeated_request = body(await release(case, inspected, execution_mode="erp"))
    assert repeated_request["release_id"] == requested["release_id"]
    confirmed = receipt | {"event_id": "ERP-02", "status": "succeeded"}
    for _ in range(2):
        final = body(await case.api.post(receipt_path, headers=case.manager, json=confirmed))
        assert final["state"] == "released" and final["available_quantity"] == 500


async def test_iqc09_late_old_success_cannot_override_new_hold(iqc_case):
    case = iqc_case
    inspected = await rejected(case, inspection_result="accepted", defect_qty=0)
    connection = await erp_receipt(case)
    request = body(await release(case, inspected, execution_mode="erp"))
    body(await case.api.post(
        f"{inspection_path(inspected)}/hold", headers=case.manager,
        json={"lot_no": LOT, "reason": "量具事后失准", "quantity": 500},
    ))
    late = await case.api.post(
        f"{inspection_path(inspected)}/release/{request['release_id']}/receipts", headers=case.manager,
        json={"connection_id": str(connection.connection_id), "event_id": "OLD-01", "status": "succeeded",
              "lot_no": LOT, "release_quantity": 500},
    )
    assert late.is_success or late.status_code in {409, 412}, late.text
    detail = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    assert detail["release"]["available_quantity"] == 0
    assert (await erp_balance(case))["inventory_status"] == "quarantine"


async def test_iqc09_erp_release_cannot_exceed_recorded_warehouse_quantity(iqc_case):
    case = iqc_case
    inspected = await rejected(case, inspection_result="accepted", defect_qty=0)
    connection = await erp_receipt(case)
    balance = await case.db.scalar(select(ERPInventoryBalance).where(
        ERPInventoryBalance.connection_id == connection.connection_id,
    ))
    balance.quantity = 50
    await case.db.flush()
    too_many = await release(case, inspected, execution_mode="erp", quantity=51)
    assert too_many.status_code in DENIED, too_many.text
    matching = body(await release(case, inspected, key="physical-count", execution_mode="erp", quantity=50))
    assert matching["requested_quantity"] == 50 and matching["available_quantity"] == 0


async def test_iqc17_correction_blocks_pending_release_and_preserves_warehouse_evidence(iqc_case):
    case = iqc_case
    inspected = await rejected(case, inspection_result="accepted", defect_qty=0)
    connection = await erp_receipt(case)
    path = inspection_path(inspected)
    requested = body(await release(case, inspected, execution_mode="erp"))
    corrected = body(await case.api.post(f"{path}/amendments", headers=case.manager, json={
        "affected_lot": LOT, "reason": "复核计数错误", "evidence_ref": "COUNT-REVIEW",
        "change": {"sample_defect_qty": {"before": 0, "after": 1}},
    }))
    assert corrected["impact_review"]["pending_release_ids"] == [requested["release_id"]]
    late = await case.api.post(f"{path}/release/{requested['release_id']}/receipts", headers=case.manager, json={
        "connection_id": str(connection.connection_id), "event_id": "STALE-01", "status": "succeeded",
        "lot_no": LOT, "release_quantity": 500,
    })
    assert late.status_code == 409, late.text
    fresh = await release(case, inspected, key="new-with-old-decision", execution_mode="erp")
    assert fresh.status_code == 409, fresh.text
    detail = body(await case.api.get(path, headers=case.viewer))
    assert detail["release_review_required"] and detail["inspection_result"] == "accepted"
    assert detail["release"]["available_quantity"] == 0
    assert (await erp_balance(case))["inventory_status"] == "quarantine"


async def test_iqc10_pending_hold_preserves_original_lot(iqc_case):
    case = iqc_case
    inspected = await rejected(case, status="pending", inspection_result="pending")
    path = inspection_path(inspected)
    headers = request_headers(case.manager, "equipment-hold")
    payload = {"lot_no": LOT, "reason": "量具待核对", "quantity": 500}
    for _ in range(2):
        hold = body(await case.api.post(f"{path}/hold", headers=headers, json=payload))
        assert hold["state"] == "pending_confirmation"
    evidence = (await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == inspected.inspection_id, AuditLog.action == "INVENTORY_HOLD",
    ))).all()
    assert len(evidence) == 1
    changed = await case.api.put(path, headers=case.manager, json={"lot_no": "OTHER-LOT", "lot_qty": 100})
    assert changed.status_code in DENIED, changed.text
    with pytest.raises(ValueError, match="已有库存记录"):
        await iqc_inspection_service.delete_inspection(case.db, inspected.inspection_id, case.manager_id)
    current = body(await case.api.get(path, headers=case.manager))
    assert (current["lot_no"], current["lot_qty"]) == (LOT, 500)


@pytest.mark.parametrize(("reason", "lot_no", "result"), [
    ("不合格", LOT, "rejected"), ("标识缺失", None, "pending"), ("来料凭证无法核对", LOT, "pending"),
])
async def test_iqc10_holds_identify_scope_and_containers(iqc_case, reason, lot_no, result):
    case = iqc_case
    inspected = await rejected(case, lot_no=lot_no, inspection_result=result,
                               status="judged" if result == "rejected" else "pending")
    await erp_receipt(case, inspection_id=inspected.inspection_id if lot_no is None else None)
    current = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    assert current["inspection_result"] == result
    held = current.get("containment")
    assert isinstance(held, dict), f"{reason}缺少隔离记录: {current}"
    assert held["state"] == "held" and held["quantity"] == 500
    assert held["location_code"] == "SZ-IQC-HOLD"
    assert set(held["container_ids"]) == {"PV42-BOX-01", "PV42-BOX-02"}
    assert held["available_quantity"] == 0


@pytest.fixture
async def shipped_rejected(iqc_case):
    case = iqc_case
    inspected = await rejected(case)
    erp = await erp_receipt(case)
    mes = MESConnection(
        name="IQC gate MES", connector_type="rest", factory_id=UUID(case.factory_id),
        product_line_code=case.product_line_code, created_by=case.manager_id,
    )
    case.db.add(mes)
    await case.db.flush()
    case.db.add_all([
        ERPShipment(
            connection_id=erp.connection_id, external_id=f"{SHIPMENT}/10", shipment_number=SHIPMENT, line_number="10",
            factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
            lot_no=LOT, material_code=case.part_no, quantity=20, shipment_date=date.today(),
        ),
        MESProductionOrder(
            connection_id=mes.connection_id, factory_id=UUID(case.factory_id), product_line_code=case.product_line_code,
            order_no=WORK_ORDER, product_model="PV-42", status="in_progress",
            mes_raw_data={"input_lots": [{"lot_no": LOT, "material_code": case.part_no, "quantity": 100}]},
        ),
    ])
    await case.db.flush()
    return case, inspected


async def test_iqc10_traceability_finds_purchase_and_shipment_for_rejected_lot(shipped_rejected):
    case, _ = shipped_rejected
    trace = body(await case.api.get("/api/erp/traceability", headers=case.engineer, params={"lot_no": LOT}))
    labels = {node["label"] for node in trace["nodes"]}
    assert {LOT, PO, SHIPMENT} <= labels
    edges = {(edge["from"], edge["to"], edge["type"]) for edge in trace["edges"]}
    assert (f"lot:{LOT}", f"shipment:{SHIPMENT}", "shipped_in") in edges


async def test_iqc10_affected_work_orders_are_traceable(shipped_rejected):
    case, inspected = shipped_rejected
    trace = body(await case.api.get("/api/erp/traceability", headers=case.engineer, params={"lot_no": LOT}))
    assert WORK_ORDER in {node["label"] for node in trace["nodes"]}, trace
    current = body(await case.api.get(inspection_path(inspected), headers=case.engineer))
    affected = current["containment"]
    assert affected["shipment_numbers"] == [SHIPMENT] and affected["work_order_numbers"] == [WORK_ORDER]


async def test_iqc10_customer_notice_requires_actual_delivery_evidence(shipped_rejected):
    case, inspected = shipped_rejected
    path = inspection_path(inspected)
    before = body(await case.api.get(path, headers=case.engineer))
    assert not before.get("containment", {}).get("customer_notice", {}).get("sent_at")
    sent_at = datetime.now(UTC).replace(microsecond=0)
    notice = {
        "shipment_number": SHIPMENT, "customer_reference": "CUSTOMER-PV42",
        "delivery_state": "sent", "sent_at": sent_at.isoformat(),
        "delivery_reference": "CC-NOTICE-PV42-001",
    }
    body(await case.api.post(f"{path}/containment/customer-notices", headers=case.manager, json=notice))
    after = body(await case.api.get(path, headers=case.engineer))
    saved = after["containment"]["customer_notice"]
    assert saved["shipment_number"] == SHIPMENT
    assert saved["delivery_reference"] == notice["delivery_reference"]
    assert datetime.fromisoformat(saved["sent_at"]) == sent_at


@pytest.mark.parametrize("quantity", [100, 501])
async def test_iqc11_dispositions_reconcile_remaining_quantity_and_ignore_duplicate_receipt(iqc_case, quantity):
    case = iqc_case
    inspected = await rejected(case)
    path = f"{inspection_path(inspected)}/dispositions"
    request = {"type": "return", "quantity": quantity, "lot_no": LOT, "reason": "供应商退货",
               "reference": "RETURN-PV42-001"}
    result = await case.api.post(path, headers=request_headers(case.manager, "return"), json=request)
    if quantity > 500:
        assert result.status_code in DENIED, result.text
        current = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
        assert current["containment"]["quantity"] == 500
        return
    created = body(result)
    assert created["executed_quantity"] == 0 and created["held_quantity"] == 500
    completion = {"event_id": "RET-01", "status": "succeeded", "quantity": 100,
                  "lot_no": LOT, "reference": "RETURN-PV42-001"}
    endpoint = f"{path}/{created['disposition_id']}/receipts"
    wrong = await case.api.post(endpoint, headers=case.warehouse, json=completion | {"lot_no": "OTHER-LOT"})
    assert wrong.status_code in DENIED, wrong.text
    for _ in range(2):
        receipt = body(await case.api.post(endpoint, headers=case.warehouse, json=completion))
        assert receipt["held_quantity"] == 400 and receipt["available_quantity"] == 0
    scrap = body(await case.api.post(
        path, headers=request_headers(case.manager, "scrap"),
        json={"type": "scrap", "quantity": 2, "lot_no": LOT, "reason": "分选不合格", "reference": "SCRAP-PV42-001"},
    ))
    failed = body(await case.api.post(
        f"{path}/{scrap['disposition_id']}/receipts", headers=case.warehouse,
        json={"event_id": "SCR-01", "status": "failed", "quantity": 2, "lot_no": LOT},
    ))
    assert failed["held_quantity"] == 400
    confirmed = body(await case.api.post(
        f"{path}/{scrap['disposition_id']}/receipts", headers=case.warehouse,
        json={"event_id": "SCR-02", "status": "succeeded", "quantity": 2, "lot_no": LOT, "reference": "SCRAP-PV42-001"},
    ))
    assert confirmed["held_quantity"] == 398 and confirmed["available_quantity"] == 0


async def test_iqc11_cannot_close_a_rejected_lot_before_disposition(iqc_case):
    case = iqc_case
    inspected = await rejected(case)
    response = await case.api.post(f"{inspection_path(inspected)}/close", headers=case.manager)
    detail = body(await case.api.get(inspection_path(inspected), headers=case.viewer))
    assert detail["status"] != "closed", f"Undisposed lot closed: {response.status_code} {detail}"
    assert response.status_code in DENIED, response.text


async def test_iqc11_full_confirmed_disposition_permits_closing_rejected_lot(iqc_case):
    case = iqc_case
    inspected = await rejected(case)
    path = inspection_path(inspected)
    disposition = body(await case.api.post(
        f"{path}/dispositions", headers=case.manager,
        json={"type": "return", "quantity": 500, "lot_no": LOT, "reason": "整批退货", "reference": "RET-CLOSE"},
    ))
    pending_close = await case.api.post(f"{path}/close", headers=case.manager)
    assert pending_close.status_code in DENIED, pending_close.text
    confirmed = body(await case.api.post(
        f"{path}/dispositions/{disposition['disposition_id']}/receipts", headers=case.warehouse,
        json={"event_id": "RET-CLOSED", "status": "succeeded", "quantity": 500, "lot_no": LOT,
              "reference": "RET-CLOSE"},
    ))
    assert confirmed["held_quantity"] == confirmed["available_quantity"] == 0
    closed = body(await case.api.post(f"{path}/close", headers=case.manager))
    assert closed["status"] == "closed" and closed["inspection_result"] == "rejected"


def concession_values(**overrides):
    return {
        "reason": "外观局部偏差，经批准用于指定装配",
        "risk_assessment": "不影响密封面，仅限指定用途",
        "customer_approval_required": True, "customer_approval_status": "approved",
        "customer_approval_reference": "CUST-PV42-CONCESSION-01",
        "customer_reference": "CUSTOMER-PV42",
        "purpose": "PV-42 指定客户订单", "part_revision": "B",
        "lot_no": LOT, "approved_quantity": 100,
        "valid_until": (date.today() + timedelta(days=1)).isoformat(),
        "marking_reference": "CONCESSION-PV42-BOX",
    } | overrides


@pytest.mark.parametrize("invalid", [
    {"customer_approval_status": "pending", "customer_approval_reference": None},
    {"lot_no": "UNRELATED-LOT"}, {"part_revision": "A"}, {"marking_reference": ""},
    {"approved_quantity": 501}, {"valid_until": "2020-01-01"},
])
async def test_iqc12_invalid_concession_preserves_original_rejection(iqc_case, invalid):
    case = iqc_case
    inspected = await rejected(case)
    response = await case.api.post(
        f"{inspection_path(inspected)}/concession", headers=case.manager, json=concession_values(**invalid),
    )
    detail = body(await case.api.get(inspection_path(inspected), headers=case.viewer))
    assert detail["inspection_result"] == "rejected", detail
    assert not detail.get("concession")
    assert response.status_code in DENIED, response.text


async def test_iqc12_legacy_lot_needs_received_revision_evidence(iqc_case):
    case = iqc_case
    inspected = await rejected(case, part_revision=None)
    path = f"{inspection_path(inspected)}/concession"
    unverified = await case.api.post(path, headers=case.manager, json=concession_values())
    assert unverified.status_code in DENIED, unverified.text
    await erp_receipt(case)
    with_receipt = body(await case.api.post(path, headers=case.manager, json=concession_values()))
    assert with_receipt["inspection_result"] == "rejected"
    assert with_receipt["concession"]["part_revision"] == "B"


@pytest.mark.parametrize("second_quantity", [25, 26])
async def test_iqc12_concession_release_enforces_remaining_authorized_quantity(iqc_case, second_quantity):
    case = iqc_case
    inspected = await rejected(case)
    concession = body(await case.api.post(
        f"{inspection_path(inspected)}/concession", headers=case.manager, json=concession_values(),
    ))
    assert concession.get("original_inspection_result") == "rejected", concession
    authorization_id = concession["concession"]["authorization_id"]
    initial = body(await release(
        case, inspected, key="concession-75", quantity=75, authorization_id=authorization_id,
    ))
    assert initial["released_quantity"] == 75 and initial["available_quantity"] == 75
    response = await release(
        case, inspected, key=f"concession-{second_quantity}", quantity=second_quantity,
        authorization_id=authorization_id,
    )
    if second_quantity == 25:
        assert body(response)["available_quantity"] == 100
    else:
        assert response.status_code in DENIED, response.text
    report = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    assert report["concession"]["released_quantity"] == (100 if second_quantity == 25 else 75)


async def test_iqc12_independent_warehouse_requests_cannot_double_claim_remaining_allowance(iqc_committed_case):
    case = iqc_committed_case
    inspected = await rejected(case)
    await case.db.commit()
    concession = body(await case.api.post(
        f"{inspection_path(inspected)}/concession", headers=case.manager, json=concession_values(),
    ))
    authorization_id = concession["concession"]["authorization_id"]
    body(await release(case, inspected, key="before-concurrent", quantity=75, authorization_id=authorization_id))
    first, second = await asyncio.gather(*(
        release(case, inspected, key=key, quantity=25, authorization_id=authorization_id)
        for key in ("concurrent-a", "concurrent-b")
    ))
    assert sorted([first.status_code // 100, second.status_code // 100]) == [2, 4], (first.text, second.text)
    report = body(await case.api.get(inspection_path(inspected), headers=case.warehouse))
    assert report["concession"]["released_quantity"] == 100


async def test_iqc15_manual_rejection_still_creates_a_scar_draft(iqc_case):
    case = iqc_case
    created = body(await case.api.post(INSPECTIONS, headers=case.manager, json=case.create_payload(material_id=None)))
    path = f"{INSPECTIONS}/{created['inspection_id']}"
    body(await case.api.post(f"{path}/start", headers=case.manager))
    judged = body(await case.api.post(f"{path}/judge", headers=case.manager, json={
        "inspection_result": "rejected", "sample_qty": 80, "defect_qty": 1, "part_revision": "B",
    }))
    assert judged["part_revision"] == "B"
    link = body(await case.api.post(f"{path}/trigger-scar", headers=case.manager))
    assert link["linked_scar_id"] and link["inspection_result"] == "rejected"


@pytest.mark.parametrize("original_result", ["accepted", "pending"])
async def test_iqc13_reinspection_requires_a_formal_rejection(iqc_case, original_result):
    case = iqc_case
    inspected = await rejected(
        case, inspection_result=original_result, status="pending" if original_result == "pending" else "judged",
    )
    response = await case.api.post(f"{inspection_path(inspected)}/request-reinspect", headers=case.engineer)
    assert response.status_code in DENIED, response.text
    child_ids = list(await case.db.scalars(select(IqcInspection.inspection_id).where(
        IqcInspection.parent_inspection_id == inspected.inspection_id,
    )))
    assert child_ids == []


async def test_iqc13_reinspection_without_reason_cannot_create_child(iqc_case):
    case = iqc_case
    inspected = await rejected(case)
    response = await case.api.post(f"{inspection_path(inspected)}/request-reinspect", headers=case.engineer)
    children = list(await case.db.scalars(select(IqcInspection.inspection_id).where(
        IqcInspection.parent_inspection_id == inspected.inspection_id,
    )))
    assert not children, f"Created unsupported reinspection: {children}"
    assert response.status_code in DENIED, response.text


async def test_iqc13_reinspection_only_covers_sorted_subset_and_keeps_parent(iqc_case):
    case = iqc_case
    inspected = await rejected(case)
    values = {"reason": "隔离后全数分选", "source_lot_no": LOT, "lot_no": f"{LOT}-SORTED",
              "quantity": 498, "scrapped_quantity": 2, "evidence_reference": "PV42-SORT-001"}
    path = f"{inspection_path(inspected)}/request-reinspect"
    first = await case.api.post(path, headers=request_headers(case.engineer, "sorted"), json=values)
    child = body(first)
    assert child["parent_inspection_id"] == str(inspected.inspection_id)
    assert child["re_inspection"] and child["status"] == child["inspection_result"] == "pending"
    assert child["lot_qty"] == 498 and child["lot_no"] == f"{LOT}-SORTED"
    assert child["defect_qty"] == 0
    repeat = await case.api.post(path, headers=request_headers(case.engineer, "sorted"), json=values)
    assert repeat.status_code in {200, 201, 409}, repeat.text
    if repeat.is_success:
        assert repeat.json()["inspection_id"] == child["inspection_id"]
    parent = body(await case.api.get(inspection_path(inspected), headers=case.viewer))
    assert (parent["inspection_result"], parent["lot_qty"], parent["sample_qty"], parent["defect_qty"]) == (
        "rejected", 500, 80, 2,
    )


async def test_iqc13_saved_reinspection_result_does_not_replace_initial_record(iqc_case):
    case = iqc_case
    original = await rejected(case)
    rechecked = await case.add_inspection(
        parent_inspection_id=original.inspection_id, re_inspection=True,
        status="judged", inspection_result="accepted", lot_no=f"{LOT}-SORTED", lot_qty=498,
    )
    first = body(await case.api.get(inspection_path(original), headers=case.viewer))
    second = body(await case.api.get(inspection_path(rechecked), headers=case.viewer))
    assert (first["inspection_result"], first["lot_qty"], first["defect_qty"]) == ("rejected", 500, 2)
    assert (second["inspection_result"], second["lot_qty"], second["defect_qty"]) == ("accepted", 498, 0)
    assert second["parent_inspection_id"] == str(original.inspection_id)


async def test_iqc13_child_release_uses_confirmed_sorting_and_transfers_original_inventory_once(iqc_case):
    case = iqc_case
    parent = await rejected(case)
    parent_path = inspection_path(parent)
    child_lot = f"{LOT}-SORTED"
    source = "PV42-SORT-CONFIRMED"
    child = body(await case.api.post(
        f"{parent_path}/request-reinspect", headers=case.engineer, json={
            "reason": "分选后验证剩余物料", "source_lot_no": LOT, "lot_no": child_lot,
            "quantity": 498, "scrapped_quantity": 2, "evidence_reference": source,
        },
    ))
    child_path = f"{INSPECTIONS}/{child['inspection_id']}"
    body(await case.api.post(f"{child_path}/start", headers=case.inspector))
    body(await case.api.post(f"{child_path}/judge", headers=case.manager, json={
        "inspection_result": "accepted", "defect_qty": 0, "sample_qty": 498,
    }))
    args = {"execution_mode": "local", "lot_no": child_lot, "release_quantity": 498}
    no_evidence = await case.api.post(f"{child_path}/release", headers=request_headers(case.warehouse, "child"), json=args)
    assert no_evidence.status_code in DENIED, no_evidence.text

    for kind, count, reference in (("sort", 498, source), ("scrap", 2, "PV42-SCRAP-CONFIRMED")):
        disposition = body(await case.api.post(
            f"{parent_path}/dispositions", headers=request_headers(case.manager, kind), json={
                "type": kind, "quantity": count, "lot_no": LOT, "reason": "分选处理", "reference": reference,
            },
        ))
        body(await case.api.post(f"{parent_path}/dispositions/{disposition['disposition_id']}/receipts",
                                 headers=case.warehouse, json={
            "event_id": f"confirmed-{kind}", "status": "succeeded", "quantity": count,
            "lot_no": LOT, "reference": reference,
        }))
    for _ in range(2):
        executed = body(await case.api.post(
            f"{child_path}/release", headers=request_headers(case.warehouse, "child"), json=args,
        ))
        assert executed["available_quantity"] == 498
    parent_detail = body(await case.api.get(parent_path, headers=case.viewer))
    assert parent_detail["inspection_result"] == "rejected"
    assert parent_detail["containment"]["state"] == "disposed"
    assert parent_detail["containment"]["quantity"] == 0
    assert parent_detail["inventory_disposition"]["available_qty"] == 0


@pytest.mark.parametrize("confirmed", [False, True])
async def test_iqc14_supplier_metrics_distinguish_samples_and_received_quantity(iqc_case, confirmed):
    case = iqc_case
    inspected = await rejected(case, sample_qty=500 if confirmed else 80)
    if confirmed:
        await case.add_inspection(
            parent_inspection_id=inspected.inspection_id, re_inspection=True,
            lot_no=f"{LOT}-SORTED", lot_qty=498, sample_qty=80, defect_qty=0,
            status="judged", inspection_result="accepted", inspection_date=inspected.inspection_date,
        )
    data = body(await case.api.get(
        "/api/suppliers/quality/dashboard", headers=case.engineer,
        params={"product_line_code": case.product_line_code, "start_date": "2020-01-01",
                "end_date": "2099-01-01"},
    ))
    assert data["kpi"]["overall_ppm"] == (4_000 if confirmed else None), data["kpi"]
    detail = body(await case.api.get(
        f"/api/suppliers/quality/supplier/{case.supplier_id}", headers=case.engineer,
        params={"start_date": "2020-01-01", "end_date": "2099-01-01"},
    ))
    rows = detail.get("receipts")
    assert isinstance(rows, list) and len(rows) == 1, detail
    receipt = rows[0]
    assert receipt["source_inspection_id"] == str(inspected.inspection_id)
    assert receipt["received_quantity"] == 500
    assert receipt["confirmed_defect_quantity"] == (2 if confirmed else None)
    assert receipt["sample_defect_rate"] == (pytest.approx(2 / 500) if confirmed else pytest.approx(2 / 80))


async def test_iqc14_risk_evaluation_points_back_to_formal_iqc_source_once(iqc_case):
    case = iqc_case
    inspected = await rejected(case, sample_qty=500)
    case.db.add(SupplierRiskConfig(
        rule_id="R01", thresholds={"ppm_limit": 1000, "window_days": 31}, weight=1,
        category="quality", enabled=True, supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id),
        product_line_code=case.product_line_code, updated_by=case.manager_id,
    ))
    await case.db.flush()
    path = f"/api/supplier-risk/evaluate/{case.supplier_id}"
    params = {"product_line_code": case.product_line_code}
    first = body(await case.api.post(path, headers=case.manager, params=params))
    repeat = body(await case.api.post(path, headers=case.manager, params=params))
    assert first["alert_id"] and repeat["alert_id"] == first["alert_id"]
    rule, = [entry for entry in first["rule_results"] if entry["rule_id"] == "R01"]
    assert rule["triggered"]
    assert rule.get("evidence", {}).get("inspection_ids") == [str(inspected.inspection_id)], rule


async def add_scar(case, inspected, *, wrong_scope=False):
    record = SupplierSCAR(
        scar_no="SCAR-IQC-PV42", supplier_id=UUID(case.supplier_id), factory_id=UUID(case.factory_id),
        source_type="iqc", source_id=inspected.inspection_id, description="PV-42 密封圈来料异常",
        product_line_code=case.other_line_code if wrong_scope else case.product_line_code,
        status="draft", issued_by=case.engineer_id,
    )
    case.db.add(record)
    await case.db.flush()
    return record


@pytest.mark.parametrize("preexisting", [False, True])
async def test_iqc15_scar_creation_links_one_draft_and_keeps_rejection(iqc_case, preexisting):
    case = iqc_case
    inspected = await rejected(case)
    prior = await add_scar(case, inspected) if preexisting else None
    for _ in range(2):
        linked = body(await case.api.post(
            f"{inspection_path(inspected)}/trigger-scar",
            headers=request_headers(case.engineer, "scardraft"),
        ))
        assert linked["inspection_result"] == "rejected"
        assert linked["linked_scar_id"]
        if prior:
            assert linked["linked_scar_id"] == str(prior.scar_id)
    scars = list(await case.db.scalars(select(SupplierSCAR).where(SupplierSCAR.source_id == inspected.inspection_id)))
    assert len(scars) == 1
    scar = scars[0]
    assert (scar.status, scar.product_line_code, str(scar.factory_id)) == ("draft", case.product_line_code, case.factory_id)


async def test_iqc15_scope_mismatch_cannot_link_existing_scar(iqc_case):
    case = iqc_case
    inspected = await rejected(case)
    foreign = await add_scar(case, inspected, wrong_scope=True)
    attempt = await case.api.post(
        f"{inspection_path(inspected)}/trigger-scar", headers=case.engineer, json={"scar_id": str(foreign.scar_id)},
    )
    detail = body(await case.api.get(inspection_path(inspected), headers=case.viewer))
    assert detail["linked_scar_id"] is None
    assert attempt.status_code in DENIED | {404}, attempt.text


async def test_iqc15_formal_safety_issue_can_link_one_unsubmitted_8d(iqc_case):
    case = iqc_case
    inspected = await rejected(case, has_safety_defect=True)
    path = f"{inspection_path(inspected)}/trigger-capa"
    payload = {"reason": "需协调采购、生产及质量确认密封圈异常根因", "lot_no": LOT}
    first = body(await case.api.post(path, headers=request_headers(case.engineer, "8d"), json=payload))
    second = body(await case.api.post(path, headers=request_headers(case.engineer, "8d"), json=payload))
    assert first["linked_capa_id"] and first["linked_capa_id"] == second["linked_capa_id"]
    assert first["inspection_result"] == second["inspection_result"] == "rejected"
    capa = body(await case.api.get(f"/api/capa/{first['linked_capa_id']}", headers=case.engineer))
    assert capa["supplier_id"] == case.supplier_id
    assert capa["product_line_code"] == case.product_line_code
    assert capa["status"] in {"draft", "DRAFT", "D1_TEAM"}
    assert LOT in capa["d2_description"]


@pytest.mark.parametrize(("condition", "expects_task"), [("ordinary", False), ("safety", True), ("repeat", True)])
async def test_iqc15_formal_judgments_create_responsible_workbench_tasks(iqc_case, condition, expects_task):
    case = iqc_case
    if condition == "repeat":
        await rejected(case, lot_no="L1119", inspection_date=date.today() - timedelta(days=1))
    active = await case.add_inspection(lot_no=LOT, status="inspecting", inspection_result="pending")
    judgment = await case.api.post(
        f"{inspection_path(active)}/judge", headers=case.manager,
        json={"inspection_result": "rejected", "defect_qty": 2, "sample_qty": 80,
              "defect_description": "密封圈外观不合格", "has_safety_defect": condition == "safety",
              "confirmed_repeat": condition == "repeat"},
    )
    detail = body(await case.api.get(inspection_path(active), headers=case.viewer))
    assert detail["inspection_result"] == "rejected", (judgment.text, detail)
    summary = body(await case.api.get(
        "/api/dashboard/summary", headers=case.engineer, params={"product_line": case.product_line_code},
    ))
    tasks = summary.get("my_tasks")
    assert isinstance(tasks, list), "Workbench does not publish owned tasks"
    source_tasks = [item for item in tasks if item.get("source_id") == str(active.inspection_id)]
    assert len(source_tasks) == (1 if expects_task else 0)
    if expects_task:
        task = source_tasks[0]
        assert task["assignee_id"] == str(case.engineer_id) and task["due_date"]
        assert task["lot_no"] == LOT and task["evidence_url"]
    judgment_logs = list(await case.db.scalars(select(AuditLog).where(
        AuditLog.record_id == active.inspection_id, AuditLog.operated_by == case.manager_id,
    )))
    assert len(judgment_logs) == 1
