"""CQ-18 offline evidence fixtures and the proposed real export boundaries."""

import json
from datetime import datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from openpyxl import Workbook

from app.models.audit import AuditLog
from app.models.customer_quality import Customer
from app.models.factory import Factory
from tests.complaint_rma_gates.closeout_workbook_gate import (
    ACTIONS,
    ANALYSIS,
    AUTHORIZATION,
    DISPOSITION,
    HEADERS,
    RECEIPTS,
    REPLIES,
    SUMMARY,
    UNITS,
    check_workbook,
)
from tests.complaint_rma_gates import test_complaint_contract as complaint_cases
from tests.complaint_rma_gates import test_rma_contract as rma_cases

COMPLAINT_NO = "CQ-PV42-01"
RETURN_NO = "RMA-PV42-01"
PRODUCT = "PV-42"
BATCH = "PV42-P1102"
REFERENCE_PATH = Path(__file__).parent / "fixtures" / "pv42_closeout_reference.json"
EXPORT_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def report_rows():
    return json.loads(REFERENCE_PATH.read_text())


def save_workbook(path, records, *, reverse_headers=False):
    book = Workbook()
    book.remove(book.active)
    for name, headers in HEADERS.items():
        sheet = book.create_sheet(name)
        if reverse_headers:
            headers = tuple(reversed(headers))
        sheet.append(headers)
        for row in records[name]:
            sheet.append([row.get(header) for header in headers])
    book.save(path)
    book.close()


@pytest.mark.parametrize(("kind", "number"), [("客诉", COMPLAINT_NO), ("RMA", RETURN_NO)])
def test_cq18_independent_reference_files_reproduce_batch_and_approved_execution(
    report_rows, tmp_path, kind, number,
):
    summary, = report_rows[SUMMARY]
    summary.update({"单号": number, "类型": kind})
    path = tmp_path / "closed.xlsx"
    save_workbook(path, report_rows, reverse_headers=(kind == "RMA"))

    data = check_workbook(path, document_no=number, kind=kind)
    assert data[SUMMARY][0]["确认不合格数"] == 4
    assert len(data[RECEIPTS]) == 3 and len({row["签收凭证"] for row in data[RECEIPTS]}) == 2
    assert sorted(row["处置决定"] for row in data[DISPOSITION]) == ["报废", "报废", "留样"]


@pytest.mark.parametrize("kind", ["客诉", "RMA"])
def test_cq18_complaint_or_rma_can_have_independent_closeout(report_rows, tmp_path, kind):
    summary, = report_rows[SUMMARY]
    if kind == "客诉":
        summary.update({"客户确认要求": "无需", "客户确认凭证": None, "客户确认时间": None, "RMA单号": None})
        summary.update({"实收数量": 0, "送检数量": 0, "处置数量": 0})
        for key in (AUTHORIZATION, RECEIPTS, ANALYSIS, DISPOSITION):
            report_rows[key] = []
        report_rows[ACTIONS].pop()
    else:
        summary.update({"单号": RETURN_NO, "类型": "RMA", "客诉单号": None})
        for key in (UNITS, REPLIES):
            report_rows[key] = []
        report_rows[ACTIONS].pop(0)
    path = tmp_path / "independent.xlsx"
    save_workbook(path, report_rows)

    check_workbook(path, document_no=summary["单号"], kind=kind)


def test_cq18_abnormal_physical_receipt_is_preserved_with_disposition(report_rows, tmp_path):
    summary, = report_rows[SUMMARY]
    summary["实收数量"] = summary["处置数量"] = 4
    unexpected = report_rows[RECEIPTS][0] | {
        "序列号": "PV42-EXTRA", "制造批": "外批待核实", "收货范围": "异常收货", "异常依据": "隔离记录 Q-001",
    }
    disposition = report_rows[DISPOSITION][0] | {
        "序列号": "PV42-EXTRA", "处置决定": "退回客户", "批准凭证": "EX-APPROVAL", "执行凭证": "EX-RETURN",
    }
    report_rows[RECEIPTS].append(unexpected)
    report_rows[DISPOSITION].append(disposition)
    path = tmp_path / "exception.xlsx"
    save_workbook(path, report_rows)

    sheets = check_workbook(path, document_no=COMPLAINT_NO, kind="客诉")
    assert sheets[SUMMARY][0]["实收数量"] > sheets[AUTHORIZATION][0]["批准数量"]


