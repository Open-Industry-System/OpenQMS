"""IA-19 standalone evidence and the proposed formal XLSX download boundary."""

from datetime import date
from io import BytesIO

import pytest
from openpyxl import Workbook

from tests.internal_audit_gates.evidence_workbook_gate import HEADERS, check_workbook
from tests.internal_audit_gates.test_reporting_closeout_contract import (
    AUDIT_SCOPE,
    checked,
    close_plan,
    finding_path,
    record_verification,
    signed_report,
    update_follow_up,
)
from tests.internal_audit_gates.test_reporting_closeout_contract import (
    CRITERIA as REPORT_CRITERIA,
)

AUDIT = "AUD-2026-011"
FACTORY = "苏州工厂"
LINE = "泵阀线"
CRITERIA = "CP-PV42 V2 / WI-OP20 V2"
FINDINGS = {"IA-F01", "IA-F02", "IA-O01"}
AUDIT_DAY = date(2026, 11, 30)
ISSUED = date(2026, 12, 2)
CLOSED = date(2026, 12, 5)
LIMIT = date(2026, 12, 7)
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def evidence():
    return {
        "审核": [[AUDIT, "AP-PV42-2026", FACTORY, LINE, "制造过程", AUDIT_DAY, CRITERIA, 2, "唐悦", ISSUED,
                "周敏", LIMIT, "已结案", 3, "周敏", CLOSED]],
        "覆盖": [["OP20", shift, FACTORY, LINE, "已审核", proof, None, None, None] for shift, proof in (
            ("白班", "DAY-OP20-01"), ("交接班", "HANDOVER-OP20-01"), ("夜班", "NIGHT-OP20-01"),
        )],
        "发现项": [
            ["IA-F01", "重大不符合", CRITERIA, "5 次换模中 2 次缺首件记录，1 次提前放行", FACTORY, LINE,
             "林艳", CLOSED, "落实夜班首件实测并启用放行联锁", "已关闭", "8D-PV42-01", 3],
            ["IA-F02", "一般不符合", "WI-OP20 V2", "使用旧版检查表", FACTORY, LINE,
             "林艳", CLOSED, "更换受控检查表", "已关闭", None, 1],
            ["IA-O01", "观察项", "OP20 交接安排", "交接板可补责任人标识", FACTORY, LINE,
             None, None, None, "已评估", None, None],
        ],
        "验证": [
            ["IA-F01", f"NIGHT-OP20-FA-{n}", FACTORY, LINE, "夜班", f"CHANGE-{n}",
             "外径实测合格，首检未完成时放行被拦截", "唐悦", CLOSED, "通过"] for n in range(1, 4)
        ] + [["IA-F02", "WI-OP20-FIELD-CHECK", FACTORY, LINE, "白班", "WI-V2-01",
              "现场使用第 2 版检查表", "唐悦", CLOSED, "通过"]],
        "历史": [[1, "唐悦", AUDIT_DAY, "首版报告，夜班待补审", "SIGN-IA-001"],
                 [2, "唐悦", ISSUED, "补入夜班实际覆盖和发现", "SIGN-IA-002"]],
    }


def workbook_file(records, *, reverse_headers=False):
    book = Workbook()
    book.remove(book.active)
    for name, headers in HEADERS.items():
        sheet = book.create_sheet(name)
        sheet.append(headers[::-1] if reverse_headers else headers)
        for row in records[name]:
            sheet.append(row[::-1] if reverse_headers else row)
    stream = BytesIO()
    book.save(stream)
    book.close()
    stream.seek(0)
    return stream


def test_ia19_offline_closed_report_preserves_coverage_and_independent_verification(evidence):
    actual = check_workbook(workbook_file(evidence, reverse_headers=True), audit_number=AUDIT,
                            expected_findings=FINDINGS, report_version=2)
    assert {row["班次"] for row in actual["覆盖"]} == {"白班", "交接班", "夜班"}
    assert sum(row["发现项"] == "IA-F01" and row["验证人"] == "唐悦" for row in actual["验证"]) == 3
    assert actual["历史"][1]["签发记录"] == "SIGN-IA-002"


