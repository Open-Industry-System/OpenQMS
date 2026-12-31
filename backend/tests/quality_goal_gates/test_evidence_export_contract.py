"""QG-18 export checks and independent validation of an XLSX evidence package."""

from datetime import datetime
from io import BytesIO

import pytest
from openpyxl import Workbook

from tests.quality_goal_gates.evidence_workbook_gate import HEADERS, check_workbook
from tests.quality_goal_gates.test_follow_up_contract import calculate_and_confirm, result_path
from tests.quality_goal_gates.test_measurement_contract import PERIOD, seed_iqc_result

GOAL = "QG-2026-014"
SUMMARY = "QG-2026-008"
FACTORY = "苏州工厂"
LINE = "泵阀线"
SECOND_LINE = "阀体线"
REPORT_SCOPE = "工厂汇总"
LIMIT = datetime(2026, 11, 30, 23, 59)
GENERATED = datetime(2026, 12, 1, 10)
APPROVED = datetime(2026, 11, 1, 9)
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def records():
    return {
        "目标": [
            [GOAL, 1, FACTORY, LINE, "来料批次合格率", "首次正式判定合格批／已判批", "%", "≥", 98, PERIOD, "2026-12", "林艳"],
            [GOAL, 2, FACTORY, LINE, "来料批次合格率", "首次正式判定合格批／已判批", "%", "≥", 99, "2026-12", None, "林艳"],
            [SUMMARY, 1, FACTORY, REPORT_SCOPE, "来料批次合格率", "各线合格总批／总已判批", "%", "≥", 99, PERIOD, None, "周敏"],
        ],
        "实绩": [
            [GOAL, PERIOD, 1, FACTORY, LINE, LIMIT, GENERATED, 48, 50, 96, "未达标"],
            [SUMMARY, PERIOD, 1, FACTORY, REPORT_SCOPE, LIMIT, GENERATED, 998, 1000, 99.8, "达标"],
        ],
        "来源": [
            [GOAL, PERIOD, "IQC-PV42-2026-11", FACTORY, LINE, 48, 50, "是", "48 批合格，1 批拒收，1 批让步"],
            [GOAL, PERIOD, "IQC-L1120-R1", FACTORY, LINE, 1, 1, "否", "关联 L1120 的复检"],
            [SUMMARY, PERIOD, "IQC-PV42-2026-11", FACTORY, LINE, 48, 50, "是", "与泵阀线正式记录一致"],
            [SUMMARY, PERIOD, "IQC-SZ-2026-11", FACTORY, SECOND_LINE, 950, 950, "是", "按同一首次判定口径"],
        ],
        "行动": [[GOAL, PERIOD, "ACT-QG-014-11", FACTORY, LINE, "林艳", datetime(2026, 12, 12),
                  "跟进 L1120 并复核下一周期", "执行中"]],
        "历史": [
            [GOAL, 1, "目标批准", "周敏", APPROVED, "APP-QG-014-V1"],
            [GOAL, 2, "目标批准", "周敏", GENERATED, "APP-QG-014-V2"],
            [SUMMARY, 1, "目标批准", "周敏", APPROVED, "APP-QG-008-V1"],
            [GOAL, 1, "实绩确认", "周敏", GENERATED, "RESULT-QG-014-11-V1"],
        ],
    }


def workbook_file(records, *, reorder=False):
    book = Workbook()
    book.remove(book.active)
    for name, headings in HEADERS.items():
        if name not in records:
            continue
        sheet = book.create_sheet(name)
        sheet.append(headings[::-1] if reorder else headings)
        for values in records[name]:
            sheet.append(values[::-1] if reorder else values)
    handle = BytesIO()
    book.save(handle)
    book.close()
    handle.seek(0)
    return handle


def test_qg18_offline_file_recomputes_line_and_weighted_factory_result(records):
    report = check_workbook(workbook_file(records, reorder=True), goal_number=GOAL, period=PERIOD,
                            allowed_lines={LINE, SECOND_LINE})
    assert [(row["目标编号"], row["实际值"]) for row in report["实绩"]] == [(GOAL, 96), (SUMMARY, 99.8)]
    assert report["行动"][0]["责任人"] == "林艳"