def test_cq18_original_undercount_and_draft_remain_in_history(report_rows, tmp_path):
    summary, = report_rows[SUMMARY]
    summary.update({"疑似数量": 2, "最终回复版本": 4})
    replies = report_rows[REPLIES]
    replies[-1]["版本"] = 4
    replies.insert(2, {
        "版本": 3, "类型": "最终答复", "回复内容": "中间版本，正式发送前待复核", "交付状态": "草稿",
    })
    path = tmp_path / "history.xlsx"
    save_workbook(path, report_rows)

    data = check_workbook(path, document_no=COMPLAINT_NO, kind="客诉")
    assert data[SUMMARY][0]["疑似数量"] == 2 and data[SUMMARY][0]["确认不合格数"] == 4
    assert data[REPLIES][2]["交付凭证"] is None


@pytest.mark.parametrize(("sheet", "row", "field", "value", "reason"), [
    pytest.param(SUMMARY, 0, "客户地点", None, "客户地点", id="missing-customer-site"),
    pytest.param(SUMMARY, 0, "版本", None, "版本", id="missing-product-revision"),
    pytest.param(SUMMARY, 0, "反馈证据", None, "反馈证据", id="missing-original-evidence"),
    pytest.param(SUMMARY, 0, "确认不合格数", 6, "逐件证据", id="reported-quantity-as-confirmed"),
    pytest.param(UNITS, 0, "制造批", "OTHER-BATCH", "影响产品制造批错配", id="wrong-impacted-batch"),
    pytest.param(UNITS, 1, "序列号", "PV42-S001", "缺失或重复", id="double-counted-unit"),
    pytest.param(REPLIES, 0, "版本", 4, "版本断档", id="missing-earlier-reply-revision"),
    pytest.param(REPLIES, 2, "交付凭证", None, "交付凭证", id="draft-final-reply"),
    pytest.param(REPLIES, 2, "交付状态", "失败", "已实际发出", id="failed-as-final-reply"),
    pytest.param(REPLIES, 2, "类型", "初步回复", "最终答复", id="preliminary-marked-as-final"),
    pytest.param(SUMMARY, 0, "客户确认凭证", None, "客户确认凭证", id="skipped-mandatory-confirmation"),
    pytest.param(SUMMARY, 0, "客户确认时间", "2026-12-01T14:00:00+08:00", "客户确认时间", id="approval-after-closure"),
    pytest.param(AUTHORIZATION, 0, "批准数量", 5, "授权数量超过申请", id="approval-exceeds-request"),
    pytest.param(SUMMARY, 0, "实收数量", 4, "签收凭证", id="requested-count-as-physical-receipts"),
    pytest.param(RECEIPTS, 0, "序列号", "PV42-OTHER", "序列号错配", id="wrong-serial"),
    pytest.param(RECEIPTS, 0, "签收凭证", None, "签收凭证", id="missing-actual-receipt"),
    pytest.param(RECEIPTS, 0, "收货范围", "异常收货", "异常依据", id="undocumented-receipt-exception"),
    pytest.param(ANALYSIS, 0, "序列号", "PV42-S004", "送检序列号", id="tested-unit-not-in-custody"),
    pytest.param(ANALYSIS, 0, "归责依据", None, "归责依据", id="unsubstantiated-supplier-responsibility"),
    pytest.param(DISPOSITION, 0, "执行凭证", None, "执行凭证", id="approval-without-execution"),
    pytest.param(DISPOSITION, 0, "序列号", "PV42-OTHER", "处置序列号", id="other-unit-disposition"),
    pytest.param(ACTIONS, 0, "问题来源", "OTHER-COMPLAINT", "其他问题", id="unrelated-corrective-action"),
    pytest.param(SUMMARY, 0, "结案依据", None, "结案依据", id="missing-closeout-basis"),
    pytest.param(SUMMARY, 0, "结案人", None, "结案人", id="missing-reviewer"),
])
def test_cq18_independent_reader_rejects_missing_or_mismatched_evidence(
    report_rows, tmp_path, sheet, row, field, value, reason,
):
    report_rows[sheet][row][field] = value
    path = tmp_path / "wrong.xlsx"
    save_workbook(path, report_rows)

    with pytest.raises(AssertionError, match=reason):
        check_workbook(path, document_no=COMPLAINT_NO, kind="客诉")


