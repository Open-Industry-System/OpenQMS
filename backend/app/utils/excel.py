# backend/app/utils/excel.py
import posixpath
import urllib.parse
import zipfile
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, range_boundaries
from openpyxl.worksheet.worksheet import Worksheet

if TYPE_CHECKING:
    from fastapi import UploadFile
    from fastapi.responses import StreamingResponse

# ─── 常量 ───
HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill(start_color="1677FF", end_color="1677FF", fill_type="solid")
HEADER_ALIGN = Alignment(horizontal="center", vertical="center")

MAX_EXPORT_ROWS = 10000
MAX_IMPORT_ROWS = 5000
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_ZIP_ENTRIES = 1000
MAX_ZIP_ENTRY_BYTES = 8 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 200
MAX_IMPORT_COLUMNS = 256
MAX_IMPORT_CELLS = 250000
MAX_IMPORT_SHEETS = 16
# read_only streams cells, but openpyxl still materializes workbook metadata.
MAX_XML_ELEMENTS = 1_000_000  # allow c/is/t for each inline string cell
MAX_XML_TEXT_CHARS = 8 * 1024 * 1024
MAX_XML_DEPTH = 128
MAX_SHARED_STRINGS = 100_000
MAX_RICH_TEXT_RUNS = 50_000
MAX_STYLE_RECORDS = 4096
MAX_DEFINED_NAMES = 1024
MAX_PACKAGE_RECORDS = 4096

_STYLE_COLLECTIONS = {
    "fonts", "fills", "borders", "numFmts", "cellXfs", "cellStyleXfs",
    "cellStyles", "dxfs", "tableStyles", "indexedColors", "mruColors",
}
_STYLE_RECORDS = {
    "font", "fill", "border", "numFmt", "xf", "cellStyle", "dxf",
    "tableStyle", "tableStyleElement", "rgbColor",
}


def create_workbook(sheet_name: str, headers: list[str]) -> tuple[Workbook, Worksheet]:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    append_row(ws, headers)
    for cell in ws[1]:
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = HEADER_ALIGN
    return wb, ws


