"""MR-18 tests native report export and independently reads formal Excel evidence."""

from datetime import date, datetime
from io import BytesIO

import pytest
from openpyxl import Workbook

from app.schemas.management_review import ReviewOutputResponse
from tests.management_review_gates.evidence_workbook_gate import HEADERS, check_workbook
from tests.management_review_gates.test_report_contract import checked, input_snapshot, report_content, review_path

NUMBER = "MR-2026-Q4"
FACTORY = "苏州工厂"
LINE = "泵阀线"
SNAPSHOT = "MR-INPUT-01"
SIGNED = datetime(2026, 12, 8, 10)
EXPECTED_INPUTS = {"QG-2026-014", "CUSTOMER-PPM", "AUD-2026-011", "WARRANTY"}
ACTION_ID = "ACT-MR-Q4-01"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def evidence():
    return {
        "评审": [[NUMBER, 1, SNAPSHOT, FACTORY, LINE, date(2026, 10, 1), date(2026, 11, 30),
                 datetime(2026, 11, 30, 23, 59), SIGNED, "周敏", "会中确认供应商整改和夜班补审。"]],
        "输入": [
            ["QG-2026-014", "来料批次合格率", SNAPSHOT, FACTORY, LINE, "已有数据", 48, 50, "%", 96,
             "首次质量判定", "QG-2026-014 v1 / IQC-L1120", "目标 98%，复检不重复计入"],
            ["CUSTOMER-PPM", "客户零公里绩效", SNAPSHOT, FACTORY, LINE, "已有数据", 5, 1000, "PPM", 5000,
             "已确认独立不合格件／实际发运", "客户台账 v1 / 发运台账 v2", "样例客户目标 1,000 PPM"],
            ["AUD-2026-011", "内部审核", SNAPSHOT, FACTORY, LINE, "部分数据", None, None, "项", None,
             "实际覆盖", "AUD-2026-011 v1 / IA-F01", "夜班待补审，重大项待验证"],
            ["WARRANTY", "已确认保修失效", SNAPSHOT, FACTORY, LINE, "已有数据", None, None, "件", 0,
             "已确认范围全量汇总", "11 月保修记录 v1", "已核对覆盖范围"],
            ["SUPPLIER", "供应商数据", SNAPSHOT, FACTORY, LINE, "查不到", None, None, "项", None,
             None, None, "非关键来源待补，林艳在 12 月 10 日补录"],
            ["NEW-FACILITY", "新设施制造可行性", SNAPSHOT, FACTORY, LINE, "不适用", None, None, "项", None,
             None, None, "周敏确认本期无新设施"],
        ],
        "结论": [["适宜性", "满足相关要求", "AUD-2026-011"], ["充分性", "需跟踪夜班补审", "AUD-2026-011"],
                 ["有效性", "来料表现需改善", "QG-2026-014"]],
        "决定": [["D1", "改进机会", "跟进 L1120 及已确认客户不合格", "CUSTOMER-PPM", ACTION_ID],
                 ["D2", "体系变更", "评估首件控制版本", "AUD-2026-011", None],
                 ["D3", "资源需求", "核对现有测量资源，暂未新增", "QG-2026-014", None]],
        "行动": [[ACTION_ID, FACTORY, LINE, "林艳", date(2026, 12, 18), "下期用同口径复核客户 PPM", "执行中", None]],
        "签核": [[1, SNAPSHOT, "周敏", SIGNED, "MR-SIGN-Q4-01"]],
    }


def workbook_file(evidence, *, reorder=False):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, columns in HEADERS.items():
        if name not in evidence:
            continue
        sheet = workbook.create_sheet(name)
        sheet.append(columns[::-1] if reorder else columns)
        for row in evidence[name]:
            sheet.append(row[::-1] if reorder else row)
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    stream.seek(0)
    return stream


def verify_evidence(evidence, *, reorder=False):
    return check_workbook(workbook_file(evidence, reorder=reorder), review_number=NUMBER, version=1,
                          expected_inputs=EXPECTED_INPUTS, expected_actions={ACTION_ID})


def test_mr18_offline_official_result_keeps_rate_ppm_and_open_action_reproducible(evidence):
    result = verify_evidence(evidence, reorder=True)
    numbers = {row["输入编号"]: row["实际值"] for row in result["输入"]}
    assert (numbers["QG-2026-014"], numbers["CUSTOMER-PPM"], numbers["WARRANTY"], numbers["SUPPLIER"]) == (96, 5000, 0, None)
    assert result["行动"][0]["状态"] == "执行中" and result["签核"][0]["签核人"] == "周敏"


def test_mr18_offline_verified_action_keeps_effectiveness_proof(evidence):
    evidence["行动"][0][-2:] = ["已验证", "下期客户 PPM：已确认 0 件，发运 1,200 件"]
    assert verify_evidence(evidence)["行动"][0]["验证依据"]


