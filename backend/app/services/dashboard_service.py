import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import PermissionLevel
from app.models.capa import CAPAEightD
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.state_machines.eightd_state import capa_open_clause

DEFAULT_LAYOUT = {
    "lg": [
        {"i": "kpi-pending", "type": "kpi_pending_actions", "x": 0, "y": 0, "w": 3, "h": 2},
        {"i": "kpi-overdue", "type": "kpi_overdue_tasks", "x": 3, "y": 0, "w": 3, "h": 2},
        {"i": "kpi-risk", "type": "kpi_high_risk_items", "x": 6, "y": 0, "w": 3, "h": 2},
        {"i": "kpi-trend", "type": "kpi_month_trend", "x": 9, "y": 0, "w": 3, "h": 2},
        {"i": "alert-fmea", "type": "alert_high_rpn_fmea", "x": 0, "y": 2, "w": 4, "h": 4},
        {"i": "alert-capa", "type": "alert_overdue_capa", "x": 4, "y": 2, "w": 4, "h": 4},
        {"i": "alert-ppm", "type": "alert_high_ppm_suppliers", "x": 8, "y": 2, "w": 4, "h": 4},
        {"i": "recent-actions", "type": "recent_actions", "x": 0, "y": 6, "w": 12, "h": 3},
    ]
}

WIDGET_MODULE_MAP = {
    "kpi_pending_actions": "dashboard",
    "kpi_overdue_tasks": "capa",
    "kpi_high_risk_items": "fmea",
    "kpi_month_trend": "fmea",
    "alert_high_rpn_fmea": "fmea",
    "alert_overdue_capa": "capa",
    "alert_high_ppm_suppliers": "supplier",
    "recent_actions": "dashboard",
    "spc_abnormal_count": "spc",
    "spc_capability_summary": "spc",
    "msa_gauge_expiry": "msa",
    "iqc_pending_inspections": "iqc",
    "mes_equipment_status": "mes",
    "supplier_ppm_trend": "supplier",
    "quality_trend_ai_summary": "dashboard",
}

WIDGET_MIN_SIZES = {
    "kpi_pending_actions": {"w": 2, "h": 2},
    "kpi_overdue_tasks": {"w": 2, "h": 2},
    "kpi_high_risk_items": {"w": 2, "h": 2},
    "kpi_month_trend": {"w": 2, "h": 2},
    "alert_high_rpn_fmea": {"w": 3, "h": 3},
    "alert_overdue_capa": {"w": 3, "h": 3},
    "alert_high_ppm_suppliers": {"w": 3, "h": 3},
    "recent_actions": {"w": 6, "h": 2},
    "spc_abnormal_count": {"w": 2, "h": 2},
    "spc_capability_summary": {"w": 3, "h": 3},
    "msa_gauge_expiry": {"w": 2, "h": 2},
    "iqc_pending_inspections": {"w": 2, "h": 2},
    "mes_equipment_status": {"w": 3, "h": 2},
    "supplier_ppm_trend": {"w": 3, "h": 3},
    "quality_trend_ai_summary": {"w": 6, "h": 4},
}


async def _user_can_view_module(user, module: str, db: AsyncSession) -> bool:
    from app.core.permissions import Module, PermissionLevel, get_user_permission

    level = await get_user_permission(user, Module(module), db)
    return level >= PermissionLevel.VIEW


async def filter_layout_by_permissions(layout: dict, user, db: AsyncSession) -> dict:
    filtered_layout = dict(layout or {})
    access = DashboardAccess(await readable_modules(db, user), ())
    widgets = []
    for item in (layout or {}).get("lg", []):
        if access.allows_widget(item.get("type")):
            widgets.append(dict(item))
    filtered_layout["lg"] = widgets
    return filtered_layout


async def get_default_layout(db: AsyncSession, user) -> dict:
    return await filter_layout_by_permissions(DEFAULT_LAYOUT, user, db)


