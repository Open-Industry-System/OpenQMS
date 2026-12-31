"""Single-use, isolated XLSX subprocess. Only data crosses the pipe, never ORM objects."""
import json
import sys
from io import BytesIO
from pathlib import Path


def _limits():
    if sys.platform == "linux":
        import resource

        for key, value in (
            (resource.RLIMIT_CPU, 20),
            (resource.RLIMIT_AS, 512 * 1024**2),
            (resource.RLIMIT_FSIZE, 96 * 1024**2),
            (resource.RLIMIT_CORE, 0),
        ):
            resource.setrlimit(key, (value, value))


def _write(stream):
    from datetime import datetime

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.utils import get_column_letter

    from app.utils.excel import HEADER_ALIGN, HEADER_FILL, HEADER_FONT

    book = Workbook(write_only=True)
    for title in stream:
        name, date_columns = json.loads(title)
        sheet = book.create_sheet(name)
        rows = [json.loads(line) for line in iter(stream.readline, b"\n")]
        if rows:
            sheet.freeze_panes = "B2"
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(rows[0]))}{len(rows)}"
        for col, values in enumerate(zip(*rows), 1):
            width = max(len(str(value or "")) for value in values) + 2
            sheet.column_dimensions[get_column_letter(col)].width = min(40, max(10, width))
        for index, row in enumerate(rows):
            if index:
                for col in date_columns:
                    if row[col] is not None:
                        row[col] = datetime.fromisoformat(row[col])
            # Write-only mode omits empty cells and emits no sheet dimensions.
            # Anchor the final column with an empty inline string (read back as None).
            if row and row[-1] is None:
                row[-1] = ""
            cells = []
            for value in row:
                if isinstance(value, str):
                    value = ILLEGAL_CHARACTERS_RE.sub("", value)
                cell = WriteOnlyCell(sheet, value)
                if isinstance(value, str):
                    cell.data_type = "s"
                if not index:
                    cell.font, cell.fill, cell.alignment = HEADER_FONT, HEADER_FILL, HEADER_ALIGN
                cells.append(cell)
            sheet.append(cells)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def main():
    _limits()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.utils.excel import ExcelParseError, MAX_UPLOAD_BYTES, parse_upload

    stream = sys.stdin.buffer
    if sys.argv[1] == "parse":
        mapping, required = json.loads(stream.readline())
        try:
            rows = parse_upload(stream.read(MAX_UPLOAD_BYTES + 1), mapping, required)
        except ExcelParseError as exc:
            message = str(exc)
            if message.startswith("文件格式无效"):
                message = "文件格式无效，仅支持 .xlsx 格式"
            sys.stdout.buffer.write(message.encode())
            return 2
        except (StopIteration, ValueError, TypeError, IndexError, KeyError, OSError):
            sys.stdout.buffer.write("工作簿内容无效".encode())
            return 2
        result = json.dumps(rows, ensure_ascii=False, default=str).encode()
    elif sys.argv[1] == "write":
        result = _write(stream)
    else:
        return 1
    if len(result) > 32 * 1024**2:
        return 1
    sys.stdout.buffer.write(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