@pytest.mark.parametrize("state,counts", [("数据待确认", (None, None)), ("无业务量", (0, 0))])
def test_qg18_offline_file_keeps_unknown_and_no_activity_distinct(records, state, counts):
    records["实绩"][0][7:] = [*counts, None, state]
    records["来源"] = records["来源"][2:]
    records["行动"].clear()
    result = check_workbook(workbook_file(records), goal_number=GOAL, period=PERIOD)["实绩"][0]
    assert result["实际值"] is None and result["结果"] == state


def test_qg18_offline_file_accepts_confirmed_numeric_zero(records):
    records["实绩"][0][7:10] = [0, 50, 0]
    records["来源"][0][5] = 0
    report = check_workbook(workbook_file(records), goal_number=GOAL, period=PERIOD)
    assert report["实绩"][0]["实际值"] == 0


@pytest.mark.parametrize("sheet,row,field,value,message", [
    ("实绩", 0, "分母", None, "缺少分子、分母或依据"),
    ("实绩", 0, "版本", 2, "当期无效的目标版本"),
    ("实绩", 0, "截止时间", None, "截止时间或生成时间"),
    ("实绩", 0, "生成时间", APPROVED, "截止时间或生成时间"),
    ("实绩", 0, "结果", "数据待确认", "被写成实际零值"),
    ("实绩", 0, "结果", "达标", "达标判定"),
    ("实绩", 1, "实际值", 98, "无法按来源复算"),
    ("来源", 0, "分母", 49, "来源分子分母与实绩不一致"),
    ("来源", 0, "工厂", "无锡工厂", "来源混入范围外厂线"),
    ("来源", 0, "产品线", SECOND_LINE, "来源混入范围外厂线"),
    ("行动", 0, "责任人", None, "行动缺少"),
    ("历史", 0, "依据", None, "签核历史缺少"),
])
def test_qg18_offline_file_rejects_wrong_versions_counts_scope_and_signatures(records, sheet, row, field, value, message):
    records[sheet][row][HEADERS[sheet].index(field)] = value
    with pytest.raises(ValueError, match=message):
        check_workbook(workbook_file(records), goal_number=GOAL, period=PERIOD)


def test_qg18_offline_requires_action_for_a_missed_goal(records):
    records["行动"].clear()
    with pytest.raises(ValueError, match="未达标结果须有唯一跟进行动"):
        check_workbook(workbook_file(records), goal_number=GOAL, period=PERIOD)


def test_qg18_offline_rejects_a_line_not_in_the_export_grant(records):
    with pytest.raises(ValueError, match="来源混入范围外厂线"):
        check_workbook(workbook_file(records), goal_number=GOAL, period=PERIOD, allowed_lines={LINE})


@pytest.mark.requires_db
async def test_qg18_download_uses_confirmed_period_result_and_actual_sources(qg):
    goal = await qg.add_goal(doc_no=GOAL)
    await seed_iqc_result(qg)
    await seed_iqc_result(qg, line=qg.other_line_code, accepted=1, rejected=0, concession=0)
    confirmed = await calculate_and_confirm(qg, goal)
    response = await qg.api.get(f"{result_path(goal)}/export", headers=qg.manager)
    assert response.status_code == 200, response.text
    assert response.headers.get("content-type", "").split(";")[0] == XLSX_MIME
    assert ".xlsx" in response.headers.get("content-disposition", "")
    report = check_workbook(BytesIO(response.content), goal_number=GOAL, period=PERIOD, allowed_lines={qg.line, LINE})
    result, = report["实绩"]
    assert (result["分子"], result["分母"], result["实际值"], result["结果"]) == (48, 50, 96, "未达标")
    assert str(confirmed["result_id"]) in str(report["历史"])