@pytest.fixture
async def closed_records(cq_case, report_rows):
    case = cq_case
    summary, = report_rows[SUMMARY]
    client = await case.db.get(Customer, UUID(case.customer_id))
    closed_at = datetime.fromisoformat(summary["结案时间"])
    complaint = await case.add_complaint(
        product_id=PRODUCT, batch_no=BATCH, impact_qty=4, defect_desc=summary["原始反馈"],
        status="closed", closed_at=closed_at, has_rma=True,
    )
    rma = await case.add_rma(
        complaint_id=complaint.complaint_id, product_id=PRODUCT, batch_no=BATCH, return_qty=3,
        responsibility="supplier", status="closed", closed_at=closed_at,
    )
    summary.update({
        "客户编号": client.customer_code, "工厂": case.factory_id, "产品线": case.product_line_code,
        "客诉单号": complaint.complaint_no, "RMA单号": rma.rma_no,
    })
    report_rows[AUTHORIZATION][0]["RMA单号"] = rma.rma_no
    report_rows[ACTIONS][0]["问题来源"] = complaint.complaint_no
    report_rows[ACTIONS][1]["问题来源"] = rma.rma_no
    # Seed independent evidence facts so the prospective export can reconstruct
    # actual receipts and sent versions even before their first-class models.
    for table_name, record_id, number, kind in [
        ("customer_complaints", complaint.complaint_id, complaint.complaint_no, "客诉"),
        ("rma_records", rma.rma_id, rma.rma_no, "RMA"),
    ]:
        for evidence_kind, evidence in report_rows.items():
            if evidence_kind == SUMMARY:
                evidence = [summary | {"类型": kind, "单号": number}]
            case.db.add(AuditLog(
                table_name=table_name, record_id=record_id, action="CLOSEOUT_EVIDENCE_RECORDED",
                changed_fields={"category": evidence_kind, "records": evidence},
                operated_by=case.manager_id, factory_id=UUID(case.factory_id),
            ))
    await case.db.flush()
    return complaint, rma, client


@pytest.mark.requires_db
@pytest.mark.parametrize("kind", ["客诉", "RMA"])
async def test_cq18_real_export_contains_formal_scope_and_recomputable_facts(cq_case, closed_records, kind):
    complaint, rma, client = closed_records
    if kind == "客诉":
        detail_path, number = f"/api/customer-complaints/{complaint.complaint_id}", complaint.complaint_no
    else:
        detail_path, number = f"/api/rma-records/{rma.rma_id}", rma.rma_no

    detail = await cq_case.api.get(detail_path, headers=cq_case.viewer)
    assert detail.is_success and detail.json()["status"] == "closed", detail.text
    # Provisional route for formal exports. Both owner and denied-scope calls
    # go through the real application, with no replacement export handler.
    path = f"{detail_path}/closeout-report"
    reply = await cq_case.api.get(path, headers=cq_case.viewer, params={"format": "xlsx"})
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    assert reply.headers["content-type"].split(";", 1)[0] == EXPORT_MIME
    assert "attachment" in reply.headers["content-disposition"]
    data = check_workbook(BytesIO(reply.content), document_no=number, kind=kind)
    summary, = data[SUMMARY]
    factory = await cq_case.db.get(Factory, UUID(cq_case.factory_id))
    assert summary["工厂"] in {cq_case.factory_id, factory.code, factory.name}
    assert (summary["客户编号"], summary["产品线"], summary["料号"], summary["制造批"], summary["版本"]) == (
        client.customer_code, cq_case.product_line_code, PRODUCT, BATCH, "B",
    )
    assert (summary["客诉单号"], summary["RMA单号"], summary["确认不合格数"]) == (
        complaint.complaint_no, rma.rma_no, 4,
    )
    assert {row["签收凭证"] for row in data[RECEIPTS]} == {"POD-001", "POD-002"}
    assert summary["结案人"] == "周敏" and summary["客户确认凭证"] == "客户签核 C-A-APPROVED-02"
    for headers in (cq_case.other_line, cq_case.other_factory):
        denied = await cq_case.api.get(path, headers=headers, params={"format": "xlsx"})
        assert denied.status_code in {403, 404} and EXPORT_MIME not in denied.headers.get("content-type", "")