@pytest.mark.parametrize("sheet,row,column,value,reason", [
    ("评审", 0, "报告版本", 2, "报告编号或版本不匹配"),
    ("评审", 0, "截止时间", None, "评审范围、期间、数据版本或纪要缺失"),
    ("输入", 0, "数据版本", "MR-INPUT-02", "输入换成其他数据版本"),
    ("输入", 0, "分母", None, "比率缺少分子、分母或实际值"),
    ("输入", 1, "实际值", 5, "实绩按来源无法复算"),
    ("输入", 1, "工厂", "无锡工厂", "输入混入范围外厂线"),
    ("输入", 1, "产品线", "其他产品线", "输入混入范围外厂线"),
    ("输入", 3, "来源及版本", None, "已有数据缺来源或口径"),
    ("输入", 4, "实际值", 0, "查不到或不适用被写成实际零值"),
    ("输入", 5, "备注", None, "缺数、部分数据或不适用须说明"),
    ("结论", 0, "输入编号", "OTHER", "体系结论缺少依据"),
    ("决定", 1, "类别", "改进机会", "缺少三类评审决定的处置记录"),
    ("行动", 0, "状态", "已验证", "已关闭行动缺少效果验证依据"),
    ("签核", 0, "签核人", None, "缺少正式签核证据"),
    ("签核", 0, "数据版本", "MR-INPUT-02", "签核与选定报告或数据版本不一致"),
])
def test_mr18_offline_rejects_gaps_and_wrong_sources(evidence, sheet, row, column, value, reason):
    evidence[sheet][row][HEADERS[sheet].index(column)] = value
    with pytest.raises(ValueError, match=reason):
        verify_evidence(evidence)


def test_mr18_offline_does_not_accept_an_export_that_omits_an_open_action(evidence):
    evidence["行动"].clear()
    with pytest.raises(ValueError, match="缺少决定关联的行动"):
        verify_evidence(evidence)


async def seed_formal_report(case):
    original = report_content(case.line, label="十一月已签发历史版")
    latest = report_content(case.line, label="十二月当前版", snapshot_id="MR-INPUT-02")
    for report, version in ((original, SNAPSHOT), (latest, "MR-INPUT-02")):
        report["sections"][0]["data_snapshot"].update(unit="%", metric_basis="首次正式判定")
        report["sections"][1]["data_snapshot"].update(unit="项", metric_basis="实际审核与夜班覆盖", state="partial",
                                                      reason="夜班待补审")
        report["sections"].append({
            "key": "customer_satisfaction", "title": "顾客绩效", "source": "manual_input",
            "base_text": "本期已确认 5 件不合格，发运 1,000 件，实际 5,000 PPM。", "manual_text": "",
            "ai_analysis": "", "findings": ["顾客目标未达成"], "recommendations": ["执行书面措施计划"],
            "data_snapshot": {"source_id": "CUSTOMER-PPM", "snapshot_id": version, "numerator": 5,
                              "denominator": 1000, "actual_value": 5000, "unit": "PPM",
                              "metric_basis": "已确认独立不合格件／实际发运"},
        })
        report["meeting_minutes"] = "确认供应商整改、夜班补审与测量资源。"
        report["conclusions"] = [
            {"topic": "suitability", "finding": "当前体系适宜，继续核对夜班覆盖", "source_ids": ["AUD-2026-011"]},
            {"topic": "adequacy", "finding": "现有测量资源可用于验证", "source_ids": ["AUD-2026-011"]},
            {"topic": "effectiveness", "finding": "48／50，来料绩效待改善", "source_ids": ["QG-2026-014"]},
        ]
        report["decisions"] = [
            {"category": "improvement_opportunity", "reason": "跟进 L1120", "source_ids": ["QG-2026-014"], "action_required": True},
            {"category": "system_change", "reason": "以现有规则补审夜班", "source_ids": ["AUD-2026-011"], "action_required": False},
            {"category": "resource_need", "reason": "使用既有测量资源", "source_ids": ["AUD-2026-011"], "action_required": False},
        ]
    review = await case.add_review(doc_no=NUMBER, status="in_review", report_status="final", generated_report=latest)
    output = await case.add_output(review, status="in_progress", workflow_data={"verification_method": "核对后续首次判定批次"})
    for number, content, snapshot_id in ((1, original, SNAPSHOT), (2, latest, "MR-INPUT-02")):
        frozen = {
            "review_number": review.doc_no, "scope": {"factory_id": str(case.factory_id), "product_line_codes": [case.line]},
            "data_package": input_snapshot(case.line, snapshot_id=snapshot_id),
            "outputs": [ReviewOutputResponse.model_validate(output).model_dump(mode="json")],
        }
        await case.add_report(review, content, version_no=number, snapshot=frozen)
    return review, output


