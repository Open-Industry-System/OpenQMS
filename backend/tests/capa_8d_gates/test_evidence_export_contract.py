"""8D-20 tests real PPT, proposed XLSX download, and independent evidence review."""

from datetime import UTC, date, datetime
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from openpyxl import Workbook
from pptx import Presentation

from app.models.audit import AuditLog
from app.models.capa import CapaPptExport, CapaRootCauseVerification
from app.models.capa_d3 import CapaD3Execution, CapaD3ImpactReport, CapaD3ImportRun
from tests.capa_8d_gates.evidence_workbook_gate import HEADERS, check_workbook

NUMBER = "8D-PV42-L1120"
LOT = "L1120"
CLOSURE_VERSION = "V2"
FACTORY = "苏州工厂"
LINE = "泵阀线"
CAUSE = "模具定位销磨损造成错模"
ESCAPE = "换模后没有执行首件外径检查"
IMPLEMENTED = date(2026, 11, 18)
APPROVED = date(2026, 11, 26)
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def reference_rows():
    return {
        "结案": [[NUMBER, FACTORY, LINE, "OR-PV42", "B", LOT, "已关闭", CLOSURE_VERSION, "周敏",
                APPROVED, date(2026, 11, 27), 3, 80, 0]],
        "阶段": [[f"D{index}", value] for index, value in enumerate((
            "林艳牵头，周敏复核", "500 件抽检 80 件，2 件外径超差", "隔离并全数分选",
            f"{CAUSE}，{ESCAPE}", "更换定位销并加入首件检查", "3 个独立后续批次达标",
            "更新 PFMEA 和控制计划", "周敏批准结案",
        ), 1)],
        "遏制": [[LOT, FACTORY, LINE, 500, 498, 2, 0, "L1120 隔离、分选与报废记录"]],
        "根因": [["R1", "发生", CAUSE, "通过", "复现实验 PV42-RC1"],
               ["R2", "漏检", ESCAPE, "通过", "首件检查原始记录 PV42-RC2"],
               ["R3", "发生", "量具偏差", "不通过", "量具核对 PV42-RC3"]],
        "措施": [["A1", "R1", "更换定位销", "林艳", IMPLEMENTED, "工装点检 PV42-A1"],
               ["A2", "R2", "加入换模首件外径检查", "林艳", IMPLEMENTED, "现场检查表 PV42-A2"]],
        "验证": [[f"PV42-VB{index}", FACTORY, LINE, "B", date(2026, 11, 20 + index), 80, 0,
                diameter, 41.95, 42.05, f"首件记录 PV42-D6-{index}"]
               for index, diameter in enumerate((41.99, 42.01, 42.0), 1)],
        "关联": [["PFMEA", "PFMEA-PV42", "V2", "已生效"], ["控制计划", "CP-PV42", "V2", "已生效"],
               ["SCAR", "SCAR-PV42", "V1", "跟进中"]],
    }


def workbook_for(records, *, reverse_headers=False):
    book = Workbook()
    book.remove(book.active)
    for name, headers in HEADERS.items():
        sheet = book.create_sheet(name)
        sheet.append(headers[::-1] if reverse_headers else headers)
        for row in records[name]:
            sheet.append(row[::-1] if reverse_headers else row)
    output = BytesIO()
    book.save(output)
    book.close()
    output.seek(0)
    return output


def test_8d20_offline_closed_evidence_is_readable_and_recalculable(reference_rows):
    data = check_workbook(workbook_for(reference_rows, reverse_headers=True), report_number=NUMBER,
                          lot=LOT, closure_version=CLOSURE_VERSION)
    containment, = data["遏制"]
    assert containment["隔离量"] == containment["分选合格量"] + containment["报废量"] == 500
    assert sum(record["样本量"] for record in data["验证"]) == 240
    assert [row["结论"] for row in data["根因"] if row["验证结果"] == "通过"] == [CAUSE, ESCAPE]
    assert {row["单号"] for row in data["关联"]} == {"PFMEA-PV42", "CP-PV42", "SCAR-PV42"}


