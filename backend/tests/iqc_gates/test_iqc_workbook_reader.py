"""Independent PV-42 workbook and corruption cases for IQC-16."""

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

from tests.iqc_gates.iqc_workbook_gate import (
    DEVIATIONS,
    EVENTS,
    HEADERS,
    ITEMS,
    MEASUREMENTS,
    REPORT,
    check_historical_workbook,
    check_workbook,
)

FIXTURE = Path(__file__).parent / "fixtures" / "pv42-iqc-report.json"
ORIGINAL = "IQC-PV42-L1120"
REINSPECTION = "IQC-PV42-L1120-R1"
CONCESSION = "IQC-PV42-L1120-C"


@pytest.fixture
def report_book():
    reference = json.loads(FIXTURE.read_text(encoding="utf-8"))
    book = Workbook()
    book.remove(book.active)
    for sheet, columns in HEADERS.items():
        book.create_sheet(sheet).append(columns)
    common = reference["common"]
    for record in reference["inspections"]:
        inspection = record["number"]
        source = record["receipt"]
        lot = record["lot"]
        sublot = record.get("sublot")
        lower, upper = record["size_limits"]
        sample_count = common["planned_samples"]
        confirmed = record["confirmed_defects"]
        book[REPORT].append((
            inspection, common["supplier"], common["site"], common["factory"], common["line"],
            common["purchase_line"], source, lot, sublot, common["part"], common["revision"],
            record["quantity"], common["standard"], record["template_version"], common["level"],
            common["mode"], common["sample_code"], sample_count, sample_count, record["unique_sample_defects"],
            "待确认" if confirmed is None else "已确认", confirmed,
            record["original_result"], record["current_result"], record.get("parent"),
        ))
        book[ITEMS].append((inspection, "APPEARANCE", "外观", "计数", "目视", None, None, None, sample_count, 0, 1))
        book[ITEMS].append((inspection, "DIAMETER", "外径", "计量", "卡尺", "mm", lower, upper, 3, None, None))
        measurement_date = record["events"][0][4][:10]
        for sample in range(1, sample_count + 1):
            result = "不合格" if sample in record["failed_visual_samples"] else "合格"
            book[MEASUREMENTS].append((
                inspection, "APPEARANCE", f"S-{sample:03d}", source, lot, f"{inspection}-V{sample}",
                None, result, None, None, None, "陈芷", measurement_date,
            ))
        for sample, value in enumerate(record["measured_values"], start=1):
            book[MEASUREMENTS].append((
                inspection, "DIAMETER", f"S-{sample:03d}", source, lot, f"{inspection}-D{sample}",
                value, "合格" if lower <= value <= upper else "不合格",
                "CALIPER-PV42-1", "CERT-CAL-PV42", "2027-01-03", "陈芷", measurement_date,
            ))
        for event_id, kind, quantity, actor, timestamp, reason, receipt in record["events"]:
            book[EVENTS].append((inspection, event_id, kind, lot, sublot, quantity, actor, timestamp, reason, receipt))
        if "deviation" in record:
            book[DEVIATIONS].append((inspection, *record["deviation"]))
    yield book
    book.close()


def save_book(book, directory):
    path = directory / "pv42-iqc-report.xlsx"
    book.save(path)
    return path


def replace_value(book, sheet, column, selector, value):
    header = HEADERS[sheet]
    for index, row in enumerate(book[sheet].iter_rows(min_row=2, values_only=True), start=2):
        record = dict(zip(header, row, strict=True))
        if all(record[key] == expected for key, expected in selector.items()):
            book[sheet].cell(index, header.index(column) + 1).value = value
            return
    pytest.fail(f"参考数据缺少可修改的行 {sheet}: {selector}")


@pytest.mark.parametrize("inspection", [ORIGINAL, REINSPECTION, CONCESSION])
def test_iqc16_reference_file_reproduces_approved_sample_and_decisions(report_book, tmp_path, inspection):
    check_workbook(save_book(report_book, tmp_path), inspection_no=inspection, pv42=True)


