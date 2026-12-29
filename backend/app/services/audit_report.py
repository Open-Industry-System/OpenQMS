"""Shared limits for internal and customer audit evidence workbooks."""

from sqlalchemy import select

from app.models.factory import Factory
from app.services.report_budget import MAX_SOURCE_BYTES, too_large
from app.utils.excel import MAX_EXPORT_ROWS


async def factory_label(db, budget, factory_id):
    rows = await budget.fetch(db, select(Factory.name).where(Factory.id == factory_id))
    return rows[0].name if rows else str(factory_id)


class AuditWorkbook:
    """Bound expansion before accumulating repeated labels or rendered JSON."""

    def __init__(self, headers):
        self.sheets = {title: [headings] for title, headings in headers.items()}
        self.rows = MAX_EXPORT_ROWS
        self.size = MAX_SOURCE_BYTES

    def append(self, title, values):
        if self.rows <= 0:
            raise too_large()
        self.rows -= 1
        for value in values:
            if isinstance(value, str):
                if len(value) > 32767:
                    raise too_large()
                self.size -= len(value.encode())
                if self.size < 0:
                    raise too_large()
        self.sheets[title].append(values)