@pytest.mark.parametrize("sheet,row,column,replacement,expected", [
    ("结案", 0, 7, "V1", "关闭版本不符"),
    ("结案", 0, 6, "待审批", "缺少正式结案依据"),
    ("结案", 0, 8, None, "缺少正式结案依据"),
    ("阶段", 7, None, None, "D1至D8阶段不完整"),
    ("遏制", 0, 4, 499, "遏制数量或凭据不一致"),
    ("遏制", 0, 1, "无锡工厂", "遏制记录超出厂线范围"),
    ("措施", 1, 1, "R3", "措施与已验证根因不对应"),
    ("验证", 2, None, None, "独立验证批次不足或重复"),
    ("验证", 2, 0, "PV42-VB1", "独立验证批次不足或重复"),
    ("验证", 2, 2, "其他产线", "验证厂线或料号版本不一致"),
    ("验证", 2, 3, "A", "验证厂线或料号版本不一致"),
    ("验证", 2, 4, date(2026, 11, 17), "验证日期超出"),
    ("验证", 2, 6, 1, "验证样本量或超差数"),
    ("验证", 2, 7, None, "验证批次缺少实测或凭据"),
    ("验证", 2, 7, 42.10, "首件实测外径不符合规格"),
    ("关联", 0, 2, None, "关联记录缺少版本或状态"),
])
def test_8d20_offline_rejects_corrupt_or_stale_evidence(reference_rows, sheet, row, column, replacement, expected):
    if column is None:
        reference_rows[sheet].pop(row)
    else:
        reference_rows[sheet][row][column] = replacement
    with pytest.raises(ValueError, match=expected):
        check_workbook(workbook_for(reference_rows), report_number=NUMBER, lot=LOT, closure_version=CLOSURE_VERSION)


@pytest.fixture
async def formal_report(eightd_case, reference_rows):
    texts = {phase: value for phase, value in reference_rows["阶段"]}
    report = await eightd_case.add_report(
        document_no=NUMBER, status="D8_CLOSURE", d1_team=[{"name": "林艳", "role": "负责人"}],
        d2_description=f"{LOT} {texts['D2']}", d3_interim=f"{LOT} 隔离 500 件，合格 498 件，2 件报废",
        d4_root_cause=texts["D4"], d5_correction=texts["D5"], d6_verification=texts["D6"],
        d7_prevention=texts["D7"], d8_closure=texts["D8"],
    )
    eightd_case.db.add(AuditLog(
        table_name="capa_eightd", record_id=report.report_id, action="D8_APPROVED", operated_by=eightd_case.manager_id,
        changed_fields={"new_status": "D8_CLOSURE", "closure_version": CLOSURE_VERSION, "approved_at": APPROVED.isoformat()},
    ))
    await eightd_case.db.flush()
    return report


@pytest.mark.requires_db
async def test_8d20_actual_ppt_contains_eight_steps_and_saved_facts(eightd_case, formal_workbook_evidence):
    case = eightd_case
    report = formal_workbook_evidence
    response = await case.api.post(f"/api/capa/{report.report_id}/ppt-export", headers=case.engineer)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].split(";")[0] == PPTX_MIME
    deck = Presentation(BytesIO(response.content))
    pages = ["\n".join(shape.text for shape in slide.shapes if shape.has_text_frame) for slide in deck.slides]
    assert len(pages) >= 11 and NUMBER in pages[0]
    for number in range(1, 9):
        assert any(page.startswith(f"D{number} ") for page in pages), f"PPT 缺少 D{number}"
    for phrase in (LOT, "500 件", CAUSE, "3 个独立后续批次", "周敏批准结案", "复现实验 PV42-RC1"):
        assert any(phrase in page for page in pages), f"PPT 缺少 {phrase}"
    metadata = await case.db.get(CapaPptExport, UUID(response.headers["x-ppt-export-id"]))
    assert metadata.capa_id == report.report_id and metadata.generated_by == case.engineer_id


