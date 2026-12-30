"""Pure regression tests for spreadsheet input and output boundaries."""
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from unittest.mock import patch

import pytest
from fastapi import HTTPException, UploadFile
from openpyxl import Workbook, load_workbook
from app.utils import excel


def workbook(rows):
    wb = Workbook()
    for row in rows:
        wb.active.append(row)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def test_xlsx_export_preserves_strings_as_text_and_numeric_types():
    payload = '=HYPERLINK("https://attacker.invalid","click")'
    wb, ws = excel.create_workbook("export", [payload])
    excel.append_row(ws, [payload, "+cmd", "-2", "@SUM(A1)", -2, 3.5])
    loaded = load_workbook(BytesIO(excel.workbook_to_bytes(wb)))
    assert loaded.active.cell(1, 1).data_type == "s"
    assert loaded.active.cell(2, 1).value == payload
    assert loaded.active.cell(2, 1).data_type == "s"
    assert loaded.active.cell(2, 5).value == -2
    assert loaded.active.cell(2, 5).data_type == "n"


@pytest.mark.parametrize("text", ['=1+1', '+cmd', '-cmd', '@SUM(A1)', '\t=1', '\r=1', '  =1', '\n=1'])
def test_csv_formula_prefixes_are_literal(text):
    assert excel.csv_safe_value(text) == "'" + text


def test_csv_normal_values_keep_types():
    assert excel.csv_safe_value(-2) == -2
    assert excel.csv_safe_value(3.5) == 3.5
    assert excel.csv_safe_value("supplier") == "supplier"


@pytest.mark.asyncio
async def test_upload_read_is_bounded_before_allocating_full_part(monkeypatch):
    monkeypatch.setattr(excel, "MAX_UPLOAD_BYTES", 16)
    upload = UploadFile(BytesIO(b"x" * 100))
    with pytest.raises(HTTPException) as exc:
        await excel.read_upload_bounded(upload)
    assert exc.value.status_code == 413
    assert upload.file.tell() == 17


def test_parser_rejects_bytes_limit_before_openpyxl(monkeypatch):
    monkeypatch.setattr(excel, "MAX_UPLOAD_BYTES", 4)
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError):
            excel.parse_upload(b"x" * 5, {"name": "name"})
        loader.assert_not_called()


@pytest.mark.parametrize("budget,value", [("MAX_ZIP_ENTRIES", 1), ("MAX_ZIP_ENTRY_BYTES", 10), ("MAX_ZIP_TOTAL_BYTES", 10), ("MAX_ZIP_COMPRESSION_RATIO", 1)])
def test_archive_budgets_precede_workbook_parser(monkeypatch, budget, value):
    raw = workbook([["name"], ["supplier"]])
    monkeypatch.setattr(excel, budget, value, raising=False)
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError):
            excel.parse_upload(raw, {"name": "name"})
        loader.assert_not_called()


def test_parser_stops_at_physical_row_budget(monkeypatch):
    raw = workbook([["name"], [None], [None], ["supplier"]])
    monkeypatch.setattr(excel, "MAX_IMPORT_ROWS", 2)
    with pytest.raises(excel.ExcelParseError):
        excel.parse_upload(raw, {"name": "name"})


def test_parser_rejects_sparse_wide_dimensions_before_openpyxl():
    raw = workbook([["name"]])
    out = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for item in original.infolist():
            data = original.read(item)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b'A1:A1', b'A1:XFD1048576')
            target.writestr(item.filename, data)
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError):
            excel.parse_upload(out.getvalue(), {"name": "name"})
        loader.assert_not_called()


def test_normal_import_still_reads_values():
    assert excel.parse_upload(workbook([["name"], [" supplier "]]), {"name": "name"}) == [{"_row": 2, "name": "supplier"}]


@pytest.mark.parametrize("value", [True, False])
def test_strict_integer_rejects_boolean_excel_values(value):
    # openpyxl exposes TRUE/FALSE cells as bool, which is an int subclass in
    # Python.  Treating them as 1/0 would accept malformed SPC quantities.
    with pytest.raises(ValueError, match="布尔值"):
        excel.coerce_int_strict(value)


def test_import_preserves_boolean_for_strict_integer_validation():
    parsed = excel.parse_upload(workbook([["检验数"], [True]]), {"检验数": "inspected_count"})
    assert parsed == [{"_row": 2, "inspected_count": True}]
    with pytest.raises(ValueError):
        excel.coerce_int_strict(parsed[0]["inspected_count"])


def replace_sheet(raw, content):
    output = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(output, 'w', ZIP_DEFLATED) as target:
        for item in original.infolist():
            target.writestr(item.filename, content if item.filename == 'xl/worksheets/sheet1.xml' else original.read(item))
    return output.getvalue()


def test_implicit_cells_cannot_bypass_column_budget(monkeypatch):
    monkeypatch.setattr(excel, 'MAX_IMPORT_COLUMNS', 2)
    xml = b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row><c/><c/><c/></row></sheetData></worksheet>'
    with patch('openpyxl.load_workbook') as loader:
        with pytest.raises(excel.ExcelParseError):
            excel.parse_upload(replace_sheet(workbook([['name']]), xml), {'name': 'name'})
        loader.assert_not_called()


def test_utf16_entity_declarations_are_rejected_before_openpyxl():
    xml = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE worksheet [<!ENTITY x "text">]><worksheet>&x;</worksheet>'.encode('utf-16')
    with patch('openpyxl.load_workbook') as loader:
        with pytest.raises(excel.ExcelParseError):
            excel.parse_upload(replace_sheet(workbook([['name']]), xml), {'name': 'name'})
        loader.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('format', ['excel', 'csv'])
