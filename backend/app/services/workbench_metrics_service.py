from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.product_line import ProductLine
from app.models.supplier import SupplierSCAR
from app.services.iqc_inspection_service import formal_abnormal_receipt_conditions, judgment_window_conditions
from app.services.quality_goal_results import _iqc_sources
from app.state_machines.eightd_state import is_capa_open_value

FACTORY_ZONE = ZoneInfo("Asia/Shanghai")
FORMAL_SCAR_STATES = {"pending_approval", "open", "in_progress", "responded", "verified"}
SOURCE_MODULES = {"open_capa": Module.CAPA, "abnormal_iqc": Module.IQC, "active_scar": Module.SCAR}
SOURCE_PAGES = {"open_capa": "/capa", "abnormal_iqc": "/iqc/inspections", "active_scar": "/scars"}


@dataclass(frozen=True)
class WorkbenchWindow:
    period_start: date
    period_end: date
    as_of: datetime

    @property
    def start_at(self) -> datetime:
        return datetime.combine(self.period_start, time.min, FACTORY_ZONE)

    @property
    def end_exclusive(self) -> datetime:
        return datetime.combine(self.period_end + timedelta(days=1), time.min, FACTORY_ZONE)


def window(start: date | None, end: date | None, as_of: datetime | None) -> WorkbenchWindow:
    cutoff = as_of or datetime.now(UTC)
    previous_month_end = cutoff.astimezone(FACTORY_ZONE).date().replace(day=1) - timedelta(days=1)
    last = end or (start.replace(day=monthrange(start.year, start.month)[1]) if start else previous_month_end)
    first = start or last.replace(day=1)
    if first > last or last == date.max:
        raise ValueError("统计起日须在有效截止日之前")
    return WorkbenchWindow(first, last, cutoff)


async def active_factory_lines(db: AsyncSession, scope: RequestScope, product_line: str | None = None) -> dict[UUID, list[str]]:
    stmt = (
        select(ProductLine.factory_id, ProductLine.code)
        .join(Factory, Factory.id == ProductLine.factory_id)
        .where(Factory.is_active.is_(True), ProductLine.is_active.is_(True))
        .order_by(ProductLine.factory_id, ProductLine.code)
    )
    if scope.effective_factory_id is not None:
        stmt = stmt.where(ProductLine.factory_id == scope.effective_factory_id)
    elif scope.factory_scope.accessible_factory_ids is not None:
        stmt = stmt.where(ProductLine.factory_id.in_(scope.factory_scope.accessible_factory_ids))
    if scope.pl_scope.mode != "ALL":
        stmt = stmt.where(ProductLine.code.in_(scope.pl_scope.codes or []))
    if product_line is not None:
        stmt = stmt.where(ProductLine.code == product_line)
    result = {}
    for factory_id, code in (await db.execute(stmt)).all():
        result.setdefault(factory_id, []).append(code)
    return result


async def readable_sources(db: AsyncSession, scope: RequestScope) -> set[str]:
    return {name for name, module in SOURCE_MODULES.items()
            if await get_user_permission(scope.user, module, db) >= PermissionLevel.VIEW}


def _transition_previous(event: AuditLog) -> str | None:
    data = event.changed_fields or {}
    status = data.get("status")
    return data.get("old_status") or data.get("from_status") or (
        status.get("before") if isinstance(status, dict) else None
    ) or (event.old_values or {}).get("status")


async def _later_transitions(db, table, record_ids, factory_id, cutoff) -> dict[UUID, str]:
    if not record_ids:
        return {}
    source = await db.scalars(select(AuditLog).where(
        AuditLog.table_name == table, AuditLog.record_id.in_(record_ids), AuditLog.operated_at > cutoff,
        AuditLog.action.in_(["TRANSITION", "REOPEN", "APPROVE_CLOSURE", "ARCHIVE"]),
    ).order_by(AuditLog.operated_at, AuditLog.log_id))
    previous = {}
    for event in source:
        if event.factory_id not in {None, factory_id}:
            continue
        old_status = _transition_previous(event)
        if old_status:
            previous.setdefault(event.record_id, old_status)
    return previous


def _source_row(record_id, number, status, line, path):
    return {"source_id": str(record_id), "document_no": number, "status": status, "product_line_code": line,
            "detail_url": f"{path}/{record_id}"}


async def _capa_rows(db, factory_id, lines, report: WorkbenchWindow):
    rows = (await db.execute(select(
        CAPAEightD.report_id, CAPAEightD.document_no, CAPAEightD.status, CAPAEightD.product_line_code,
    ).where(
        CAPAEightD.factory_id == factory_id, CAPAEightD.product_line_code.in_(lines), CAPAEightD.created_at <= report.as_of,
    ).order_by(CAPAEightD.document_no))).all()
    previous = await _later_transitions(db, CAPAEightD.__tablename__, [row[0] for row in rows], factory_id, report.as_of)
    return [_source_row(identifier, number, state, line, "/capa") for identifier, number, status, line in rows
            if is_capa_open_value(state := previous.get(identifier, status))]