@pytest.mark.requires_db
async def test_cq18_exports_current_standalone_complaint_with_actual_confirmed_shipments(cq_case):
    case = cq_case
    registered = complaint_cases.ok(await complaint_cases.create(case))
    from app.models.customer_quality import CustomerComplaint
    complaint = await case.db.get(CustomerComplaint, UUID(registered["complaint_id"]))
    shipment = await case.add_shipment(destination=complaint_cases.SITE)
    serials = complaint_cases.SERIALS
    complaint_cases.ok(await complaint_cases.update(
        case, complaint, actor=case.manager, impact_qty=len(serials), confirmed_serial_numbers=serials,
        confirmation_evidence_ref="LAB-CQ18-001", confirmed_shipment_ids={serial: str(shipment.shipment_id) for serial in serials},
    ))
    complaint_cases.ok(await complaint_cases.post_action(case, complaint, "start-investigation", actor=case.engineer))
    complaint_cases.ok(await complaint_cases.post_action(
        case, complaint, "replies", stage="preliminary", version=1, text="保留已记录的初步调查结果",
        recipient_customer_id=case.customer_id, delivery_status="draft",
    ))
    packet = complaint_cases.closure_packet(closure_basis="=1+1")
    await complaint_cases.record_closure_packet(case, complaint, packet)
    complaint_cases.ok(await complaint_cases.post_action(case, complaint, "mark-responded"))
    complaint_cases.ok(await complaint_cases.post_action(case, complaint, "close", **packet))
    reply = await case.api.get(f"{complaint_cases.detail_url(complaint)}/closeout-report", headers=case.viewer)
    assert reply.is_success, reply.text
    data = check_workbook(BytesIO(reply.content), document_no=complaint.complaint_no, kind="客诉")
    assert data[SUMMARY][0]["结案依据"] == "=1+1"
    assert {unit["发运单号"] for unit in data[UNITS]} == {str(shipment.shipment_id)}


@pytest.mark.requires_db
async def test_cq18_exports_current_standalone_rma_from_actual_workflow(cq_case):
    case = cq_case
    opened = await rma_cases.create(case, customer_site="客户 A 苏州收货点")
    rma_cases.require_ok(opened)
    from app.models.customer_quality import RMARecord
    rma = await case.db.get(RMARecord, UUID(opened.json()["rma_id"]))
    await rma_cases.authorize(case, rma, authorized_qty=1, serial_numbers=[rma_cases.SERIALS[0]])
    await rma_cases.receive(case, rma, "RCPT-CQ18-01", rma_cases.SERIALS[:1])
    path = rma_cases.path_for(rma)
    rma_cases.require_ok(await case.api.post(f"{path}/start-analysis", headers=case.engineer))
    report = await rma_cases.record_analysis(case, rma)
    await rma_cases.record_responsibility(case, rma, "internal", "已核对装配记录", analysis_id=report["analysis_id"])
    rma_cases.require_ok(await case.api.post(f"{path}/mark-action-pending", headers=case.engineer))
    await rma_cases.approve_disposition(case, rma, "DSP-CQ18-01", "scrap", rma_cases.SERIALS[:1])
    rma_cases.require_ok(await rma_cases.execute_disposition(case, rma, "DSP-CQ18-01", "scrap", rma_cases.SERIALS[:1], "WH-CQ18-01"))
    rma_cases.require_ok(await case.api.post(f"{path}/close", headers=case.manager, json={"conclusion": "已核对实际执行证据"}))
    reply = await case.api.get(f"{path}/closeout-report", headers=case.viewer)
    assert reply.is_success, reply.text
    data = check_workbook(BytesIO(reply.content), document_no=rma.rma_no, kind="RMA")
    assert data[RECEIPTS][0]["签收凭证"] == "RCPT-CQ18-01"
    assert data[DISPOSITION][0]["执行凭证"] == "WH-CQ18-01"