@pytest.mark.requires_db
async def test_mr18_current_markdown_can_be_read_offline(mr):
    review, _ = await seed_formal_report(mr)
    payload = checked(await mr.api.get(f"{review_path(review)}/report/export", headers=mr.chair))
    markdown = payload["markdown"]
    assert "十二月当前版" in markdown and "96%" in markdown and "5,000 PPM" in markdown
    assert "AUD-2026-011" in markdown and "夜班待补审" in markdown


@pytest.mark.requires_db
async def test_mr18_selected_old_markdown_uses_old_signed_report_not_current_data(mr):
    review, _ = await seed_formal_report(mr)
    response = await mr.api.get(f"{review_path(review)}/report/export", headers=mr.chair,
                                params={"format": "markdown", "version_no": 1})
    markdown = checked(response)["markdown"]
    assert "十一月已签发历史版" in markdown and "十二月当前版" not in markdown


@pytest.mark.requires_db
async def test_mr18_formal_download_cannot_export_an_unsigned_draft(mr):
    review = await mr.add_review(status="in_review", report_status="draft", generated_report=report_content(mr.line))
    response = await mr.api.get(f"{review_path(review)}/report/export", headers=mr.chair,
                                params={"format": "markdown", "version_no": 1})
    assert response.status_code in {400, 403, 404, 409, 422}, response.text


@pytest.mark.requires_db
async def test_mr18_formal_xlsx_replays_the_selected_report_and_open_action(mr):
    review, output = await seed_formal_report(mr)
    response = await mr.api.get(f"{review_path(review)}/report/export", headers=mr.chair,
                                params={"format": "xlsx", "version_no": 1})
    assert response.status_code == 200, response.text
    assert response.headers.get("content-type", "").split(";")[0] == XLSX_TYPE
    assert ".xlsx" in response.headers.get("content-disposition", "")
    official = check_workbook(BytesIO(response.content), review_number=NUMBER, version=1,
                              expected_inputs={"QG-2026-014", "AUD-2026-011", "CUSTOMER-PPM"},
                              expected_actions={str(output.output_id)})
    assert official["评审"][0]["数据版本"] == SNAPSHOT
    assert official["行动"][0]["状态"] == "执行中"


@pytest.mark.requires_db
@pytest.mark.parametrize("limit", ["busy", "bytes", "items", "records", "expanded"])
async def test_mr18_xlsx_limits_before_worker(mr, monkeypatch, limit):
    from app.api import management_review
    from app.services import excel_jobs, management_review_export_service
    from app.services.report_budget import ReportBudget

    async def unexpected(*args, **kwargs):
        pytest.fail("rejected review export must not start the worker")

    monkeypatch.setattr(excel_jobs, "_run", unexpected)
    review, _ = await seed_formal_report(mr)
    path = f"{review_path(review)}/report/export"
    if limit == "busy":
        with excel_jobs.excel_slot(mr.chair_id):
            denied = await mr.api.get(path, headers=mr.chair, params={"format": "xlsx"})
            assert denied.status_code == 429 and denied.headers["retry-after"] == "5"
            markdown = await mr.api.get(path, headers=mr.chair)
            assert markdown.status_code == 200
        return
    if limit == "bytes":
        monkeypatch.setattr(management_review, "ReportBudget", lambda: ReportBudget(size=512))
    elif limit == "expanded":
        monkeypatch.setattr(management_review_export_service, "MAX_EXPORT_ROWS", 11)
    else:
        extra = [{}] * management_review_export_service.MAX_EXPORT_ROWS
        content = {"sections": [{"data_snapshot": {"items": extra}}]} if limit == "items" else {}
        frozen = {"outputs": [{"verification_history": [{"records": extra}]}]} if limit == "records" else {}
        await mr.add_report(review, content, version_no=3, snapshot=frozen)
    response = await mr.api.get(path, headers=mr.chair, params={"format": "xlsx"})
    assert response.status_code == 422 and response.json()["detail"] == "REPORT_LIMIT", response.text


@pytest.mark.requires_db
async def test_mr18_xlsx_requires_saved_scope_before_signed_content(mr):
    review, _ = await seed_formal_report(mr)
    review.product_line_code = None
    review.data_package = {"scope": {"product_line_codes": [mr.line]}}
    await mr.db.flush()
    path = f"{review_path(review)}/report/export?format=xlsx&version_no=1"
    assert (await mr.api.get(path, headers=mr.chair)).status_code == 200
    assert (await mr.api.get(path, headers=mr.other_line)).status_code == 403
    # An explicit workflow scope must take precedence over an older package.
    review.workflow_data = {"product_line_codes": []}
    await mr.db.flush()
    assert (await mr.api.get(path, headers=mr.chair)).status_code == 403
