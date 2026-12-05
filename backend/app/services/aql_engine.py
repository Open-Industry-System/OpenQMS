"""Single-sampling plans from GB/T 2828.1-2012, tables 1 and 2-A through 2-C."""

STANDARD = "GB/T 2828.1-2012"
_LEVELS = ("S-1", "S-2", "S-3", "S-4", "I", "II", "III")
_LOT_CODES = (
    (8, "AAAAAAB"),
    (15, "AAAAABC"),
    (25, "AABBBCD"),
    (50, "ABBCCDE"),
    (90, "BBCCCEF"),
    (150, "BBCDDFG"),
    (280, "BCDEEGH"),
    (500, "BCDEFHJ"),
    (1200, "CCEFGJK"),
    (3200, "CDEGHKL"),
    (10000, "CDFGJLM"),
    (35000, "CDFHKMN"),
    (150000, "DEGJLNP"),
    (500000, "DEGJMPQ"),
    (float("inf"), "DEHKNQR"),
)
AQL_VALUES = (
    0.010, 0.015, 0.025, 0.040, 0.065, 0.10, 0.15, 0.25, 0.40, 0.65,
    1.0, 1.5, 2.5, 4.0, 6.5, 10.0, 15.0, 25.0, 40.0, 65.0, 100.0,
    150.0, 250.0, 400.0, 650.0, 1000.0,
)
_CODES = "ABCDEFGHJKLMNPQRS"
_FULL_SIZES = (2, 3, 5, 8, 13, 20, 32, 50, 80, 125, 200, 315, 500, 800, 1250, 2000, 3150)
_REDUCED_SIZES = (2, 2, 2, 3, 5, 8, 13, 20, 32, 50, 80, 125, 200, 315, 500, 800)

# Each row starts at the zero-based AQL column indicated. Numeric cells are Ac
# (Re is Ac + 1). Cells before/after the provided sequence point down/up.
_NORMAL = (
    (14, "0 v v 1 2 3 5 7 10 14 21 30"),
    (13, "0 ^ v 1 2 3 5 7 10 14 21 30 44"),
    (12, "0 ^ v 1 2 3 5 7 10 14 21 30 44"),
    (11, "0 ^ v 1 2 3 5 7 10 14 21 30 44"),
    (10, "0 ^ v 1 2 3 5 7 10 14 21 30 44"),
    (9, "0 ^ v 1 2 3 5 7 10 14 21"),
    (8, "0 ^ v 1 2 3 5 7 10 14 21"),
    (7, "0 ^ v 1 2 3 5 7 10 14 21"),
    (6, "0 ^ v 1 2 3 5 7 10 14 21"),
    (5, "0 ^ v 1 2 3 5 7 10 14 21"),
    (4, "0 ^ v 1 2 3 5 7 10 14 21"),
    (3, "0 ^ v 1 2 3 5 7 10 14 21"),
    (2, "0 ^ v 1 2 3 5 7 10 14 21"),
    (1, "0 ^ v 1 2 3 5 7 10 14 21"),
    (0, "0 ^ v 1 2 3 5 7 10 14 21"),
    (0, "^ ^ 1 2 3 5 7 10 14 21"),
)
_TIGHTENED = (
    (15, "0 v v 1 2 3 5 8 12 18 27"),
    (14, "0 v v 1 2 3 5 8 12 18 27 41"),
    (13, "0 v v 1 2 3 5 8 12 18 27 41"),
    (12, "0 v v 1 2 3 5 8 12 18 27 41"),
    (11, "0 v v 1 2 3 5 8 12 18 27 41"),
    (10, "0 v v 1 2 3 5 8 12 18"),
    (9, "0 v v 1 2 3 5 8 12 18"),
    (8, "0 v v 1 2 3 5 8 12 18"),
    (7, "0 v v 1 2 3 5 8 12 18"),
    (6, "0 v v 1 2 3 5 8 12 18"),
    (5, "0 v v 1 2 3 5 8 12 18"),
    (4, "0 v v 1 2 3 5 8 12 18"),
    (3, "0 v v 1 2 3 5 8 12 18"),
    (2, "0 v v 1 2 3 5 8 12 18"),
    (1, "0 v v 1 2 3 5 8 12 18"),
    (0, "0 ^ v 1 2 3 5 8 12 18"),
    (0, "^ ^ 1 2 3 5 8 12 18"),
)
_REDUCED = (
    (14, "0 v v 1 2 3 5 7 10 14 21 30"),
    (13, "0 ^ v v 1 2 3 5 7 10 14 21 30"),
    (12, "0 ^ v v 1 2 3 5 6 8 10 14 21"),
    (11, "0 ^ v v 1 2 3 5 6 8 10 14 21"),
    (10, "0 ^ v v 1 2 3 5 6 8 10 14 21"),
    (9, "0 ^ v v 1 2 3 5 6 8 10"),
    (8, "0 ^ v v 1 2 3 5 6 8 10"),
    (7, "0 ^ v v 1 2 3 5 6 8 10"),
    (6, "0 ^ v v 1 2 3 5 6 8 10"),
    (5, "0 ^ v v 1 2 3 5 6 8 10"),
    (4, "0 ^ v v 1 2 3 5 6 8 10"),
    (3, "0 ^ v v 1 2 3 5 6 8 10"),
    (2, "0 ^ v v 1 2 3 5 6 8 10"),
    (1, "0 ^ v v 1 2 3 5 6 8 10"),
    (0, "0 ^ ^ v 1 2 3 5 6 8 10"),
    (0, "^ ^ ^ 1 2 3 5 6 8 10"),
)
_TABLES = {
    "normal": ("2-A", _FULL_SIZES, _NORMAL),
    "tightened": ("2-B", _FULL_SIZES, _TIGHTENED),
    "reduced": ("2-C", _REDUCED_SIZES, _REDUCED),
}