@pytest.fixture
async def formal_workbook_evidence(eightd_case, formal_report, reference_rows):
    case, report = eightd_case, formal_report
    now = datetime(2026, 11, 17, tzinfo=UTC)
    run = CapaD3ImportRun(
        capa_id=report.report_id, factory_id=report.factory_id, imported_by=case.engineer_id,
        status="completed", is_current=True, completed_at=now,
        analysis_context={"source_scope_version": 1, "product_line_code": report.product_line_code},
    )
    case.db.add(run)
    await case.db.flush()
    impact = CapaD3ImpactReport(
        run_id=run.run_id, factory_id=report.factory_id, generated_by=case.engineer_id,
        status="done", is_current=True, completed_at=now, llm_available=True,
        batches=[], impact_qty={"inventory": [{"qty": 500, "unit": "pcs"}]}, customer_impact=[],
        time_window={}, risk_level="high", risk_floor="high", risk_explanation="围堵后复核",
    )
    case.db.add(impact)
    await case.db.flush()
    case.db.add(CapaD3Execution(
        report_id=impact.report_id, factory_id=report.factory_id, executed_by=case.engineer_id,
        source="manual", measure_text="隔离、分选和报废复核", result_status="completed",
        evidence_refs=[{"lot_no": LOT, "isolated_qty": 500, "sorted_conforming": 498, "scrapped": 2,
                        "url": "/evidence/PV42-D3"}],
    ))
    cause_ids = {}
    for identifier, kind, cause, result, receipt in reference_rows["根因"]:
        cause_ids[identifier] = uuid4()
        passed = result == "通过"
        case.db.add(CapaRootCauseVerification(
            verification_id=cause_ids[identifier], capa_id=report.report_id, factory_id=report.factory_id,
            root_cause_text=cause, method="measurement", is_verified=passed, verified_by=case.engineer_id,
            conclusion="passed" if passed else "failed",
            evidence_attachments=[{"cause_type": "occurrence" if kind == "发生" else "escape", "reference": receipt}],
        ))
    report.gate_evidence = {
        "lot_no": LOT, "part_no": "OR-PV42", "part_revision": "B",
        "corrective_actions": [
            {"action_id": str(uuid4()), "verification_id": str(cause_ids[cause]), "description": action,
             "owner_id": str(case.engineer_id)}
            for _, cause, action, _, _, _ in reference_rows["措施"]
        ],
        "effectiveness_verifications": [{
            "result": "passed", "implemented_at": IMPLEMENTED.isoformat(),
            "implementation_references": [row[-1] for row in reference_rows["措施"]],
            "criteria": {"minimum_lots": 3, "minimum_sample_per_lot": 80, "max_nonconforming_per_lot": 0,
                         "diameter_lower_mm": 41.95, "diameter_upper_mm": 42.05},
            "lots": [
                {"lot_no": lot, "spec_revision": revision, "measured_at": measured.isoformat(), "sample_qty": samples,
                 "nonconforming_qty": defects, "first_article_diameter_mm": diameter, "reference": receipt}
                for lot, _, _, revision, measured, samples, defects, diameter, _, _, receipt in reference_rows["验证"]
            ],
        }],
    }
    await case.db.flush()
    return report


@pytest.mark.requires_db
@pytest.mark.parametrize("scope", [{}, {"source_scope_version": 1, "product_line_code": "OTHER"}])
async def test_8d20_evidence_export_rejects_unverified_d3_run(eightd_case, formal_workbook_evidence, scope):
    from sqlalchemy import update

    case, report = eightd_case, formal_workbook_evidence
    await case.db.execute(update(CapaD3ImportRun).where(
        CapaD3ImportRun.capa_id == report.report_id
    ).values(analysis_context=scope))
    response = await case.api.get(f"/api/capa/{report.report_id}/evidence-export", headers=case.engineer)
    assert response.status_code == 409
    assert "遏制数量" in response.json()["detail"]


@pytest.mark.requires_db
async def test_8d20_product_excel_export_matches_formal_closure(eightd_case, formal_workbook_evidence):
    case = eightd_case
    response = await case.api.get(f"/api/capa/{formal_workbook_evidence.report_id}/evidence-export", headers=case.engineer)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].split(";")[0] == XLSX_MIME
    assert ".xlsx" in response.headers.get("content-disposition", "")
    evidence = check_workbook(BytesIO(response.content), report_number=NUMBER, lot=LOT, closure_version=CLOSURE_VERSION)
    assert evidence["结案"][0]["工厂"] in {FACTORY, case.factory_id}
    assert evidence["结案"][0]["产品线"] in {LINE, case.product_line_code}
    assert evidence["遏制"][0]["隔离量"] == 500
    assert len(evidence["验证"]) == 3
    for sheet, name in (("结案", "审批日期"), ("结案", "生成日期"), ("措施", "实施日期"), ("验证", "日期")):
        assert isinstance(evidence[sheet][0][name], datetime)


