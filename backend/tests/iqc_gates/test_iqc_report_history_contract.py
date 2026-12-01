"""IQC-16/17 report entry point and immutable inspection evidence.

The report, history and amendment paths name prospective public operations.
Use the equivalent public entry points if implementation adopts other routes.
"""

from datetime import UTC, date, datetime
from io import BytesIO
from uuid import UUID, uuid4

import pytest

from app.models.erp import ERPConnection, ERPPushOutbox
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_inspection_template import IqcInspectionTemplate, IqcTemplateItem
from app.models.user import User
from tests.iqc_gates.iqc_workbook_gate import EVENTS, ITEMS, KEY, MEASUREMENTS, REPORT, read_evidence

INSPECTIONS = "/api/iqc/inspections"
JUDGED = datetime(2026, 10, 20, 11, 30, tzinfo=UTC)
REPORT_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


async def seed_template(case, name, version, limits, *, active):
    template = IqcInspectionTemplate(
        factory_id=UUID(case.factory_id), material_id=UUID(case.material_id), template_name=name,
        created_by=case.manager_id, version=version, is_active=active,
    )
    case.db.add(template)
    await case.db.flush()
    lower, upper = limits
    item = IqcTemplateItem(
        template_id=template.template_id, factory_id=UUID(case.factory_id), item_name="外径", sort_order=1,
        category="尺寸", inspect_type="variable", inspection_method="卡尺", unit="mm",
        spec_lower=lower, spec_upper=upper, sample_size=3,
    )
    case.db.add(item)
    await case.db.flush()
    return template, item


@pytest.fixture
async def recorded_history(iqc_case):
    name = f"PV-42 外径检验模板 {uuid4().hex[:6]}"
    factory_id = UUID(iqc_case.factory_id)
    template, source_item = await seed_template(iqc_case, name, 1, (19.90, 20.10), active=True)
    original = await iqc_case.add_inspection(
        inspection_mode="detailed", status="judged", inspection_result="rejected", defect_qty=2,
        inspection_date=date(2026, 10, 20), judged_by=iqc_case.manager_id, judged_at=JUDGED,
        defect_description="抽样外观 2 件不合格", template_id=template.template_id,
        aql_level="0.65", sampling_standard="GB/T 2828.1-2012",
    )
    item = IqcInspectionItem(
        inspection_id=original.inspection_id, factory_id=factory_id, template_item_id=source_item.item_id,
        sort_order=1, item_name="外径", category="尺寸", inspect_type="variable",
        spec_lower=19.90, spec_upper=20.10, sample_size=3, result="fail", defect_qty=1,
    )
    iqc_case.db.add(item)
    await iqc_case.db.flush()
    for index, value in enumerate((19.90, 20.10, 20.11), start=1):
        iqc_case.db.add(IqcItemMeasurement(
            item_id=item.item_id, factory_id=factory_id, sequence_no=index, measured_value=value,
            remark=f"量具 CALIPER-PV42-01，样件 S-{index:03}",
        ))
    await iqc_case.db.flush()
    return original, template


async def detail(case, inspection_id):
    reply = await case.api.get(f"{INSPECTIONS}/{inspection_id}", headers=case.viewer)
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    return reply.json()


async def seed_inventory_receipts(case, *actions):
    """Record ERP acknowledgements from the outside integration boundary."""
    factory_id = UUID(case.factory_id)
    connection = ERPConnection(
        name="PV-42 ERP", connector_type="rest", config={}, created_by=case.manager_id,
        factory_id=factory_id, product_line_code=case.product_line_code,
    )
    case.db.add(connection)
    await case.db.flush()
    for inspection, action, at, receipt_id in actions:
        case.db.add(ERPPushOutbox(
            connection_id=connection.connection_id, factory_id=factory_id, event_type=f"iqc.{action}.confirmed",
            status="sent", created_at=at, sent_at=at, payload={
                "event_id": receipt_id, "status": "succeeded", "inspection_id": str(inspection.inspection_id),
                "lot_no": inspection.lot_no, "quantity": inspection.lot_qty,
                "product_line_code": case.product_line_code, "actor_id": str(case.warehouse_id),
            },
        ))
    await case.db.flush()


