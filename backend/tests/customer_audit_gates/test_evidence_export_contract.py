"""CA-17 validates the proposed XLSX export and its independent reader."""

from datetime import UTC, date, datetime
from io import BytesIO
from uuid import UUID

import pytest
from openpyxl import Workbook

from app.models.factory import Factory
from tests.customer_audit_gates.evidence_workbook_gate import HEADERS, check_workbook
from tests.customer_audit_gates.seed_browser import completed_finding_evidence, completed_report_evidence

AUDIT_NUMBER = "CA-PV42-2026-01"
SCOPE = "PV-42 B / OP20 换模首件检查和成品放行"
CRITERIA = "A-PV-2026 第 2 版"
AUDIT_DATE = date(2026, 11, 16)
CONFIRM_DATE = date(2026, 11, 28)
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def evidence_rows():
    return {
        "审核": [[AUDIT_NUMBER, "客户 A", "苏州工厂", "泵阀线", AUDIT_DATE, CRITERIA, SCOPE, "整改完成", 2,
                "CA-PV42-2026-01-CLOSE", "周敏", CONFIRM_DATE]],
        "报告": [[1, "客户审核-初版.pdf", "要求整改", "OP20 换模首件检查"],
                 [2, "客户审核-修订版.pdf", "整改完成", SCOPE]],
        "发现项": [
            ["F01", "重大不符合", "OP20-01", "抽查 5 次换模，2 次缺首件记录", "赵宁", date(2026, 11, 25),
             "换模放行前记录首件外径", "通过", "已关闭", 2],
            ["F02", "一般不符合", "OP20-02", "现场检验指导书仍为第 1 版", "赵宁", date(2026, 11, 25),
             "替换指导书并验证现场版本", "通过", "已关闭", 1],
            ["O01", "观察项", "OP20-03", "交接班时展示当班责任人", None, None, None, None, "已评估", None],
        ],
        "证据": [
            ["F01", 1, "苏州工厂", "泵阀线", "有效性验证", "OP20 换模记录 C01、C02"],
            ["F01", 2, "苏州工厂", "泵阀线", "整改执行", "更改后首件检查表"],
            ["F01", 2, "苏州工厂", "泵阀线", "有效性验证", "C01 42.01 mm、C02 42.00 mm、C03 41.99 mm"],
            ["F02", 1, "苏州工厂", "泵阀线", "整改执行", "现场新版指导书"],
            ["F02", 1, "苏州工厂", "泵阀线", "有效性验证", "OP20 现场换版核查"],
        ],
        "客户回复": [
            [None, None, "客户 A", "签收报告", "客户审核员", date(2026, 11, 23), "审核报告签收.pdf"],
            ["F01", 1, "客户 A", "要求补件", "客户审核员", date(2026, 11, 25), "补第 3 次换模的首件外径实测记录"],
            ["F02", 1, "客户 A", "确认整改完成", "客户审核员", date(2026, 11, 25), "F02 V1 结案函.pdf"],
            ["F01", 2, "客户 A", "确认整改完成", "客户审核员", CONFIRM_DATE, "F01 V2 结案函.pdf"],
        ],
        "关联": [["F01", "8D", "8D-PV42-01", "D8", "已关闭"],
                 ["F02", "作业文件", "WI-OP20", "2", "已生效"]],
    }


def workbook_file(records, *, reverse_headers=False):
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


def test_ca17_offline_file_reconstructs_confirmed_versions(evidence_rows):
    data = check_workbook(workbook_file(evidence_rows, reverse_headers=True), audit_number=AUDIT_NUMBER,
                          expected_findings={"F01", "F02", "O01"})
    assert {row["版本"] for row in data["报告"]} == {1, 2}
    assert [(row["发现项"], row["证据版本"]) for row in data["客户回复"]
            if row["决定"] == "确认整改完成"] == [("F02", 1), ("F01", 2)]
    assert data["证据"][2]["凭据"].endswith("C03 41.99 mm")
    assert data["关联"][0]["编号"] == "8D-PV42-01"


def test_ca17_offline_zero_findings_has_a_formal_report_and_scope(evidence_rows):
    for sheet in ("发现项", "证据", "关联"):
        evidence_rows[sheet].clear()
    evidence_rows["客户回复"] = [evidence_rows["客户回复"][0]]
    evidence_rows["审核"][0][7] = evidence_rows["报告"][-1][2] = "零发现"
    check_workbook(workbook_file(evidence_rows), audit_number=AUDIT_NUMBER, expected_findings=set())


@pytest.mark.parametrize("sheet,index,field,bad,reason", [
    ("发现项", 0, None, None, "发现项与审核记录不一致"),
    ("证据", 2, 2, "无锡工厂", "证据工厂或产品线超出"),
    ("证据", 2, 3, "其他产品线", "证据工厂或产品线超出"),
    ("客户回复", 3, 3, "签收报告", "客户尚未确认"),
    ("客户回复", 3, 2, "客户 B", "客户回复"),
    ("客户回复", 3, 1, 1, "客户尚未确认"),
    ("报告", 0, None, None, "报告版本历史不完整"),
    ("报告", 1, 3, "另一条产品线", "结案信息与当前报告不一致"),
    ("证据", 2, None, None, "当前版本缺少整改或有效性验证凭据"),
    ("发现项", 0, 4, None, "必关项的整改、验证或关闭信息缺失"),
    ("关联", 1, 3, None, "关联记录无法追溯"),
])
def test_ca17_offline_rejects_missing_or_mismatched_evidence(evidence_rows, sheet, index, field, bad, reason):
    if field is None:
        evidence_rows[sheet].pop(index)
    else:
        evidence_rows[sheet][index][field] = bad
    with pytest.raises(ValueError, match=reason):
        check_workbook(workbook_file(evidence_rows), audit_number=AUDIT_NUMBER, expected_findings={"F01", "F02", "O01"})