@pytest.mark.parametrize(
    ("sheet", "column", "selector", "value", "inspection", "message"),
    [
        (REPORT, "采购行", {"检验单号": ORIGINAL}, None, ORIGINAL, "缺少采购行"),
        (REPORT, "整批已确认不合格件数", {"检验单号": ORIGINAL}, 2, ORIGINAL, "样本不合格写成整批确认"),
        (REPORT, "样本不合格件数", {"检验单号": ORIGINAL}, 3, ORIGINAL, "样本统计无法复算"),
        (REPORT, "模板版本", {"检验单号": ORIGINAL}, "IQC-OR-PV42-V2", ORIGINAL, "历史版本或判定"),
        (REPORT, "原检验单号", {"检验单号": REINSPECTION}, CONCESSION, REINSPECTION, "复检错关联制造批"),
        (REPORT, "原判定", {"检验单号": ORIGINAL}, "接收", ORIGINAL, "原判定与检验项目"),
        (ITEMS, "规格上限", {"检验单号": ORIGINAL, "项目编号": "DIAMETER"}, 20.05, ORIGINAL, "实测结果与正式规格"),
        (ITEMS, "接收数 Ac", {"检验单号": ORIGINAL, "项目编号": "APPEARANCE"}, 1, ORIGINAL, "接收数或拒收数"),
        (MEASUREMENTS, "制造批", {"记录编号": f"{ORIGINAL}-D3"}, "OTHER-LOT", ORIGINAL, "样件来源与报告批次"),
        (MEASUREMENTS, "校准有效期", {"记录编号": f"{ORIGINAL}-D3"}, "2026-10-19", ORIGINAL, "量具校准已过"),
        (MEASUREMENTS, "实测值", {"记录编号": f"{ORIGINAL}-D3"}, 20.10, ORIGINAL, "实测结果与正式规格"),
        (EVENTS, "执行人", {"处置编号": "IQC-PV42-J1"}, None, ORIGINAL, "处置记录缺少执行人"),
        (EVENTS, "单据或回执", {"处置编号": "REL-PV42-498"}, None, REINSPECTION, "处置记录缺少单据或回执"),
        (EVENTS, "时间", {"处置编号": "REL-PV42-C25"}, "2026-10-31 09:00", CONCESSION, "超出有效期"),
        (EVENTS, "数量", {"处置编号": "REL-PV42-C25"}, 75, CONCESSION, "让步放行数量无法"),
        (EVENTS, "事件", {"处置编号": "SORT-PV42-C2"}, "隔离", CONCESSION, "整批确认缺少依据"),
        (DEVIATIONS, "已放行数量", {"授权编号": "DEV-PV42-C"}, None, CONCESSION, "已放行数量应为"),
        (DEVIATIONS, "客户授权文件", {"授权编号": "DEV-PV42-C"}, None, CONCESSION, "缺少客户授权文件"),
    ],
)
def test_iqc16_reference_reader_detects_corrupted_evidence(
    report_book, tmp_path, sheet, column, selector, value, inspection, message,
):
    replace_value(report_book, sheet, column, selector, value)
    with pytest.raises(AssertionError, match=message):
        check_workbook(save_book(report_book, tmp_path), inspection_no=inspection, pv42=True)


def test_iqc16_historical_workbook_reads_known_signed_decision_without_fabricating_measurements(report_book, tmp_path):
    report_book[MEASUREMENTS].delete_rows(2, report_book[MEASUREMENTS].max_row - 1)
    check_historical_workbook(save_book(report_book, tmp_path), inspection_no=ORIGINAL, lot="L1120")


def test_iqc16_historical_reader_rejects_a_summary_in_place_of_evidence(report_book, tmp_path):
    report_book.remove(report_book[EVENTS])
    with pytest.raises(AssertionError, match="缺少工作表 判定与处置"):
        check_historical_workbook(save_book(report_book, tmp_path), inspection_no=ORIGINAL, lot="L1120")