async def test_heatmap_export_neutralizes_all_text_fields(monkeypatch, format):
    import csv
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.supply_chain_risk_map import service
    payload = '=HYPERLINK("https://attacker.invalid","click")'
    heatmap = SimpleNamespace(period='2026-11', columns=[SimpleNamespace(label=payload)], rows=[SimpleNamespace(
        supplier_name=payload, cells=[SimpleNamespace(value=-2.5, source=payload)]
    )])
    db = AsyncMock()
    monkeypatch.setattr(service, '_export_data', AsyncMock(return_value=(heatmap, [])))
    response = await service.export_heatmap(db, None, '2026-11', format)
    chunks = [chunk async for chunk in response.body_iterator]
    if format == 'excel':
        sheet = load_workbook(BytesIO(b''.join(chunks)))['风险热力图']
        assert sheet['A2'].value == payload
        assert sheet['A2'].data_type == 's'
        assert sheet['B2'].value == -2.5
        assert sheet['C2'].value == payload
        assert sheet['C2'].data_type == 's'
        assert sheet['B1'].data_type == 's'
        assert sheet['C1'].data_type == 's'
    else:
        rows = list(csv.reader(''.join(chunks).splitlines()))
        assert rows[0][1] == "'" + payload
        assert rows[1] == ["'" + payload, '-2.5', '', "'" + payload]


@pytest.mark.asyncio
async def test_bounded_excel_rejects_truncated_evidence_cell():
    from fastapi import HTTPException

    from app.services.excel_jobs import write_workbook

    with pytest.raises(HTTPException) as denied:
        await write_workbook({"来源": [["说明"], ["字" * 32768]]})
    assert denied.value.status_code == 422


def remap_sheet(name, extra=None):
    """Point both the workbook relationship and content type at the renamed sheet."""
    raw = workbook([["name"], ["supplier"]])
    old = "xl/worksheets/sheet1.xml"
    out = BytesIO()
    with ZipFile(BytesIO(raw)) as original, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for entry in original.namelist():
            data = original.read(entry)
            if entry in ("xl/_rels/workbook.xml.rels", "[Content_Types].xml"):
                data = data.replace(old.encode(), name.encode())
            target.writestr(name if entry == old else entry, data)
        if extra:
            target.writestr(*extra)
    return out.getvalue()


@pytest.mark.parametrize("name", ["xl/worksheets/sheet1.XML", "xl/other/sheet.Xml", "xl/other/part.data"])
def test_relationship_targets_get_the_same_cell_budget(name, monkeypatch):
    raw = remap_sheet(name)
    assert excel.parse_upload(raw, {"name": "name"}) == [{"_row": 2, "name": "supplier"}]
    monkeypatch.setattr(excel, "MAX_IMPORT_CELLS", 1)
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError, match="单元格数量"):
            excel.parse_upload(raw, {})
        loader.assert_not_called()


@pytest.mark.parametrize("part", ["xl/sharedStrings.XML", "xl/_rels/other.ReLs"])
def test_mixed_case_xml_declarations_are_rejected_before_openpyxl(part):
    raw = remap_sheet("xl/worksheets/sheet1.xml", (part, b'<!DOCTYPE root><root/>'))
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError, match="实体声明"):
            excel.parse_upload(raw, {})
        loader.assert_not_called()


@pytest.mark.parametrize("alias", ["XL/Worksheets/sheet1.XML", "xl/worksheets/./sheet1.xml"])
def test_ambiguous_zip_part_names_are_rejected_before_openpyxl(alias):
    raw = remap_sheet("xl/worksheets/sheet1.xml", (alias, b"<worksheet/>"))
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError, match="重复"):
            excel.parse_upload(raw, {})
        loader.assert_not_called()


def test_sheet_budget_does_not_depend_on_part_directory(monkeypatch):
    raw = remap_sheet("xl/other/sheet.XML")
    monkeypatch.setattr(excel, "MAX_IMPORT_SHEETS", 0)
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError, match="工作表数量"):
            excel.parse_upload(raw, {})
        loader.assert_not_called()


def test_physical_sheet_limit_includes_unreferenced_mixed_case_parts(monkeypatch):
    raw = remap_sheet("xl/worksheets/sheet1.xml", ("XL/WorkSheets/other.XML", b"<empty/>"))
    monkeypatch.setattr(excel, "MAX_IMPORT_SHEETS", 1)
    with patch("openpyxl.load_workbook") as loader:
        with pytest.raises(excel.ExcelParseError, match="工作表数量"):
            excel.parse_upload(raw, {})
        loader.assert_not_called()


@pytest.mark.asyncio
async def test_worker_applies_mixed_case_checks_and_keeps_binary_media():
    from uuid import uuid4

    from app.services import excel_jobs

    safe = remap_sheet("xl/worksheets/sheet1.XML", ("xl/media/image1.png", b"\x89PNG\r\n\x1a\n"))
    assert await excel_jobs.parse_upload(uuid4(), safe, {"name": "name"}, ["name"]) == [
        {"_row": 2, "name": "supplier"}
    ]
    rejected = remap_sheet("xl/worksheets/sheet1.XML", ("xl/_rels/extra.RELS", b"<!DOCTYPE root><root/>"))
    with pytest.raises(excel.ExcelParseError, match="实体声明"):
        await excel_jobs.parse_upload(uuid4(), rejected, {}, [])