@pytest.fixture
async def closed_audit(ca_case):
    scope = {"plan_no": AUDIT_NUMBER, "status": "completed", "customer_confirmation_doc": [
        {"file_name": "PV42-closeout.pdf", "file_url": "/attachments/PV42-closeout.pdf"},
    ], "customer_audit_data": completed_report_evidence(AUDIT_NUMBER, ca_case.manager_id)}
    plan = await ca_case.add_plan(**scope)
    for clause, severity, description in (
        ("OP20-01", "major_nc", "F01 抽查 5 次换模，2 次缺首件记录"),
        ("OP20-02", "minor_nc", "F02 现场检验指导书仍为第 1 版"),
        ("OP20-03", "observation", "O01 交接班时展示当班责任人"),
    ):
        mandatory = severity != "observation"
        await ca_case.add_finding(
            plan, clause_ref=clause, description=description, finding_type=severity, status="closed",
            customer_finding_no=description.split()[0],
            customer_audit_data=completed_finding_evidence(description.split()[0], ca_case.engineer_id) if mandatory else {},
            corrective_action="执行并复核现场整改" if mandatory else None,
            customer_confirmed=mandatory, customer_confirmation_date=CONFIRM_DATE if mandatory else None,
            closed_at=datetime(2026, 11, 28, 9, tzinfo=UTC),
        )
    return plan


@pytest.mark.requires_db
async def test_ca17_authorized_export_contains_the_selected_audit_and_no_unrelated_evidence(ca_case, closed_audit):
    outside = await ca_case.add_plan(customer_name="客户 B", product_line_code=ca_case.other_line_code)
    outside_text = "外线专用证据 F99"
    await ca_case.add_finding(outside, description=outside_text)

    response = await ca_case.api.get(f"/api/audit-plans/{closed_audit.audit_id}/export", headers=ca_case.manager)
    assert response.status_code == 200, response.text
    assert response.headers.get("content-type", "").split(";")[0] == MIME
    assert ".xlsx" in response.headers.get("content-disposition", "")
    data = check_workbook(BytesIO(response.content), audit_number=AUDIT_NUMBER, expected_findings={"F01", "F02", "O01"})
    audit, = data["审核"]
    factory = await ca_case.db.get(Factory, UUID(ca_case.factory_id))
    assert audit["客户"] == "客户 A"
    assert audit["工厂"] in {factory.code, factory.name, ca_case.factory_id}
    assert audit["产品线"] in {ca_case.product_line_code, "泵阀线"}
    assert audit["实际范围"] == closed_audit.audit_scope and audit["准则版本"] == closed_audit.audit_criteria
    assert {row["条款"] for row in data["发现项"]} == {"OP20-01", "OP20-02", "OP20-03"}
    assert all(row["客户"] == "客户 A" for row in data["客户回复"])
    assert outside_text not in str(data)
    assert isinstance(audit["审核日期"], date) and any(isinstance(row["期限"], date) for row in data["发现项"])


@pytest.mark.requires_db
@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
async def test_ca18_export_rejects_an_account_with_no_access_to_selected_audit(ca_case, closed_audit, actor):
    path = f"/api/audit-plans/{closed_audit.audit_id}/export"
    available = await ca_case.api.get(path, headers=ca_case.manager)
    assert available.status_code == 200, f"授权导出不可用，无法验证范围限制 ({available.status_code})"
    response = await ca_case.api.get(path, headers=getattr(ca_case, actor))
    assert response.status_code in {403, 404}, response.text
    assert MIME not in response.headers.get("content-type", "")


@pytest.mark.requires_db
async def test_customer_export_limits_across_nested_submissions_and_sheets(ca_case, monkeypatch):
    from app.api import audit_plan
    from app.services import audit_report
    from app.services.excel_jobs import excel_slot
    from app.services.report_budget import ReportBudget

    plan = await ca_case.add_plan(status="completed")
    path = f"/api/audit-plans/{plan.audit_id}/export"
    with excel_slot(ca_case.manager_id):
        assert (await ca_case.api.get(path, headers=ca_case.manager)).status_code == 429
    await ca_case.add_finding(plan, customer_audit_data={
        "submissions": [{"version": 1, "evidence_references": ["record 1", "record 2", "record 3"]}],
    })
    # One plan, one factory, one finding and one submission with three references.
    monkeypatch.setattr(audit_plan, "ReportBudget", lambda: ReportBudget(rows=6))
    response = await ca_case.api.get(path, headers=ca_case.manager)
    assert response.status_code == 422 and response.json()["detail"] == "REPORT_LIMIT"
    monkeypatch.setattr(audit_plan, "ReportBudget", lambda: ReportBudget(rows=7))
    monkeypatch.setattr(audit_report, "MAX_EXPORT_ROWS", 4)
    assert (await ca_case.api.get(path, headers=ca_case.manager)).status_code == 422
    monkeypatch.setattr(audit_report, "MAX_EXPORT_ROWS", 5)
    response = await ca_case.api.get(path, headers=ca_case.manager)
    assert response.status_code == 200, response.text