@pytest.mark.requires_db
async def test_cq18_export_denied_when_archived_corrective_source_is_hidden(cq_case, closed_records):
    from sqlalchemy import select, update

    from app.core.permissions import Module, PermissionLevel
    from app.models.role import RolePermission
    from app.models.user import User

    complaint, rma, _ = closed_records
    role = select(User.role_id).where(User.user_id == cq_case.engineer_id).scalar_subquery()
    await cq_case.db.execute(update(RolePermission).where(
        RolePermission.role_id == role, RolePermission.module == Module.CAPA,
    ).values(permission_level=PermissionLevel.NONE))
    for path in (f"/api/customer-complaints/{complaint.complaint_id}", f"/api/rma-records/{rma.rma_id}"):
        response = await cq_case.api.get(path + "/closeout-report", headers=cq_case.engineer)
        assert response.status_code == 404 and "8D-PV42-01" not in response.text


@pytest.mark.requires_db
@pytest.mark.parametrize("resource", ["customer-complaints", "rma-records"])
async def test_cq18_report_requires_slot_before_lookup(cq_case, resource):
    from uuid import uuid4

    from app.services.excel_jobs import excel_slot

    path = f"/api/{resource}/{uuid4()}/closeout-report"
    with excel_slot(cq_case.engineer_id):
        busy = await cq_case.api.get(path, headers=cq_case.engineer)
    assert busy.status_code == 429 and busy.json()["detail"] == "EXCEL_BUSY"
    assert busy.headers["Retry-After"] == "5"
    assert (await cq_case.api.get(path, headers=cq_case.engineer)).status_code == 404


@pytest.mark.requires_db
@pytest.mark.parametrize("limit", ["archive", "related", "bytes", "expanded"])
async def test_cq18_report_rejects_excess_evidence(cq_case, closed_records, monkeypatch, limit):
    from app.api import customer_quality
    from app.services import excel_jobs
    from app.services.report_budget import ReportBudget

    complaint, rma, _ = closed_records
    if limit == "archive":
        # The three source entities and one row per archived category fit, but their nested records do not.
        monkeypatch.setattr(customer_quality, "ReportBudget", lambda: ReportBudget(rows=3 + len(HEADERS)))
    elif limit == "related":
        rma.workflow_evidence = {"receipts": [{"units": [{}] * 60}]}
        await cq_case.db.flush()
        monkeypatch.setattr(customer_quality, "ReportBudget", lambda: ReportBudget(rows=50))
    elif limit == "bytes":
        monkeypatch.setattr(customer_quality, "ReportBudget", lambda: ReportBudget(size=1))
    else:
        monkeypatch.setattr(excel_jobs, "MAX_EXPORT_ROWS", 6)
    response = await cq_case.api.get(
        f"/api/customer-complaints/{complaint.complaint_id}/closeout-report", headers=cq_case.viewer,
    )
    assert response.status_code == 422, response.text
    expected = "EXCEL_EXPORT_LIMIT" if limit == "expanded" else "REPORT_LIMIT"
    assert response.json()["detail"] == expected