@pytest.mark.requires_db
async def test_8d20_manual_actions_supply_d5_without_retyping_summary(eightd_case, formal_workbook_evidence):
    from app.services.capa_ppt_service import generate_content

    case, report = eightd_case, formal_workbook_evidence
    report.d5_correction = None
    await case.db.flush()
    response = await case.api.get(f"/api/capa/{report.report_id}/evidence-export", headers=case.engineer)
    assert response.status_code == 200, response.text
    evidence = check_workbook(BytesIO(response.content), report_number=NUMBER, lot=LOT, closure_version=CLOSURE_VERSION)
    summary = next(row["摘要"] for row in evidence["阶段"] if row["阶段"] == "D5")
    content = await generate_content(case.db, report.report_id)
    assert content.pages[5].sections[0]["value"] == summary
    assert summary.splitlines() == [row["措施"] for row in evidence["措施"]]


@pytest.mark.requires_db
@pytest.mark.parametrize("limit", ["busy", "bytes", "lots", "containment", "attachments", "expanded"])
async def test_8d20_evidence_export_bounded_before_worker(eightd_case, formal_workbook_evidence, monkeypatch, limit):
    from sqlalchemy import select, update

    from app.services import capa_evidence_export, excel_jobs, report_budget
    from app.services.report_budget import ReportBudget

    async def unexpected(*args, **kwargs):
        pytest.fail("rejected 8D export must not start the worker")

    monkeypatch.setattr(excel_jobs, "_run", unexpected)
    case, report = eightd_case, formal_workbook_evidence
    path = f"/api/capa/{report.report_id}/evidence-export"
    if limit == "busy":
        with excel_jobs.excel_slot(case.engineer_id):
            response = await case.api.get(path, headers=case.engineer)
        assert response.status_code == 429 and response.headers["retry-after"] == "5"
        return
    if limit == "bytes":
        monkeypatch.setattr(report_budget, "ReportBudget", lambda: ReportBudget(size=64))
    elif limit == "expanded":
        monkeypatch.setattr(capa_evidence_export, "MAX_EXPORT_ROWS", 12)
    else:
        # Many tiny evidence entries fit the byte cap but exceed the shared row budget.
        extra = [{}] * capa_evidence_export.MAX_EXPORT_ROWS
        if limit == "lots":
            verification = report.gate_evidence["effectiveness_verifications"][0]
            report.gate_evidence = {**report.gate_evidence, "effectiveness_verifications": [{**verification, "lots": extra}]}
            await case.db.flush()
        elif limit == "containment":
            await case.db.execute(update(CapaD3Execution).where(CapaD3Execution.report_id.in_(
                select(CapaD3ImpactReport.report_id).join(
                    CapaD3ImportRun, CapaD3ImportRun.run_id == CapaD3ImpactReport.run_id,
                ).where(CapaD3ImportRun.capa_id == report.report_id),
            )).values(evidence_refs=extra))
        else:
            await case.db.execute(update(CapaRootCauseVerification).where(
                CapaRootCauseVerification.capa_id == report.report_id,
            ).values(evidence_attachments=extra))
    response = await case.api.get(path, headers=case.engineer)
    assert response.status_code == 422 and response.json()["detail"] == "REPORT_LIMIT", response.text


@pytest.mark.requires_db
async def test_8d20_rechecks_linked_document_scope_after_worker(eightd_case, formal_workbook_evidence, monkeypatch):
    from sqlalchemy import select, update

    from app.models.fmea import FMEADocument
    from app.services import capa_evidence_export

    case, report = eightd_case, formal_workbook_evidence
    fmea = FMEADocument(document_no="PFMEA-V2", title="PFMEA", product_line_code=report.product_line_code,
                        factory_id=report.factory_id)
    case.db.add(fmea)
    await case.db.flush()
    approval = await case.db.scalar(select(AuditLog).where(
        AuditLog.record_id == report.report_id, AuditLog.action == "D8_APPROVED",
    ))
    approval.changed_fields = {**approval.changed_fields, "documents": [
        {"doc_type": "fmea", "doc_id": str(fmea.fmea_id), "version_after_id": "V2"},
    ]}
    await case.db.flush()
    rendered = []

    async def move_after_render(sheets, **kwargs):
        rendered.extend(sheets["关联"][1:])
        await case.db.execute(update(FMEADocument).where(FMEADocument.fmea_id == fmea.fmea_id)
                              .values(product_line_code=case.other_line_code))
        return b"must not be returned"

    monkeypatch.setattr(capa_evidence_export, "write_workbook", move_after_render)
    response = await case.api.get(f"/api/capa/{report.report_id}/evidence-export", headers=case.engineer)
    assert rendered == [["FMEA", "PFMEA-V2", "V2", "结案时已审核"]]
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