async def test_iqc16_formal_inspection_download_contains_structured_inspection_scope(iqc_case, recorded_history):
    original, template = recorded_history
    await seed_inventory_receipts(
        iqc_case, (original, "hold", datetime(2026, 10, 20, 11, 45, tzinfo=UTC), "ERP-HOLD-PV42"),
    )
    path = f"{INSPECTIONS}/{original.inspection_id}/report"
    reply = await iqc_case.api.get(path, headers=iqc_case.viewer, params={"format": "xlsx"})
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    assert reply.headers["content-type"].split(";", 1)[0] == REPORT_MIME
    assert "attachment" in reply.headers["content-disposition"]
    with BytesIO(reply.content) as data:
        sheets = read_evidence(data)
    matching = {
        sheet: [row for row in rows if row[KEY] == original.inspection_no]
        for sheet, rows in sheets.items()
    }
    record, = matching[REPORT]
    assert record["供应商编号"] == iqc_case.supplier_no
    assert record["制造批"] == original.lot_no
    assert record["标准版本"] == "GB/T 2828.1-2012"
    assert record["计划样本数"] == 80
    assert record["样本不合格件数"] == 2
    assert record["整批不合格确认状态"] == "待确认"
    assert record["整批已确认不合格件数"] is None
    assert record["原判定"] == "拒收"
    assert record["模板版本"] in {1, "1", "V1", f"{template.template_name} V1"}

    item, = [row for row in matching[ITEMS] if row["项目名称"] == "外径"]
    assert (item["规格下限"], item["规格上限"], item["样本数"]) == (19.90, 20.10, 3)
    measures = sorted(
        (row for row in matching[MEASUREMENTS] if row["项目编号"] == item["项目编号"]),
        key=lambda row: row["样件编号"],
    )
    assert [(row["样件编号"], row["实测值"], row["量具"]) for row in measures] == [
        ("S-001", 19.90, "CALIPER-PV42-01"),
        ("S-002", 20.10, "CALIPER-PV42-01"),
        ("S-003", 20.11, "CALIPER-PV42-01"),
    ]
    judge, = [row for row in matching[EVENTS] if row["事件"] == "正式判定"]
    judge_user = await iqc_case.db.get(User, iqc_case.manager_id)
    assert judge["依据"] == "拒收" and judge["执行人"] in {judge_user.display_name, str(iqc_case.manager_id)}
    hold, = [row for row in matching[EVENTS] if row["事件"] == "隔离"]
    assert (hold["制造批"], hold["数量"], hold["单据或回执"]) == (original.lot_no, 500, "ERP-HOLD-PV42")


async def test_iqc17_new_template_keeps_historical_specimens_and_limits(iqc_case, recorded_history):
    original, template = recorded_history
    before = await detail(iqc_case, original.inspection_id)
    template.is_active = False
    replacement, _ = await seed_template(iqc_case, template.template_name, 2, (19.95, 20.05), active=True)
    new_inspection = await iqc_case.add_inspection(template_id=replacement.template_id)

    after = await detail(iqc_case, original.inspection_id)
    latest = await detail(iqc_case, new_inspection.inspection_id)
    assert after["template_id"] == str(template.template_id) == before["template_id"]
    assert latest["template_id"] == str(replacement.template_id)
    assert after["items"] == before["items"]
    assert [(row["spec_lower"], row["spec_upper"]) for row in after["items"]] == [(19.90, 20.10)]
    measurements = sorted(after["items"][0]["measurements"], key=lambda row: row["sequence_no"])
    assert [row["measured_value"] for row in measurements] == [19.90, 20.10, 20.11]


async def test_iqc17_completed_recheck_preserves_the_original_rejection(iqc_case, recorded_history):
    original, template = recorded_history
    replacement, _ = await seed_template(iqc_case, template.template_name, 2, (19.95, 20.05), active=True)
    recheck = await iqc_case.add_inspection(
        lot_no=original.lot_no, lot_qty=498, inspection_mode="detailed", status="closed",
        inspection_result="accepted", re_inspection=True, parent_inspection_id=original.inspection_id,
        inspection_date=date(2026, 10, 21), judged_by=iqc_case.manager_id, template_id=replacement.template_id,
    )
    initial = await detail(iqc_case, original.inspection_id)
    follow_up = await detail(iqc_case, recheck.inspection_id)
    assert initial["inspection_result"] == "rejected" and initial["defect_qty"] == 2 and initial["lot_qty"] == 500
    assert follow_up["parent_inspection_id"] == initial["inspection_id"]
    assert follow_up["inspection_result"] == "accepted" and follow_up["lot_qty"] == 498
    assert initial["template_id"] != follow_up["template_id"]
    assert initial["judged_by"] == follow_up["judged_by"] == str(iqc_case.manager_id)


