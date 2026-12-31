"""Fail closed on oversized reports. Never silently truncate quality evidence."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import Text, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

from app.services.excel_jobs import excel_slot
from app.utils.excel import MAX_EXPORT_ROWS

REPORT_TIMEOUT = 30
MAX_SOURCE_BYTES = 16 * 1024**2


@asynccontextmanager
async def report_slot(user_id):
    """Charge admission and deadline before the first report query."""
    with excel_slot(user_id):
        try:
            async with asyncio.timeout(REPORT_TIMEOUT):
                yield
        except TimeoutError:
            raise HTTPException(503, "REPORT_TIMEOUT", headers={"Retry-After": "5"}) from None


def too_large():
    return HTTPException(422, "REPORT_LIMIT")


def _units(sample, json_paths):
    count = func.count()
    # Paths are declared by report builders, never supplied by clients.
    # Count nested evidence in the same snapshot as the byte/row gate.
    for column, paths in (json_paths or {}).items():
        for path in paths:
            matches = func.jsonb_path_query_array(cast(sample.c[column], JSONB), cast(path, JSONPATH))
            count += func.coalesce(func.sum(func.jsonb_array_length(matches)), 0)
    return count


@dataclass
class ReportBudget:
    rows: int = MAX_EXPORT_ROWS
    size: int = MAX_SOURCE_BYTES

    async def reserve(self, db, query, *, cap=None, json_paths: dict[str, list[str]] | None = None):
        """Count scoped candidates plus one, including expanded JSON evidence.

        Called under a parent lock for inspection/chart data. For moving supplier
        data, fetch() also checks the actual rows in the retrieval statement.
        """
        limit = min(cap, self.rows) if cap is not None else self.rows
        sample = query.order_by(None).limit(limit + 1).subquery()
        count = _units(sample, json_paths)
        size = func.sum(func.octet_length(cast(func.row_to_json(sample.table_valued()), Text)))
        rows, used = (await db.execute(select(count, size).select_from(sample))).one()
        if rows > limit or (used or 0) > self.size:
            raise too_large()
        self.rows -= rows
        self.size -= used or 0

    async def fetch(self, db, query, *, penalties=False, json_paths: dict[str, list[str]] | None = None):
        """Gate the *same* candidate set that will cross the database boundary."""
        sample = query.limit(self.rows + 1).cte()
        count = _units(sample, json_paths)
        if penalties:
            count += func.coalesce(func.sum(func.jsonb_array_length(sample.c.review_data["penalty_details"])), 0)
        size = func.sum(func.octet_length(cast(func.row_to_json(sample.table_valued()), Text)))
        totals = select(count.label("units"), func.coalesce(size, 0).label("bytes_used")).select_from(sample).cte()
        # The outer join returns only the totals with null data when over budget.
        fits = (totals.c.units <= self.rows) & (totals.c.bytes_used <= self.size)
        result = await db.execute(query.add_columns(totals.c.units, totals.c.bytes_used).from_statement(
            select(sample, totals).select_from(totals.outerjoin(sample, fits))
        ))
        rows = result.all()
        units, used = rows[0][-2:]
        if units > self.rows or used > self.size:
            raise too_large()
        self.rows -= units
        self.size -= used
        return rows if units else []