@pytest.mark.requires_db
@pytest.mark.parametrize("actor", ["other_line", "other_factory", "no_module"])
async def test_qg18_export_requires_authorized_goal_scope(qg, actor):
    goal = await qg.add_goal(doc_no=GOAL)
    await seed_iqc_result(qg)
    await calculate_and_confirm(qg, goal)
    path = f"{result_path(goal)}/export"
    allowed = await qg.api.get(path, headers=qg.manager)
    assert allowed.is_success, f"授权下载不可用，无法验证越权导出 ({allowed.status_code})"
    denied = await qg.api.get(path, headers=getattr(qg, actor))
    assert denied.status_code in {403, 404}, denied.text
    assert XLSX_MIME not in denied.headers.get("content-type", "")


@pytest.mark.requires_db
async def test_qg18_calculation_over_budget_preserves_entire_previous_result(qg, monkeypatch):
    from app.services import quality_goal_results
    from app.services.report_budget import ReportBudget
    from tests.quality_goal_gates.test_measurement_contract import calculate_result

    goal = await qg.add_goal(doc_no=GOAL)
    await seed_iqc_result(qg, accepted=2, rejected=0, concession=0)
    confirmed = await calculate_and_confirm(qg, goal)
    await seed_iqc_result(qg, accepted=1, rejected=0, concession=0)
    monkeypatch.setattr(quality_goal_results, "ReportBudget", lambda: ReportBudget(rows=2))
    denied = await calculate_result(qg, goal)
    assert denied.status_code == 422 and denied.json()["detail"] == "REPORT_LIMIT"
    previous = await qg.api.get(result_path(goal), headers=qg.manager)
    assert previous.json()["result_id"] == confirmed["result_id"]
    assert previous.json()["confirmed"] and len(previous.json()["sources"]) == 2


@pytest.mark.requires_db
@pytest.mark.parametrize("kind", ["rows", "bytes", "concurrency"])
async def test_qg18_refuses_oversized_history_and_busy_worker(qg, monkeypatch, kind):
    from app.api import quality_goal
    from app.services import excel_jobs, quality_goal_report
    from app.services.report_budget import ReportBudget

    goal = await qg.add_goal(doc_no=GOAL)
    await seed_iqc_result(qg, accepted=2, rejected=0, concession=0)
    await calculate_and_confirm(qg, goal)
    path = f"{result_path(goal)}/export"

    async def unexpected(*args, **kwargs):
        pytest.fail("must not start Excel worker when report was rejected")
    monkeypatch.setattr(excel_jobs, "_run", unexpected)
    if kind == "concurrency":
        with excel_jobs.excel_slot(qg.manager_id):
            denied = await qg.api.get(path, headers=qg.manager)
        assert denied.status_code == 429 and denied.headers["retry-after"] == "5"
    else:
        if kind == "rows":
            monkeypatch.setattr(quality_goal_report, "MAX_EXPORT_ROWS", 1)
        else:
            monkeypatch.setattr(quality_goal, "ReportBudget", lambda: ReportBudget(size=32))
        denied = await qg.api.get(path, headers=qg.manager)
        assert denied.status_code == 422 and denied.json()["detail"] == "REPORT_LIMIT"
    assert "content-disposition" not in denied.headers


@pytest.mark.requires_db
async def test_qg18_rejects_aggregate_history_larger_than_download_budget(qg, monkeypatch):
    from app.models.quality_goal import QualityGoal
    from app.services import quality_goal_results
    from app.services.report_budget import ReportBudget
    from tests.quality_goal_gates.test_measurement_contract import calculate_result

    goal = await qg.add_goal(doc_no=GOAL)
    goal_id = goal.goal_id
    await seed_iqc_result(qg, accepted=2, rejected=0, concession=0)
    # Source fields fit. The versioned result and event history together do not.
    budgets = iter((ReportBudget(), ReportBudget(size=32)))
    monkeypatch.setattr(quality_goal_results, "ReportBudget", lambda: next(budgets))
    denied = await calculate_result(qg, goal)
    assert denied.status_code == 422 and denied.json()["detail"] == "REPORT_LIMIT"
    saved = await qg.db.get(QualityGoal, goal_id, populate_existing=True)
    assert not quality_goal_results.stored_results(saved, PERIOD)