@dataclass(frozen=True)
class DashboardAccess:
    """Source grants and factory bounds for one request. Empty sets grant nothing."""

    modules: frozenset[str]
    factory_ids: tuple[uuid.UUID, ...] | None

    def restrict(self, query, model, codes, *, line="product_line_code"):
        if self.factory_ids is not None:
            query = query.where(model.factory_id.in_(self.factory_ids))
        if codes is not None:
            query = query.where(getattr(model, line).in_(codes))
        return query

    def allows_widget(self, kind):
        if kind == "alert_high_ppm_suppliers":
            return {"supplier", "iqc", "customer_quality"} <= self.modules
        if kind == "supplier_ppm_trend":
            return {"supplier", "iqc"} <= self.modules
        return WIDGET_MODULE_MAP.get(kind) in self.modules


async def readable_modules(db, user) -> frozenset[str]:
    permitted = await db.scalars(
        select(RolePermission.module).where(
            RolePermission.role_id == user.role_id,
            RolePermission.permission_level >= PermissionLevel.VIEW,
        )
    )
    return frozenset(permitted)


async def dashboard_access(db: AsyncSession, scope) -> DashboardAccess:
    permitted = await readable_modules(db, scope.user)
    factories = scope.factory_scope.accessible_factory_ids
    if scope.effective_factory_id is not None:
        factories = [scope.effective_factory_id]
    return DashboardAccess(permitted, None if factories is None else tuple(factories))


async def _risks(db, access, codes):
    """Yield computed risk rows only for authorized FMEAs."""
    from app.utils.fmea_graph import build_rpn_rows

    if "fmea" not in access.modules:
        return
    docs = select(FMEADocument.fmea_id, FMEADocument.document_no, FMEADocument.graph_data, FMEADocument.fmea_type)
    for doc_id, doc_no, graph, fmea_type in await db.execute(access.restrict(docs, FMEADocument, codes)):
        if not isinstance(graph, dict):
            continue
        for row in build_rpn_rows(graph.get("nodes", []), graph.get("edges", []), fmea_type):
            s, o, d = row.get("severity", 0), row.get("occurrence", 0), row.get("detection", 0)
            if s > 0 and o > 0 and d > 0:
                yield doc_id, doc_no, row.get("failure_mode", ""), s * o * d


def _overdue():
    return capa_open_clause(CAPAEightD.status), CAPAEightD.due_date < datetime.now(UTC).date()


async def get_dashboard(db: AsyncSession, *, access: DashboardAccess, product_line_codes=None) -> dict:
    codes = product_line_codes
    kpi, trends = {}, {}
    if "fmea" in access.modules:
        base = access.restrict(select(func.count(FMEADocument.fmea_id)), FMEADocument, codes)
        kpi["total_fmea"] = await db.scalar(base) or 0
        kpi["approved_fmea"] = await db.scalar(base.where(FMEADocument.status == "approved")) or 0
        total = count = high = 0
        async for _, _, _, rpn in _risks(db, access, codes):
            total += rpn
            count += 1
            high += rpn >= 100
        kpi.update(avg_rpn=round(total / count) if count else 0, high_rpn_count=high)
        trends["fmea_by_status"] = {}

    if "capa" in access.modules:
        base = access.restrict(select(func.count(CAPAEightD.report_id)), CAPAEightD, codes)
        total = await db.scalar(base) or 0
        opened = await db.scalar(base.where(capa_open_clause(CAPAEightD.status))) or 0
        overdue = await db.scalar(base.where(*_overdue())) or 0
        kpi.update(total_capa=total, open_capa=opened, overdue_capa=overdue)
        trends["capa_by_status"] = {"open": opened, "closed": total - opened}

    if "special_characteristic" in access.modules:
        from app.models.special_characteristic import SpecialCharacteristic as SC

        base = access.restrict(select(func.count(SC.sc_id)), SC, codes)
        kpi["total_safety"] = await db.scalar(base.where(SC.is_safety_related.is_(True))) or 0
        kpi["pending_safety_approval"] = await db.scalar(base.where(SC.safety_approval_status == "submitted")) or 0
        kpi["safety_suggestions"] = await db.scalar(base.where(SC.is_safety_suggested.is_(True))) or 0

    if "management_review" in access.modules:
        from app.models.management_review import ManagementReview, ReviewOutput

        base = access.restrict(select(func.count(ManagementReview.review_id)), ManagementReview, codes)
        outputs = select(func.count(ReviewOutput.output_id)).join(
            ManagementReview, (ReviewOutput.review_id == ManagementReview.review_id)
            & (ReviewOutput.factory_id == ManagementReview.factory_id),
        )
        outputs = access.restrict(outputs, ManagementReview, codes)
        total = await db.scalar(outputs) or 0
        verified = await db.scalar(outputs.where(ReviewOutput.status == "verified")) or 0
        kpi["management_review"] = {
            "total_reviews": await db.scalar(base) or 0,
            "closed_reviews": await db.scalar(base.where(ManagementReview.status == "closed")) or 0,
            "total_outputs": total,
            "verified_outputs": verified,
            "pending_verification": await db.scalar(outputs.where(ReviewOutput.status == "completed")) or 0,
            "completion_rate": round(verified / total, 3) if total else 0,
        }

    return {"kpi": kpi, "trends": trends, "alerts": []}


