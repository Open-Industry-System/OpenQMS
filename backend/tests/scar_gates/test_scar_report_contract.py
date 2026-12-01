"""SCAR-16 file proof and the independent reference workbook reader."""

import json
from datetime import date
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from openpyxl import Workbook

from app.models.audit import AuditLog
from app.models.user import User
from tests.scar_gates.scar_workbook_gate import (
    ACTION,
    CONTAINMENT,
    DEADLINES,
    KEY,
    LINKS,
    RESULTS,
    REVISIONS,
    SUMMARY,
    check_workbook,
)

SCAR_NO = "SCAR-PV42-L1120"
FIXTURE = Path(__file__).parent / "fixtures" / "pv42-scar-report.json"


@pytest.fixture
def report_rows():
    return json.loads(FIXTURE.read_text())


def save_report(file, tables, *, backwards=False):
    book = Workbook()
    book.remove(book.active)
    try:
        for name, rows in tables.items():
            sheet = book.create_sheet(name)
            for values in rows:
                sheet.append(list(reversed(values)) if backwards else values)
        book.save(file)
    finally:
        book.close()


@pytest.mark.parametrize("backwards", [False, True])
def test_scar16_independent_report_can_recompute_closure(report_rows, tmp_path, backwards):
    output = tmp_path / "report.xlsx"
    save_report(output, report_rows, backwards=backwards)
    verified = check_workbook(output, scar_no=SCAR_NO)
    summary, = verified[SUMMARY]
    assert summary["当前状态"] == "已关闭" and summary["关闭人"] == "周敏"
    assert sum(line["实抽数"] for line in verified[RESULTS]) == 240
    assert [(line["实际数量"], line["合规数"], line["报废数"]) for line in verified[CONTAINMENT]] == [(500, 498, 2)]


def test_scar16_in_progress_file_identifies_pending_evidence(report_rows, tmp_path):
    headlines, summary = report_rows[SUMMARY]
    for field in ("关闭人", "关闭时间", "关闭结论"):
        summary[headlines.index(field)] = None
    summary[headlines.index("当前状态")] = "待验证"
    summary[headlines.index("待补证据")] = "仍缺第三批验证记录"
    report_rows[RESULTS].pop()
    report_rows[DEADLINES][-1][-1] = None
    output = tmp_path / "verification-pending.xlsx"
    save_report(output, report_rows)
    verified = check_workbook(output, scar_no=SCAR_NO)
    assert verified[SUMMARY][0]["待补证据"] == "仍缺第三批验证记录"


@pytest.mark.parametrize(("sheet", "index", "field", "value", "reason"), [
    (RESULTS, 2, None, None, "缺少独立后续批次"),
    (RESULTS, 2, "制造批", "L1121", "缺少独立后续批次"),
    (RESULTS, 2, "制造批", "L1120", "原不合格批"),
    (RESULTS, 2, "制造地点", "无锡制造点", "验证范围不一致"),
    (RESULTS, 2, "物料版本", "A", "验证范围不一致"),
    (RESULTS, 2, "计划版本", 2, "另一验证计划"),
    (RESULTS, 2, "验证日期", "2026-11-25", "超出批准窗口"),
    (RESULTS, 2, "实抽数", 79, "未达到关闭条件"),
    (RESULTS, 2, "超差数", 1, "未达到关闭条件"),
    (RESULTS, 2, "首件记录", None, "首件记录"),
    (SUMMARY, 1, "采纳回复版本", 1, "旧版供应商回复"),
    (SUMMARY, 1, "当前状态", "处理中", "未关闭单据含本轮关闭结论"),
    (SUMMARY, 1, "关闭时间", "2026-11-22T16:00:00+08:00", "时间晚于关闭"),
    (REVISIONS, 3, "录入人员", " ", "录入人员"),
    (CONTAINMENT, 1, "合规数", 497, "遏制数量无法对账"),
    (DEADLINES, 2, "截止时间", None, "截止时间"),
    (ACTION, 2, None, None, "缺少发生原因或流出原因"),
    (ACTION, 2, "实施证据", None, "实施证据"),
    (LINKS, 4, None, None, "复发报告缺少原整改链接"),
])
def test_scar16_reader_rejects_incomplete_or_contradictory_evidence(report_rows, tmp_path, sheet, index, field, value, reason):
    if field is None:
        report_rows[sheet].pop(index)
    else:
        report_rows[sheet][index][report_rows[sheet][0].index(field)] = value
    output = tmp_path / "corrupt.xlsx"
    save_report(output, report_rows)
    with pytest.raises(AssertionError, match=reason):
        check_workbook(output, scar_no=SCAR_NO)