@pytest.fixture
def published_with_uncovered(evidence):
    evidence["审核"][0][12] = "已签发待整改"
    evidence["审核"][0][-2:] = [None, None]
    evidence["覆盖"][2][4:] = ["未覆盖", None, "夜班设备停机", "唐悦", LIMIT]
    evidence["发现项"][0][9] = "整改中"
    evidence["验证"] = [row for row in evidence["验证"] if row[0] != "IA-F01"]
    return evidence


def test_ia19_offline_signed_partial_coverage_preserves_follow_up(published_with_uncovered):
    actual = check_workbook(workbook_file(published_with_uncovered), audit_number=AUDIT, expected_findings=FINDINGS)
    pending = [row for row in actual["覆盖"] if row["结果"] == "未覆盖"]
    assert [(row["班次"], row["补审责任人"]) for row in pending] == [("夜班", "唐悦")]
    assert actual["审核"][0]["结案人"] is None


@pytest.mark.parametrize("sheet,row,column,replacement,reason", [
    ("覆盖", 2, None, None, "缺少或重复班次覆盖记录"),
    ("覆盖", 2, 1, "白班", "缺少或重复班次覆盖记录"),
    ("覆盖", 2, 5, None, "已审核范围缺少凭据"),
    ("发现项", 0, None, None, "发现项与内审原记录不一致"),
    ("发现项", 0, 10, None, "重大不符合项缺少关联8D"),
    ("发现项", 0, 6, None, "不符合项缺少责任人或期限"),
    ("审核", 0, 7, 1, "当前报告版本不匹配"),
    ("审核", 0, 14, None, "结案签核或承诺覆盖不完整"),
    ("验证", 2, 2, "无锡工厂", "验证中有超出审核厂线的记录"),
    ("验证", 2, 3, "其他产品线", "验证中有超出审核厂线的记录"),
    ("验证", 2, 5, "CHANGE-1", "通过的独立验证样本不足或重复"),
    ("验证", 2, 7, "林艳", "整改责任人不能代替独立复核"),
    ("历史", 0, None, None, "报告版本与历史不一致"),
])
def test_ia19_offline_rejects_missing_old_or_out_of_scope_evidence(evidence, sheet, row, column, replacement, reason):
    if column is None:
        evidence[sheet].pop(row)
    else:
        evidence[sheet][row][column] = replacement
    with pytest.raises(ValueError, match=reason):
        check_workbook(workbook_file(evidence), audit_number=AUDIT, expected_findings=FINDINGS, report_version=2)


def test_ia19_offline_pending_shift_requires_followup(published_with_uncovered):
    published_with_uncovered["覆盖"][2][7] = None
    with pytest.raises(ValueError, match="未覆盖范围缺少原因或补审安排"):
        check_workbook(workbook_file(published_with_uncovered), audit_number=AUDIT, expected_findings=FINDINGS)


async def close_formal_audit(case):
    plan = await case.add_plan(plan_no=AUDIT, audit_criteria=REPORT_CRITERIA, audit_scope=AUDIT_SCOPE)
    capa = await case.add_capa(document_no="8D-PV42-01", status="D8_CLOSURE")
    findings = []
    for number, grade, fact in (
        ("IA-F01", "major_nc", "夜班换模记录缺失并提前放行"),
        ("IA-F02", "minor_nc", "现场检查表版本过期"),
        ("IA-O01", "observation", "交接板责任人标识可改善"),
    ):
        action_required = grade != "observation"
        finding = await case.add_finding(
            plan, description=f"{number} {fact}", finding_type=grade, status="in_progress" if action_required else "open",
            root_cause="现场文件与放行核对未落实" if action_required else None,
            corrective_action="更换受控文件并核对放行" if action_required else None,
            capa_ref_id=capa.report_id if grade == "major_nc" else None,
        )
        findings.append(finding)
    report = await signed_report(case, plan, findings=findings)
    for finding in findings:
        action_required = finding.finding_type != "observation"
        follow_up = {"action_required": action_required, "assessment": "需整改" if action_required else "评估后留档"}
        if action_required:
            follow_up.update(assignee_id=str(case.rectifier_id), due_date=CLOSED.isoformat(), next_action="核对首件记录和受控文件")
        checked(await update_follow_up(case, finding, follow_up))
        if action_required:
            assert checked(await record_verification(case, finding))["result"] == "passed"
            closed = checked(await case.api.post(f"{finding_path(finding)}/close", headers=case.manager))
            assert closed["status"] == "closed"
    checked(await close_plan(case, plan, version=report["version"]))
    return plan, report["version"]