async def _iqc_rows(db, factory_id, lines, report: WorkbenchWindow):
    rows = await db.execute(select(
        IqcInspection.inspection_id, IqcInspection.inspection_no, IqcInspection.inspection_result,
        IqcInspection.product_line_code, IqcInspection.lot_no,
    ).where(
        IqcInspection.factory_id == factory_id, IqcInspection.product_line_code.in_(lines),
        *formal_abnormal_receipt_conditions(),
        *judgment_window_conditions(report.period_start, report.period_end, report.as_of),
    ).order_by(IqcInspection.judged_at, IqcInspection.inspection_no))
    return [_source_row(identifier, number, status, line, "/iqc/inspections") | {"lot_no": lot}
            for identifier, number, status, line, lot in rows]


async def _scar_rows(db, factory_id, lines, report: WorkbenchWindow):
    rows = (await db.execute(select(
        SupplierSCAR.scar_id, SupplierSCAR.scar_no, SupplierSCAR.status, SupplierSCAR.product_line_code,
    ).where(
        SupplierSCAR.factory_id == factory_id, SupplierSCAR.product_line_code.in_(lines), SupplierSCAR.created_at <= report.as_of,
    ).order_by(SupplierSCAR.scar_no))).all()
    previous = await _later_transitions(db, SupplierSCAR.__tablename__, [row[0] for row in rows], factory_id, report.as_of)
    return [_source_row(identifier, number, state, line, "/scars") for identifier, number, status, line in rows
            if (state := previous.get(identifier, status)) in FORMAL_SCAR_STATES]


async def metric_rows(db, metric: str, factory_id: UUID, lines: list[str], report: WorkbenchWindow) -> list[dict]:
    reader = {"open_capa": _capa_rows, "abnormal_iqc": _iqc_rows, "active_scar": _scar_rows}[metric]
    return await reader(db, factory_id, lines, report)


def _drilldown(metric: str, scopes: dict[UUID, list[str]], report: WorkbenchWindow) -> str:
    query = {"period_start": report.period_start.isoformat(), "period_end": report.period_end.isoformat(),
             "as_of": report.as_of.isoformat()}
    if metric == "abnormal_iqc":
        query |= {"date_from": query["period_start"], "date_to": query["period_end"], "date_basis": "judged_at",
                  "workbench_metric": "abnormal_iqc"}
    if len(scopes) == 1:
        factory_id, lines = next(iter(scopes.items()))
        query["factory_id"] = str(factory_id)
        if len(lines) == 1:
            query["product_line_code"] = lines[0]
    return f"{SOURCE_PAGES[metric]}?{urlencode(query)}"


async def quality_data(db, scopes: dict[UUID, list[str]], allowed: set[str], report: WorkbenchWindow) -> dict:
    result = {}
    for metric in SOURCE_MODULES:
        if metric not in allowed:
            continue
        known_ids = []
        missing = []
        for factory_id, lines in scopes.items():
            try:
                async with db.begin_nested():
                    rows = await metric_rows(db, metric, factory_id, lines, report)
            except (DBAPIError, TimeoutError):
                missing.append(str(factory_id))
                continue
            known_ids.extend(row["source_id"] for row in rows)
        state = "known" if not missing else "unavailable" if len(missing) == len(scopes) else "partial"
        result[metric] = {
            "status": state, "count": len(known_ids) if state == "known" else None, "known_count": len(known_ids),
            "source_ids": known_ids, "missing_factory_ids": missing, "reason": "部分来源查询未完成" if missing else None,
            "period_start": report.period_start.isoformat(), "period_end": report.period_end.isoformat(),
            "as_of": report.as_of.isoformat(), "detail_url": _drilldown(metric, scopes, report),
        }
    return result


async def first_pass_rate(db, factory_id: UUID, lines: list[str], report: WorkbenchWindow) -> dict:
    numerator, denominator = 0, 0
    try:
        async with db.begin_nested():
            for line in lines:
                sources, missing = await _iqc_sources(db, factory_id, line, report.start_at, report.end_exclusive, report.as_of)
                if missing:
                    return {"status": "unavailable", "value": None, "reason": "来料首次判定来源不完整"}
                numerator += sum(row["numerator"] for row in sources)
                denominator += sum(row["denominator"] for row in sources)
    except (DBAPIError, TimeoutError):
        return {"status": "unavailable", "value": None, "reason": "来料首次判定来源暂不可读"}
    if not denominator:
        return {"status": "unavailable", "value": None, "reason": "统计期无正式首次判定"}
    return {
        "status": "known", "value": numerator * 100 / denominator,
        "numerator": numerator, "denominator": denominator,
    }