@pytest.mark.requires_db
async def test_scar16_formal_report_reproduces_receipt_actions_effectiveness_and_provenance(scar_case, report_rows):
    source = await scar_case.add_inspection()
    capa = await scar_case.add_capa()
    original = await scar_case.add_scar(status="closed", closed_date=date(2026, 10, 22))
    issue = await scar_case.add_scar(
        status="closed", source_type="iqc", source_id=source.inspection_id, capa_ref_id=capa.report_id,
        supplier_response="换定位销并执行换模首件检查", resolution_summary="三个后续批次验证通过",
        closed_date=date(2026, 11, 23),
    )
    capa.scar_ref_id = issue.scar_id
    factory_id = UUID(scar_case.factory_id)
    # The evidence tables in the approved acceptance workbook are not yet
    # backed by module records. Seed their raw evidence as audit events until
    # the underlying stage/validation storage and export endpoint are defined.
    for sheet, values in report_rows.items():
        if sheet in {SUMMARY, LINKS}:
            continue
        fields, *evidence = values
        for entry in evidence:
            record = dict(zip(fields[1:], entry[1:], strict=True))
            scar_case.db.add(AuditLog(
                table_name="supplier_scars", record_id=issue.scar_id, action="SCAR_EVIDENCE_RECORDED",
                changed_fields={"evidence_type": sheet, "evidence": record}, operated_by=scar_case.manager_id,
                factory_id=factory_id,
            ))
    scar_case.db.add(AuditLog(
        table_name="supplier_scars", record_id=issue.scar_id, action="SCAR_RECURRENCE_LINKED",
        changed_fields={"original_scar_id": str(original.scar_id)}, operated_by=scar_case.manager_id,
        factory_id=factory_id,
    ))
    await scar_case.db.flush()

    # This path is provisional, and intentionally uses the real ASGI client.
    path = f"/api/scars/{issue.scar_id}/report"
    reply = await scar_case.api.get(path, headers=scar_case.viewer, params={"format": "xlsx"})
    assert reply.is_success, f"HTTP {reply.status_code}: {reply.text}"
    assert reply.headers["content-type"].split(";", 1)[0] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert "attachment" in reply.headers["content-disposition"]
    with BytesIO(reply.content) as data:
        report = check_workbook(data, scar_no=issue.scar_no)
    summary, = report[SUMMARY]
    assert (summary[KEY], summary["供应商编号"], summary["料号"], summary["制造批"]) == (
        issue.scar_no, scar_case.supplier_no, source.part_no, source.lot_no,
    )
    assert summary["制造地点"] == "苏州制造点"
    assert summary["接收工厂"] in {scar_case.factory_id, "苏州接收工厂"}
    assert summary["产品线"] in {scar_case.product_line_code, "泵阀线"}
    assert summary["物料版本"] == "B"
    reviewer = await scar_case.db.get(User, scar_case.manager_id)
    assert summary["关闭人"] in {str(scar_case.manager_id), reviewer.display_name}
    assert summary["关闭结论"] == issue.resolution_summary
    assert {line["单据号"] for line in report[LINKS]} >= {source.inspection_no, capa.document_no, original.scar_no}
    assert {line["制造批"] for line in report[RESULTS]} == {"L1121", "L1122", "L1123"}
    assert sum(line["实抽数"] for line in report[RESULTS]) == 240
    for denied in (scar_case.other_line, scar_case.other_factory, scar_case.supplier_contact):
        forbidden = await scar_case.api.get(path, headers=denied, params={"format": "xlsx"})
        assert forbidden.status_code in {403, 404}, forbidden.status_code
        assert "spreadsheetml" not in forbidden.headers.get("content-type", "")