def append_row(ws: Worksheet, values: list[Any]) -> None:
    ws.append(values)
    # openpyxl infers a leading '=' as a formula. Export business strings literally.
    for cell in ws[ws.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def csv_safe_value(value: Any) -> Any:
    """Neutralize spreadsheet formula prefixes without converting numeric values."""
    if isinstance(value, str) and (
        value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


async def read_upload_bounded(file: "UploadFile") -> bytes:
    from fastapi import HTTPException

    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件超过 10MB 限制")
    return raw


def auto_width(ws: Worksheet, min_width: int = 10, max_width: int = 40) -> None:
    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = max(min(max_len + 2, max_width), min_width)


def workbook_to_bytes(wb: Workbook) -> bytes:
    auto_width(wb.active)
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


def excel_response(excel_bytes: bytes, filename: str) -> "StreamingResponse":
    from fastapi.responses import StreamingResponse

    encoded = urllib.parse.quote(filename)
    return StreamingResponse(
        BytesIO(excel_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


def create_template(headers: list[str], sheet_name: str, example_row: list[Any] | None = None) -> bytes:
    wb, ws = create_workbook(sheet_name, headers)
    if example_row:
        append_row(ws, example_row)
    return workbook_to_bytes(wb)


@dataclass
class ImportError:
    row: int
    field: str
    message: str

@dataclass
class ImportResult:
    imported_count: int
    errors: list["ImportError"]


class ExcelParseError(Exception):
    pass


class _WorkbookBudget:
    """Streaming XMLParser target shared by all parts. Never build an XML tree."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.elements = self.text_chars = 0
        self.shared_strings = self.rich_runs = self.styles = self.names = self.package_records = 0
        self.sheet_counts = {"sheet": 0, "worksheet": 0}
        self.cells = self.rows = self.row_cells = 0

    def data(self, text: str) -> None:
        self.text_chars += len(text)
        if self.text_chars > MAX_XML_TEXT_CHARS:
            raise ExcelParseError("工作簿 XML 文本长度超过限制")

    def start(self, name: str, attrs: dict[str, str]) -> None:
        self.elements += 1
        if self.elements > MAX_XML_ELEMENTS:
            raise ExcelParseError("工作簿 XML 元素数量超过限制")
        if len(self.stack) >= MAX_XML_DEPTH:
            raise ExcelParseError("工作簿 XML 嵌套过深")
        for value in attrs.values():
            self.data(value)
        tag = name.rsplit("}", 1)[-1]
        parent = self.stack[-1] if self.stack else None
        if parent is None:
            self.rows = self.row_cells = 0
        self.stack.append(tag)

        # Count actual records, ignoring declared counts and part names. Some
        # openpyxl sequences instantiate every child regardless of its tag.
        if parent in _STYLE_COLLECTIONS or tag in _STYLE_RECORDS:
            self.styles += 1
            if self.styles > MAX_STYLE_RECORDS:
                raise ExcelParseError("工作簿样式记录超过限制")
        if tag == "si":
            self.shared_strings += 1
            if self.shared_strings > MAX_SHARED_STRINGS:
                raise ExcelParseError("工作簿共享字符串数量超过限制")
        elif tag in {"r", "rPh"}:
            self.rich_runs += 1
            if self.rich_runs > MAX_RICH_TEXT_RUNS:
                raise ExcelParseError("工作簿富文本片段数量超过限制")
        elif tag == "definedName":
            self.names += 1
            if self.names > MAX_DEFINED_NAMES:
                raise ExcelParseError("工作簿定义名称数量超过限制")
        elif tag in {"Relationship", "Default", "Override"}:
            self.package_records += 1
            if self.package_records > MAX_PACKAGE_RECORDS:
                raise ExcelParseError("工作簿关系或内容类型数量超过限制")
        elif tag in self.sheet_counts:
            # Multiple references can point to one physical worksheet.
            self.sheet_counts[tag] += 1
            if self.sheet_counts[tag] > MAX_IMPORT_SHEETS:
                raise ExcelParseError("工作表数量超过限制")
        elif tag == "dimension":
            _, _, max_col, max_row = range_boundaries(attrs["ref"])
            if max_col > MAX_IMPORT_COLUMNS or max_row > MAX_IMPORT_ROWS + 1:
                raise ExcelParseError("工作表行数或列数超过限制")
        elif tag == "row":
            self.rows += 1
            self.row_cells = 0
            if self.rows > MAX_IMPORT_ROWS + 1 or int(attrs.get("r", self.rows)) > MAX_IMPORT_ROWS + 1:
                raise ExcelParseError("导入行数超过限制")
        elif tag == "c":
            self.cells += 1
            self.row_cells += 1
            if self.row_cells > MAX_IMPORT_COLUMNS:
                raise ExcelParseError("工作表列数超过限制")
            ref = attrs.get("r")
            if ref:
                col, row = coordinate_from_string(ref)
                if column_index_from_string(col) > MAX_IMPORT_COLUMNS or row > MAX_IMPORT_ROWS + 1:
                    raise ExcelParseError("工作表单元格范围超过限制")
            if self.cells > MAX_IMPORT_CELLS:
                raise ExcelParseError("工作簿单元格数量超过限制")

    def end(self, name: str) -> None:
        self.stack.pop()


def _validate_archive(file_bytes: bytes) -> None:
    """Budget expansion and worksheet dimensions before openpyxl allocates objects."""

    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise ExcelParseError("文件超过 10MB 限制")
    with zipfile.ZipFile(BytesIO(file_bytes)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            raise ExcelParseError("工作簿 ZIP 条目过多")
        names = set()
        total = 0
        for entry in entries:
            # Compare package identities, but read each original ZipInfo verbatim.
            name = urllib.parse.unquote(entry.filename).replace("\\", "/")
            key = posixpath.normpath("/" + name.lstrip("/")).casefold()
            if key in names:
                raise ExcelParseError("工作簿 ZIP 条目重复")
            names.add(key)
            total += entry.file_size
            if (entry.file_size > MAX_ZIP_ENTRY_BYTES or total > MAX_ZIP_TOTAL_BYTES
                    or entry.file_size > MAX_ZIP_COMPRESSION_RATIO * max(1, entry.compress_size)):
                raise ExcelParseError("工作簿解压大小或压缩比超过限制")
        if sum(n.startswith("/xl/worksheets/") and n.endswith(".xml") for n in names) > MAX_IMPORT_SHEETS:
            raise ExcelParseError("工作表数量超过限制")
        budget = _WorkbookBudget()
        for entry in entries:
            # Relationships and content types can direct openpyxl to parts with
            # arbitrary extensions. Inspect XML there too, leaving binary media alone.
            xml = archive.read(entry)
            probe = xml.replace(b"\x00", b"")
            if not entry.filename.casefold().endswith((".xml", ".rels")):
                probe = probe.removeprefix(b"\xef\xbb\xbf").removeprefix(b"\xff\xfe").removeprefix(b"\xfe\xff")
                if not probe.lstrip().startswith(b"<"):
                    continue
            upper = probe.upper()
            if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
                raise ExcelParseError("工作簿不允许 XML 实体声明")
            parser = ElementTree.XMLParser(target=budget)
            parser.feed(xml)
            parser.close()


def parse_upload(
    file_bytes: bytes,
    header_mapping: dict[str, str],
    required_headers: list[str] | None = None,
    sheet_index: int = 0,
) -> list[dict[str, Any]]:
    try:
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException
        _validate_archive(file_bytes)
        wb = load_workbook(BytesIO(file_bytes), read_only=True, keep_links=False)
    except (zipfile.BadZipFile, OSError, InvalidFileException, ElementTree.ParseError, ValueError, KeyError) as e:
        raise ExcelParseError(f"文件格式无效，仅支持 .xlsx 格式: {e}")

    try:
        if len(wb.worksheets) > MAX_IMPORT_SHEETS:
            raise ExcelParseError("工作表数量超过限制")
        if sheet_index < 0 or sheet_index >= len(wb.worksheets):
            raise ExcelParseError("工作表不存在")
        ws = wb.worksheets[sheet_index]
        if (ws.max_row or 0) > MAX_IMPORT_ROWS + 1 or (ws.max_column or 0) > MAX_IMPORT_COLUMNS:
            raise ExcelParseError("工作表行数或列数超过限制")
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))

        col_map: dict[int, str] = {}
        matched_headers: set[str] = set()
        for col_idx, header in enumerate(header_row):
            if header:
                header_clean = str(header).strip().lower()
                for cn_header, internal_key in header_mapping.items():
                    if cn_header.strip().lower() == header_clean:
                        col_map[col_idx] = internal_key
                        matched_headers.add(cn_header.strip().lower())
                        break

        if required_headers:
            for req in required_headers:
                if req.strip().lower() not in matched_headers:
                    raise ExcelParseError(f"缺少必需表头：{req}")

        rows = []
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if row_idx > MAX_IMPORT_ROWS + 1:
                raise ExcelParseError("导入行数超过限制")
            record = {}
            all_none = True
            for col_idx, internal_key in col_map.items():
                value = row[col_idx] if col_idx < len(row) else None
                if value is not None:
                    # trim 字符串值，避免 "   " 通过必填校验
                    if isinstance(value, str):
                        value = value.strip()
                    if value is not None and value != "":
                        record[internal_key] = value
                        all_none = False
            if not all_none:
                rows.append({"_row": row_idx, **record})

        return rows
    finally:
        wb.close()


def coerce_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, float):
        try:
            from openpyxl.utils.datetime import from_excel
            converted = from_excel(value)
        except (OverflowError, ValueError):
            return None
        # Fractional serials below one day can decode to a time without a date.
        return converted if isinstance(converted, datetime) else None
    if isinstance(value, str):
        s = value.strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(s)
        except ValueError:
            return None
    return None


def coerce_int_strict(value: Any) -> int:
    # bool is an int subclass, but spreadsheet TRUE/FALSE values are not valid
    # quantities and must not silently become 1/0 during business imports.
    if isinstance(value, bool):
        raise ValueError(f"必须为整数，不能为布尔值: {value}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"必须为整数，不能为小数: {value}")
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if not s or '.' in s or not s.lstrip('-').isdigit():
            raise ValueError(f"必须为整数: {value}")
        return int(s)
    raise ValueError(f"无法转换为整数: {value}")
