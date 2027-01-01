"""Read-only lot evidence for the ERP page and trusted, current-user callers."""
from collections import defaultdict
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from app.core.deps import RequestScope
from app.core.factory_scope import apply_integration_scope
from app.core.permissions import Module, PermissionLevel
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier, ERPSyncJob
from app.models.factory import Factory
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.mes import MESConnection, MESProductionOrder, MESScrapRecord, MESSyncJob
from app.models.plm import PLMChangeOrder, PLMConnection, PLMPart, PLMSyncJob
from app.models.product_line import ProductLine
from app.schemas.production_trace import ProductionTrace, TraceFact, TraceGroup, TraceSync
from app.services.capa_current_access import current_module_access
from app.services.capa_d4_material import require_current_egress_statement
from app.services.erp_service import supplier_scope
from app.services.iqc_amendment_service import latest_defect_quantity
from app.services.production_trace_lessons import _match_lessons


def _field(raw, key):
    value = raw.get(key) if isinstance(raw, dict) else None
    if isinstance(value, str) and value.strip() and len(value) <= 100:
        return value.strip()
    return None


def _instant(value):
    if value:
        try:
            at = datetime.fromisoformat(value)
            if at.tzinfo is not None:
                return at.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def _fact(group, kind, source_id, row, parent_id=None, **values):
    fields = {k: v for k, v in values.items() if v is not None}
    updated = row.updated_at if kind == "inspection" else row.source_updated_at
    connection = getattr(row, "connection_id", None)
    # Version the disclosed projection even for integrations without source timestamps.
    payload = [kind, source_id, connection, parent_id, updated, fields]
    version = sha256(dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    group.facts.append(TraceFact(kind=kind, source_id=source_id, connection_id=connection,
                                 parent_id=parent_id, updated_at=updated, version=version, fields=fields))


async def _rows(db, query, limit=100):
    rows = list(await db.scalars(query.execution_options(populate_existing=True).limit(limit + 1)))
    if len(rows) > limit:
        raise ValueError("批次关联记录过多，请缩小查询范围")
    return rows


async def _sync(db, group, system, connection, job, types, ids=None):
    query = select(connection.connection_id, connection.is_active, job.job_id, job.data_type,
                   job.status, job.completed_at, job.next_run_at, job.consecutive_failures).outerjoin(
        job, (job.connection_id == connection.connection_id) & (job.factory_id == connection.factory_id)
        & job.data_type.in_(types),
    ).where(connection.factory_id == group.factory_id, connection.product_line_code == group.product_line_code)
    if ids is not None:
        query = query.where(connection.connection_id.in_(ids))
    rows = (await db.execute(query.order_by(connection.connection_id, job.data_type).limit(101))).all()
    if len(rows) > 100:
        raise ValueError("关联连接过多，请缩小查询范围")
    by_type = {(r.connection_id, r.data_type): r for r in rows}
    now = datetime.now(UTC)
    connections = dict.fromkeys((r.connection_id, r.is_active) for r in rows)
    for cid, active in connections or [(None, False)]:
        for name in types:
            row = by_type.get((cid, name))
            if not active or row and (row.status in ("failed", "cancelled") or row.consecutive_failures):
                state = "unavailable"
            elif not row or not row.completed_at or row.completed_at > now:
                state = "unverified"
            elif row.next_run_at <= now or row.status != "completed":
                state = "stale"
            else:
                state = "current"
            group.sync.append(TraceSync(system=system, data_type=name, connection_id=cid,
                                        job_id=row and row.job_id, completed_at=row and row.completed_at,
                                        state=state))


async def _latest_amendments(db, inspection_ids):
    if not inspection_ids:
        return {}
    event = IqcInventoryEvent
    query = select(event).where(
        event.inspection_id.in_(inspection_ids), event.kind == "amendment",
    ).distinct(event.inspection_id).order_by(event.inspection_id, event.sequence.desc())
    return {e.inspection_id: e for e in await db.scalars(query.execution_options(populate_existing=True))}


async def _purchases(db, scope, group, purchases, allowed):
    can_supplier = Module.SUPPLIER in allowed
    types = ["purchase_orders", "suppliers"] if can_supplier else ["purchase_orders"]
    await _sync(db, group, "ERP", ERPConnection, ERPSyncJob, types, {p.connection_id for p in purchases})
    suppliers = {}
    if can_supplier:
        query = apply_integration_scope(select(ERPSupplier), ERPSupplier, ERPConnection, scope)
        suppliers = {(s.connection_id, s.supplier_code): s for s in await _rows(db, supplier_scope(query).where(
            tuple_(ERPSupplier.connection_id, ERPSupplier.supplier_code).in_(
                [(p.connection_id, p.supplier_code) for p in purchases if p.supplier_code]
            )
        ))}
    for po in purchases:
        receipt = _field(po.erp_raw_data, "receipt_no")
        _fact(group, "purchase", po.po_id, po, po_number=po.po_number, line_number=po.line_number,
              receipt_no=receipt, received_quantity=format(po.received_quantity.normalize(), "f")
              if po.received_quantity is not None else None,
              received_on=po.actual_delivery_date and po.actual_delivery_date.isoformat(), status=po.status)
        ref = f"{po.po_number}/{po.line_number}"
        if po.received_quantity is None or po.actual_delivery_date is None:
            group.gaps.append(f"{ref} 实收数量或日期待核实")
        if not can_supplier:
            if not receipt:
                group.gaps.append(f"{ref} 未查到收货单号")
            continue
        supplier = suppliers.get((po.connection_id, po.supplier_code))
        if supplier:
            _fact(group, "supplier", supplier.erp_supplier_id, supplier, po.po_id,
                  supplier_code=supplier.supplier_code, supplier_name=supplier.name)
        else:
            group.gaps.append(f"{ref} 未查到可核对的供应商")
        if (Module.IQC in allowed and supplier and supplier.link_status == "linked"
                and supplier.openqms_supplier_id and group.material_code):
            source = IqcInspection.workflow_data["receipt_source"]
            inspections = await _rows(db, select(IqcInspection).options(noload(IqcInspection.items)).where(
                IqcInspection.factory_id == group.factory_id,
                IqcInspection.product_line_code == group.product_line_code,
                IqcInspection.supplier_id == supplier.openqms_supplier_id,
                IqcInspection.part_no == group.material_code, IqcInspection.lot_no == po.lot_no,
                source.contains(dict(erp_purchase_order_id=str(po.po_id), purchase_order_no=po.po_number,
                                     purchase_order_line=po.line_number, factory_id=str(group.factory_id),
                                     product_line_code=group.product_line_code, lot_no=po.lot_no,
                                     verification_status="verified")),
                IqcInspection.status.in_(["judged", "closed", "completed"]), IqcInspection.judged_at.is_not(None),
                IqcInspection.inspection_result.in_(["accepted", "rejected", "concession"]),
            ).order_by(IqcInspection.inspection_id))
            amendments = await _latest_amendments(db, [i.inspection_id for i in inspections])
            for inspection in inspections:
                saved = inspection.workflow_data["receipt_source"]
                number = _field(saved, "receipt_no")
                if not number or receipt and receipt != number:
                    continue
                amendment = amendments.get(inspection.inspection_id)
                _fact(group, "inspection", inspection.inspection_id, inspection, po.po_id,
                      receipt_no=number, receipt_line=_field(saved, "receipt_line"),
                      inspection_no=inspection.inspection_no, result=inspection.inspection_result,
                      sample_qty=inspection.sample_qty,
                      defect_qty=latest_defect_quantity(inspection, [amendment] if amendment else []),
                      amendment_id=str(amendment.event_id) if amendment else None,
                      amendment_revision=amendment.payload["revision"] if amendment else None,
                      amended_at=amendment.created_at.isoformat() if amendment else None)
        if not receipt and not any(f.kind == "inspection" and f.parent_id == po.po_id for f in group.facts):
            group.gaps.append(f"{ref} 未查到收货单号")


def _scoped(model, connection, group):
    # Group keys come only from admitted purchases. Both the fact and its own
    # connection must independently agree, even for a group administrator.
    return select(model).join(connection, model.connection_id == connection.connection_id).where(
        connection.factory_id == group.factory_id, connection.product_line_code == group.product_line_code,
        model.factory_id == group.factory_id, model.product_line_code == group.product_line_code,
    )


async def _production(db, group, lot_no):
    await _sync(db, group, "MES", MESConnection, MESSyncJob, ["production_orders", "scrap_records"])
    orders = await _rows(db, _scoped(MESProductionOrder, MESConnection, group).where(
        MESProductionOrder.mes_raw_data.contains(
            {"input_lots": [{"material_code": group.material_code, "lot_no": lot_no}]}),
    ).order_by(MESProductionOrder.order_no, MESProductionOrder.order_id), limit=30)
    if not orders:
        group.gaps.append("未查到该物料和来料批次的投入工单")
        return []
    defects = defaultdict(list)
    for row in await _rows(db, _scoped(MESScrapRecord, MESConnection, group).where(
        tuple_(MESScrapRecord.connection_id, MESScrapRecord.order_id, MESScrapRecord.order_no).in_(
            [(o.connection_id, o.order_id, o.order_no) for o in orders]),
    ).order_by(MESScrapRecord.recorded_at, MESScrapRecord.scrap_id)):
        defects[row.order_id].append(row)
    for order in orders:
        raw = order.mes_raw_data
        lot = _field(raw, "production_lot")
        station = _field(raw, "station_code")
        equipment = _field(raw, "equipment_code")
        _fact(group, "order", order.order_id, order, order_no=order.order_no,
              product_model=order.product_model, production_lot=lot, process_route=order.process_route,
              station_code=station, equipment_code=equipment, actual_qty=order.actual_qty,
              started_at=order.started_at and order.started_at.isoformat())
        records = defects[order.order_id]
        for value, label in [(lot, "生产批次"), (order.process_route, "工序"), (station, "工位"),
                             (equipment, "生产设备"), (records, "过程不良记录")]:
            if not value:
                group.gaps.append(f"{order.order_no} 未查到{label}")
        for row in records:
            _fact(group, "defect", row.scrap_id, row, order.order_id,
                  equipment_code=row.equipment_code, defect_type=row.defect_type,
                  defect_qty=row.defect_qty, total_qty=row.total_qty, recorded_at=row.recorded_at.isoformat())
    return orders


async def _drawings(db, group, orders):
    await _sync(db, group, "PLM", PLMConnection, PLMSyncJob, ["part", "change_order"])
    parts = await _rows(db, _scoped(PLMPart, PLMConnection, group).where(
        PLMPart.part_number == group.material_code,
        PLMPart.status.in_(["active", "released", "obsolete", "superseded"]),
    ).order_by(PLMPart.part_id))
    intervals = []
    for part in parts:
        raw = part.plm_raw_data
        start = _instant(_field(raw, "effective_from"))
        end = _instant(_field(raw, "effective_to"))
        if (not start or not isinstance(raw, dict) or "effective_to" not in raw
                or (raw["effective_to"] is not None and (not end or end <= start))
                or (not end and part.status in ("obsolete", "superseded"))):
            continue
        intervals.append((part, start, end))
    changes = await _rows(db, _scoped(PLMChangeOrder, PLMConnection, group).where(
        PLMChangeOrder.affected_part_numbers.contains([group.material_code]),
        PLMChangeOrder.status.in_(["implemented", "released", "completed"]),
        PLMChangeOrder.actual_implementation_date.is_not(None),
    ).order_by(PLMChangeOrder.actual_implementation_date, PLMChangeOrder.change_id))
    for order in orders:
        at = order.started_at
        if not at:
            group.gaps.append(f"{order.order_no} 缺少实际开工时间，无法核对当时版本")
            continue
        matches = [(p, start, end) for p, start, end in intervals if start <= at and (not end or at < end)]
        # Later ECNs are independently evidenced by affected part and
        # implementation time, even when revision history is incomplete.
        later = [change for change in changes if change.actual_implementation_date > at
                 and (len(matches) != 1 or change.connection_id == matches[0][0].connection_id)]
        if len(matches) != 1:
            group.gaps.append(f"{order.order_no} 无法唯一确定开工时有效的图纸版本")
        else:
            part, start, end = matches[0]
            drawing = _field(part.plm_raw_data, "drawing_no")
            if not drawing or not part.revision.strip():
                group.gaps.append(f"{order.order_no} 缺少图号或版本")
            else:
                _fact(group, "drawing", part.part_id, part, order.order_id,
                      drawing_no=drawing, revision=part.revision, effective_from=start.isoformat(),
                      effective_to=end and end.isoformat())
            if end and not later:
                group.gaps.append(f"{order.order_no} 当时版本已限定失效时间，未查到后续实施的变更单")
        for change in later:
            _fact(group, "change", change.change_id, change, order.order_id,
                  change_number=change.change_number, title=change.title,
                  implemented_at=change.actual_implementation_date.isoformat(),
                  to_revision=_field(change.plm_raw_data, "to_revision"))


async def trace_lot(db: AsyncSession, scope: RequestScope, lot_no: str, *,
                    product_line_code: str | None = None, purchase_id: UUID | None = None) -> ProductionTrace:
    lot_no = lot_no.strip()
    if not lot_no or len(lot_no) > 100 or "\x00" in lot_no or "\x00" in (product_line_code or ""):
        raise ValueError("请输入有效的来料批次")
    await require_current_egress_statement(db)
    access = await current_module_access(db, scope, Module.ERP, PermissionLevel.VIEW)
    levels, factories, lines = access
    allowed = {module for module, level in levels.items() if level >= PermissionLevel.VIEW}
    query = apply_integration_scope(select(ERPPurchaseOrder), ERPPurchaseOrder, ERPConnection, scope).where(
        ERPPurchaseOrder.lot_no == lot_no,
        select(Factory.id).where(Factory.id == ERPPurchaseOrder.factory_id, Factory.is_active.is_(True)).exists(),
        select(ProductLine.code).where(ProductLine.factory_id == ERPPurchaseOrder.factory_id,
                                       ProductLine.code == ERPPurchaseOrder.product_line_code,
                                       ProductLine.is_active.is_(True)).exists(),
    )
    if factories.accessible_factory_ids is not None:
        query = query.where(ERPPurchaseOrder.factory_id.in_(factories.accessible_factory_ids))
    if lines.allowed_codes is not None:
        query = query.where(ERPPurchaseOrder.product_line_code.in_(lines.allowed_codes))
    if product_line_code is not None:
        query = query.where(ERPPurchaseOrder.product_line_code == product_line_code)
    if purchase_id is not None:
        query = query.where(ERPPurchaseOrder.po_id == purchase_id)
    grouped = defaultdict(list)
    for po in await _rows(db, query.order_by(ERPPurchaseOrder.po_id), limit=12):
        grouped[(po.factory_id, po.product_line_code, po.material_code)].append(po)
    result = ProductionTrace(lot_no=lot_no, product_line_code=product_line_code, groups=[])
    for (factory, line, material), purchases in grouped.items():
        group = TraceGroup(factory_id=factory, product_line_code=line, material_code=material)
        result.groups.append(group)
        await _purchases(db, scope, group, purchases, allowed)
        if not material:
            group.gaps.append("采购行缺少物料号")
        elif Module.MES in allowed:
            orders = await _production(db, group, lot_no)
            if orders and Module.PLM in allowed:
                await _drawings(db, group, orders)
    if {Module.KNOWLEDGE_GRAPH, Module.CAPA} <= allowed:
        await _match_lessons(db, scope, result)
    # IQC corrections are append-only and leave the original signed inspection unchanged.
    seen = {f.source_id: f.fields.get("amendment_id") for group in result.groups
            for f in group.facts if f.kind == "inspection"}
    amendments = await _latest_amendments(db, list(seen))
    if any(seen[key] != (str(amendments[key].event_id) if key in amendments else None) for key in seen):
        raise PermissionError("检验件数已更正，请重新查询")
    # Re-admit the actual roots after dependent lookups, including parent,
    # factory and line state changes that do not alter the user's grants.
    keys = (ERPPurchaseOrder.po_id, ERPPurchaseOrder.factory_id, ERPPurchaseOrder.product_line_code,
            ERPPurchaseOrder.connection_id, ERPPurchaseOrder.material_code, ERPPurchaseOrder.source_updated_at)
    expected = {tuple(getattr(po, key.key) for key in keys) for rows in grouped.values() for po in rows}
    current = await db.execute(query.with_only_columns(*keys).limit(13))
    if (set(current) != expected
            or access != await current_module_access(db, scope, Module.ERP, PermissionLevel.VIEW)):
        raise PermissionError("批次追溯权限已变化")
    return result


async def recheck_trace(db: AsyncSession, scope: RequestScope, previous: ProductionTrace) -> ProductionTrace:
    """Rebuild under the recipient's live authority. Never deliver a cached body."""
    fresh = await trace_lot(db, scope, previous.lot_no, product_line_code=previous.product_line_code)
    if fresh != previous:
        raise PermissionError("追溯来源或权限已变化，请重新查询")
    return fresh