async def get_summary(db: AsyncSession, *, access: DashboardAccess, product_line_codes=None) -> dict:
    # Keep the workbench's stable shape. A missing permission contributes no
    # rows to any query or aggregate, including the pending total.
    codes = product_line_codes
    pending = {"fmea": 0, "capa": 0, "complaint": 0}
    overdue = high = trend = 0
    if "fmea" in access.modules:
        base = access.restrict(select(func.count(FMEADocument.fmea_id)), FMEADocument, codes)
        pending["fmea"] = await db.scalar(base.where(FMEADocument.status.in_(["draft", "in_review"]))) or 0
        async for _, _, _, rpn in _risks(db, access, codes):
            high += rpn >= 100
        current = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        previous = (current - timedelta(days=1)).replace(day=1)
        trend = await db.scalar(base.where(FMEADocument.created_at >= current)) or 0
        trend -= await db.scalar(base.where(
            FMEADocument.created_at >= previous, FMEADocument.created_at < current,
        )) or 0
    if "capa" in access.modules:
        base = access.restrict(select(func.count(CAPAEightD.report_id)), CAPAEightD, codes)
        pending["capa"] = await db.scalar(base.where(capa_open_clause(CAPAEightD.status))) or 0
        overdue = await db.scalar(base.where(*_overdue())) or 0
    if "customer_quality" in access.modules:
        from app.models.customer_quality import CustomerComplaint

        base = access.restrict(select(func.count(CustomerComplaint.complaint_id)), CustomerComplaint, codes)
        pending["complaint"] = await db.scalar(base.where(CustomerComplaint.status == "open")) or 0
    return {
        "pending_actions": sum(pending.values()),
        "overdue_tasks": overdue,
        "high_risk_items": high,
        "month_trend": trend,
        "pending_breakdown": pending,
    }


async def _supplier_ppm(db, access, codes, *, alerts):
    if not access.allows_widget("alert_high_ppm_suppliers" if alerts else "supplier_ppm_trend"):
        return []
    from app.models.customer_quality import Customer
    from app.models.iqc_inspection import IqcInspection
    from app.models.supplier import Supplier

    lots = func.sum(IqcInspection.lot_qty)
    ppm = func.sum(IqcInspection.defect_qty) * 1_000_000.0 / func.nullif(lots, 0)
    query = (
        select(Supplier.supplier_id, Supplier.name, ppm.label("ppm"))
        .join(IqcInspection, (Supplier.supplier_id == IqcInspection.supplier_id)
              & (Supplier.factory_id == IqcInspection.factory_id))
        .group_by(Supplier.supplier_id, Supplier.name, Supplier.factory_id)
        .having(lots > 0, ppm.is_not(None))
        .order_by(ppm.desc(), Supplier.supplier_id)
        .limit(5)
    )
    query = access.restrict(query, IqcInspection, codes)
    if codes is not None:
        query = query.where(Supplier.product_scope.in_(codes))
    if alerts:
        # Never borrow another factory's customer target.
        target = select(func.min(Customer.ppm_target)).where(
            Customer.factory_id == Supplier.factory_id,
        ).correlate(Supplier).scalar_subquery()
        query = query.having(ppm > case((target > 0, target), else_=500.0))
    return [
        {"supplier_id": str(row.supplier_id), "supplier_name": row.name, "ppm": round(float(row.ppm), 1)}
        for row in await db.execute(query)
    ]