@pytest.mark.requires_db
async def test_ia19_product_export_uses_selected_audit_and_signed_evidence(ia_case):
    case = ia_case
    outside = await case.add_plan(product_line_code=case.other_line_code)
    outside_fact = "OTHER-LINE-RMA-PROOF"
    await case.add_finding(outside, description=outside_fact)
    formal_audit, version = await close_formal_audit(case)
    response = await case.api.get(f"/api/audit-plans/{formal_audit.audit_id}/export", headers=case.manager)
    assert response.status_code == 200, response.text
    assert response.headers.get("content-type", "").split(";")[0] == XLSX_MIME
    assert ".xlsx" in response.headers.get("content-disposition", "")
    workbook = check_workbook(BytesIO(response.content), audit_number=AUDIT, expected_findings=FINDINGS, report_version=version)
    summary, = workbook["审核"]
    assert summary["工厂"] in {FACTORY, case.factory_id}
    assert summary["产品线"] in {LINE, case.product_line_code}
    assert summary["准则版本"] == REPORT_CRITERIA and summary["状态"] == "已结案"
    assert outside_fact not in str(workbook)
    assert isinstance(summary["审核日期"], date) and any(isinstance(row["期限"], date) for row in workbook["发现项"])


@pytest.mark.requires_db
@pytest.mark.parametrize("actor", ["other_line", "other_factory"])
async def test_ia20_export_requires_authorized_factory_and_line(ia_case, actor):
    case = ia_case
    formal_audit, _ = await close_formal_audit(case)
    path = f"/api/audit-plans/{formal_audit.audit_id}/export"
    granted = await case.api.get(path, headers=case.manager)
    assert granted.status_code == 200, f"授权导出不可用，无法验证范围限制 ({granted.status_code})"
    result = await case.api.get(path, headers=getattr(case, actor))
    assert result.status_code in {403, 404}, result.text
    assert XLSX_MIME not in result.headers.get("content-type", "")


@pytest.mark.requires_db
async def test_internal_export_busy_before_lookup_and_limits_nested_evidence(ia_case, monkeypatch):
    from uuid import uuid4

    from app.api import audit_plan
    from app.services.excel_jobs import excel_slot
    from app.services.report_budget import ReportBudget

    with excel_slot(ia_case.manager_id):
        response = await ia_case.api.get(f"/api/audit-plans/{uuid4()}/export", headers=ia_case.manager)
    assert response.status_code == 429 and response.headers["Retry-After"] == "5"
    plan = await ia_case.add_plan(internal_audit_data={"reports": [{
        "status": "draft", "checklist": [{"samples": [{"evidence_refs": ["a", "b", "c"]}]}],
    }]})
    path = f"/api/audit-plans/{plan.audit_id}/export"
    monkeypatch.setattr(audit_plan, "ReportBudget", lambda: ReportBudget(rows=6))
    response = await ia_case.api.get(path, headers=ia_case.manager)
    assert response.status_code == 422 and response.json()["detail"] == "REPORT_LIMIT"
    monkeypatch.setattr(audit_plan, "ReportBudget", lambda: ReportBudget(size=20))
    assert (await ia_case.api.get(path, headers=ia_case.manager)).status_code == 422
    monkeypatch.setattr(audit_plan, "ReportBudget", ReportBudget)
    assert (await ia_case.api.get(path, headers=ia_case.manager)).status_code == 409