async def test_iqc17_ordinary_edit_cannot_rewrite_signed_inspection(iqc_case, recorded_history):
    original, _ = recorded_history
    before = await detail(iqc_case, original.inspection_id)
    reply = await iqc_case.api.put(
        f"{INSPECTIONS}/{original.inspection_id}", headers=iqc_case.manager, json={"lot_qty": 498, "lot_no": "L9999"},
    )
    assert reply.status_code in {400, 403, 409, 422}, reply.text
    after = await detail(iqc_case, original.inspection_id)
    assert after["lot_qty"] == before["lot_qty"] == 500
    assert after["lot_no"] == before["lot_no"] == original.lot_no
    assert after["judged_at"] == before["judged_at"]
    assert after["inspection_result"] == before["inspection_result"] == "rejected"


async def test_iqc17_timeline_connects_initial_decision_disposition_recheck_and_inventory_receipt(iqc_case, recorded_history):
    original, _ = recorded_history
    recheck = await iqc_case.add_inspection(
        lot_no=original.lot_no, lot_qty=498, status="closed", inspection_result="accepted",
        re_inspection=True, parent_inspection_id=original.inspection_id,
        inspection_date=date(2026, 10, 21), judged_by=iqc_case.manager_id,
        judged_at=datetime(2026, 10, 21, 12, 0, tzinfo=UTC),
    )
    await seed_inventory_receipts(
        iqc_case,
        (original, "hold", datetime(2026, 10, 20, 11, 45, tzinfo=UTC), "ERP-HOLD-PV42"),
        (recheck, "release", datetime(2026, 10, 21, 12, 30, tzinfo=UTC), "ERP-RELEASE-PV42-498"),
    )
    reply = await iqc_case.api.get(f"{INSPECTIONS}/{original.inspection_id}/history", headers=iqc_case.viewer)
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    events = reply.json()["events"]
    methods = [event["type"] for event in events]
    order = ("judgment", "hold", "reinspection", "inventory_release")
    assert all(kind in methods for kind in order)
    assert [methods.index(kind) for kind in order] == sorted(methods.index(kind) for kind in order)
    assert events[methods.index("judgment")]["inspection_id"] == str(original.inspection_id)
    assert events[methods.index("reinspection")]["inspection_id"] == str(recheck.inspection_id)
    assert all(event["actor_id"] and event["occurred_at"] and event["evidence"] for event in events)


async def test_iqc17_authorized_amendment_retains_before_after_and_review_task(iqc_case, recorded_history):
    _, template = recorded_history
    original = await iqc_case.add_inspection(
        status="closed", inspection_result="accepted", inspection_date=JUDGED.date(),
        judged_by=iqc_case.manager_id, judged_at=JUDGED, template_id=template.template_id,
    )
    await seed_inventory_receipts(
        iqc_case,
        (original, "release", datetime(2026, 10, 20, 13, 0, tzinfo=UTC), "ERP-RELEASE-PV42-500"),
    )
    path = f"{INSPECTIONS}/{original.inspection_id}/amendments"
    detail_before = await detail(iqc_case, original.inspection_id)
    correction = {
        "reason": "复核量具校准后确认原读数抄录错误",
        "change": {"sample_defect_qty": {"before": 0, "after": 1}},
        "evidence_ref": "CALIBRATION-PV42-L1120-REVIEW",
        "affected_lot": original.lot_no,
    }
    denied = await iqc_case.api.post(path, headers=iqc_case.viewer, json=correction)
    assert denied.status_code in {403, 404}, denied.text
    assert (await detail(iqc_case, original.inspection_id))["defect_qty"] == detail_before["defect_qty"]
    approved = await iqc_case.api.post(path, headers=iqc_case.manager, json=correction)
    assert approved.is_success, f"HTTP {approved.status_code}: {approved.text}"
    history = await iqc_case.api.get(f"{INSPECTIONS}/{original.inspection_id}/history", headers=iqc_case.viewer)
    assert history.is_success, history.text
    event, = [event for event in history.json()["events"] if event["type"] == "amendment"]
    assert event["change"] == correction["change"]
    assert (event["actor_id"], event["reason"]) == (str(iqc_case.manager_id), correction["reason"])
    assert event["impact_review_task_id"]