async def get_alerts(db: AsyncSession, *, access: DashboardAccess, product_line_codes=None, types=None) -> dict:
    codes = product_line_codes
    requested = set(WIDGET_MODULE_MAP) if types is None else set(types)
    high_rpn, overdue, high_ppm = [], [], []
    if "alert_high_rpn_fmea" in requested and "fmea" in access.modules:
        async for doc_id, doc_no, name, rpn in _risks(db, access, codes):
            if rpn >= 100:
                high_rpn.append({"fmea_id": str(doc_id), "document_no": doc_no, "node_name": name, "rpn": rpn})
        high_rpn.sort(key=lambda x: x["rpn"], reverse=True)
    if "alert_overdue_capa" in requested and "capa" in access.modules:
        today = datetime.now(UTC).date()
        base = select(CAPAEightD.report_id, CAPAEightD.document_no, CAPAEightD.due_date)
        query = access.restrict(base, CAPAEightD, codes).where(*_overdue()).order_by(CAPAEightD.due_date).limit(5)
        overdue = [
            {"report_id": str(row.report_id), "document_no": row.document_no,
             "overdue_days": (today - row.due_date).days}
            for row in await db.execute(query)
        ]
    if "alert_high_ppm_suppliers" in requested:
        high_ppm = await _supplier_ppm(db, access, codes, alerts=True)
    return {"high_rpn_fmeas": high_rpn[:5], "overdue_capas": overdue, "high_ppm_suppliers": high_ppm}


async def get_recent_actions(db: AsyncSession, user_id: str, limit: int = 5, *,
                             access: DashboardAccess, product_line_codes=None) -> list[dict]:
    from app.models.audit import AuditLog

    query = (
        select(AuditLog.log_id, AuditLog.record_id, AuditLog.table_name,
               AuditLog.action, AuditLog.operated_at)
        .where(AuditLog.operated_by == user_id)
        .where(AuditLog.action != "AI_TREND_INTERPRET")
        .where(AuditLog.table_name != "quality_trends")
        .order_by(AuditLog.operated_at.desc())
        .limit(limit)
    )
    if access.factory_ids is not None:
        query = query.where(AuditLog.factory_id.in_(access.factory_ids))
    # Resolve business document references only while the source record
    # remains visible. Filter before limiting to the most recent actions.
    from app.models.customer_quality import CustomerComplaint
    from app.models.iqc_inspection import IqcInspection
    from app.models.management_review import ManagementReview
    from app.models.special_characteristic import SpecialCharacteristic
    from app.models.supplier import Supplier

    for module, model, pk in (
        ("fmea", FMEADocument, FMEADocument.fmea_id),
        ("capa", CAPAEightD, CAPAEightD.report_id),
        ("iqc", IqcInspection, IqcInspection.inspection_id),
        ("supplier", Supplier, Supplier.supplier_id),
        ("customer_quality", CustomerComplaint, CustomerComplaint.complaint_id),
        ("management_review", ManagementReview, ManagementReview.review_id),
        ("special_characteristic", SpecialCharacteristic, SpecialCharacteristic.sc_id),
    ):
        unrelated = AuditLog.table_name != model.__tablename__
        if module in access.modules:
            line = "product_scope" if model is Supplier else "product_line_code"
            ids = access.restrict(select(pk), model, product_line_codes, line=line)
            query = query.where(or_(unrelated, AuditLog.record_id.in_(ids)))
        else:
            query = query.where(unrelated)
    result = await db.execute(query)
    logs = result.all()

    actions = []
    for log in logs:
        entity_no = ""
        if log.table_name == "fmea_documents":
            q = select(FMEADocument.document_no).where(FMEADocument.fmea_id == log.record_id)
            entity_no = await db.scalar(q) or ""
        elif log.table_name == "capa_eightd":
            q = select(CAPAEightD.document_no).where(CAPAEightD.report_id == log.record_id)
            entity_no = await db.scalar(q) or ""

        actions.append({
            "log_id": str(log.log_id),
            "record_id": str(log.record_id),
            "table_name": log.table_name,
            "entity_no": entity_no,
            "action": log.action,
            "operated_at": log.operated_at.isoformat(),
        })

    return actions