def _table_cell(row: tuple[int, str], column: int) -> str:
    start, cells = row
    values = cells.split()
    offset = column - start
    if offset < 0:
        return "v"
    if offset >= len(values):
        return "^"
    return values[offset]


def calculate_aql_plan(
    lot_qty: int,
    aql_level: float,
    inspection_level: str = "II",
    *,
    sampling_standard: str = STANDARD,
    inspection_regime: str = "normal",
) -> dict:
    if lot_qty < 2:
        raise ValueError("批量必须 ≥ 2")
    if inspection_level not in _LEVELS:
        raise ValueError("无此检验水平")
    if sampling_standard != STANDARD:
        raise ValueError("不支持此抽样标准版本")
    if inspection_regime not in _TABLES:
        raise ValueError("无此检验严格度")
    aql_level = float(aql_level)
    if aql_level not in AQL_VALUES:
        raise ValueError("此 AQL 不在选定标准的表中")

    level_index = _LEVELS.index(inspection_level)
    code_letter = next(codes[level_index] for upper, codes in _LOT_CODES if lot_qty <= upper)
    table_name, sizes, rows = _TABLES[inspection_regime]
    row_index = _CODES.index(code_letter)
    column = AQL_VALUES.index(aql_level)
    cell = _table_cell(rows[row_index], column)
    if cell in ("v", "^"):
        step = 1 if cell == "v" else -1
        end = len(rows) if step == 1 else -1
        for candidate in range(row_index + step, end, step):
            cell = _table_cell(rows[candidate], column)
            if cell.isdecimal():
                row_index = candidate
                break
        else:
            raise ValueError("选定列的箭头没有对应方案")

    sample_size = sizes[row_index]
    accept = int(cell)
    return {
        "code_letter": code_letter,
        "resolved_code_letter": _CODES[row_index],
        "sample_size": min(lot_qty, sample_size),
        "full_inspection": sample_size >= lot_qty,
        "accept_number": accept,
        "reject_number": accept + 1,
        "aql_level": aql_level,
        "inspection_level": inspection_level,
        "sampling_standard": sampling_standard,
        "inspection_regime": inspection_regime,
        "table": table_name,
    }