async def get_widgets_data(
    db: AsyncSession,
    types: list[str],
    product_line_codes: list[str] | None,
    user_id: str,
    *,
    access: DashboardAccess,
    quality_trend_allowed_modules: set[str] | None = None,
) -> dict:
    result = {
        "kpi": {},
        "alerts": {},
        "recent_actions": [],
        "spc": {},
        "msa": {},
        "iqc": {},
        "mes": {},
        "supplier": {},
        "quality_trend": {},
        "errors": {},
    }

    types = [kind for kind in types if access.allows_widget(kind)]
    needs_kpi = any(widget_type.startswith("kpi_") for widget_type in types)
    needs_alerts = any(widget_type.startswith("alert_") for widget_type in types)
    needs_recent = "recent_actions" in types
    needs_spc = any(widget_type.startswith("spc_") for widget_type in types)
    needs_msa = any(widget_type.startswith("msa_") for widget_type in types)
    needs_iqc = any(widget_type.startswith("iqc_") for widget_type in types)
    needs_mes = any(widget_type.startswith("mes_") for widget_type in types)
    needs_supplier = any(widget_type.startswith("supplier_") for widget_type in types)

    if needs_kpi:
        try:
            summary = await get_summary(db, product_line_codes=product_line_codes, access=access)
            result["kpi"] = {
                "pending_actions": summary.get("pending_actions", 0),
                "overdue_tasks": summary.get("overdue_tasks", 0),
                "high_risk_items": summary.get("high_risk_items", 0),
                "month_trend": summary.get("month_trend", 0),
                "pending_breakdown": summary.get("pending_breakdown", {"fmea": 0, "capa": 0, "complaint": 0}),
            }
        except Exception as e:
            result["errors"]["kpi"] = str(e)

    if needs_alerts:
        try:
            alerts = await get_alerts(db, product_line_codes=product_line_codes, access=access, types=types)
            alert_payload_map = {
                "alert_high_rpn_fmea": "high_rpn_fmeas",
                "alert_overdue_capa": "overdue_capas",
                "alert_high_ppm_suppliers": "high_ppm_suppliers",
            }
            result["alerts"] = {
                payload_key: alerts.get(payload_key, [])
                for widget_type, payload_key in alert_payload_map.items()
                if widget_type in types
            }
        except Exception as e:
            result["errors"]["alerts"] = str(e)

    if needs_recent:
        try:
            result["recent_actions"] = await get_recent_actions(db, user_id, access=access, product_line_codes=product_line_codes)
        except Exception as e:
            result["errors"]["recent_actions"] = str(e)

    if needs_spc:
        try:
            from app.models.spc import InspectionCharacteristic, SPCAlarm

            week_ago = datetime.now(UTC) - timedelta(days=7)
            abnormal_q = select(func.count(SPCAlarm.alarm_id)).where(
                SPCAlarm.status == "open",
                SPCAlarm.triggered_at >= week_ago,
            )
            abnormal_q = abnormal_q.join(
                InspectionCharacteristic, (SPCAlarm.ic_id == InspectionCharacteristic.ic_id)
                & (SPCAlarm.factory_id == InspectionCharacteristic.factory_id),
            )
            abnormal_q = access.restrict(abnormal_q, InspectionCharacteristic, product_line_codes, line="product_line")
            abnormal_count = await db.scalar(abnormal_q) or 0

            ic_q = select(func.count(InspectionCharacteristic.ic_id))
            ic_q = access.restrict(ic_q, InspectionCharacteristic, product_line_codes, line="product_line")
            ic_count = await db.scalar(ic_q) or 0

            result["spc"] = {
                "abnormal_count": abnormal_count,
                "capability_summary": {"count": ic_count, "cpk_avg": None},
            }
        except Exception as e:
            result["errors"]["spc"] = str(e)

    if needs_msa:
        try:
            from app.models.gauge import Gauge

            expiry_date = datetime.now(UTC).date() + timedelta(days=30)
            expiry_q = select(func.count(Gauge.gauge_id)).where(
                Gauge.status == "active",
                Gauge.next_calibration_date.isnot(None),
                Gauge.next_calibration_date <= expiry_date,
            )
            expiry_q = access.restrict(expiry_q, Gauge, product_line_codes)
            result["msa"] = {"gauges_expiring_30d": await db.scalar(expiry_q) or 0}
        except Exception as e:
            result["errors"]["msa"] = str(e)

    if needs_iqc:
        try:
            from app.models.iqc_inspection import IqcInspection

            pending_q = select(func.count(IqcInspection.inspection_id)).where(
                IqcInspection.status == "pending"
            )
            pending_q = access.restrict(pending_q, IqcInspection, product_line_codes)
            result["iqc"] = {"pending_inspections": await db.scalar(pending_q) or 0}
        except Exception as e:
            result["errors"]["iqc"] = str(e)

    if needs_mes:
        try:
            from app.models.mes import MESEquipmentStatus

            latest_status_q = select(
                MESEquipmentStatus.status,
                func.row_number().over(
                    partition_by=[MESEquipmentStatus.connection_id, MESEquipmentStatus.equipment_code],
                    order_by=MESEquipmentStatus.recorded_at.desc(),
                ).label("rn"),
            )
            latest_status_q = access.restrict(latest_status_q, MESEquipmentStatus, product_line_codes)

            latest_status_subq = latest_status_q.subquery()
            status_q = (
                select(latest_status_subq.c.status, func.count())
                .where(latest_status_subq.c.rn == 1)
                .group_by(latest_status_subq.c.status)
            )
            status_rows = (await db.execute(status_q)).all()
            status_counts = {row[0]: row[1] for row in status_rows}

            result["mes"] = {
                "equipment_running": status_counts.get("running", 0),
                "equipment_down": status_counts.get("down", 0),
                "equipment_idle": status_counts.get("idle", 0),
                "status_counts": status_counts,
            }
        except Exception as e:
            result["errors"]["mes"] = str(e)

    if needs_supplier:
        try:
            result["supplier"] = {"ppm_trend": await _supplier_ppm(db, access, product_line_codes, alerts=False)}
        except Exception as e:
            result["errors"]["supplier"] = str(e)

    needs_quality_trend = "quality_trend_ai_summary" in types
    if needs_quality_trend:
        try:
            from app.services.quality_trend_service import (
                build_quality_trend_summary,
                build_scope_description,
                build_scope_hash,
            )

            scope_description = build_scope_description(product_line_codes)
            scope_hash = await build_scope_hash(product_line_codes or [])
            summary = await build_quality_trend_summary(
                db=db,
                filter_codes=product_line_codes or [],
                allowed_modules=(quality_trend_allowed_modules or set()) & access.modules,
                factory_ids=access.factory_ids,
                scope_description=scope_description,
                selected_product_line=product_line_codes[0] if product_line_codes and len(product_line_codes) == 1 else None,
                scope_hash=scope_hash,
            )
            result["quality_trend"] = {"summary": summary.model_dump()}
        except Exception as e:
            result["errors"]["quality_trend"] = str(e)

    return result
