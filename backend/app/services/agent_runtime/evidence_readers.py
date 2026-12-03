"""Explicit metadata projections over tenant-owned records and integration caches."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import isfinite
from uuid import UUID

from sqlalchemy import Text, and_, case, cast, func, select

from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSyncJob
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.mes import MESConnection, MESProductionOrder, MESSyncJob
from app.models.plm import PLMConnection, PLMPart, PLMSyncJob
from app.models.supplier import Supplier, SupplierEvaluation
from app.services.capa_agent_projection import readonly_snapshot


@dataclass(frozen=True)
class Source:
    key: object
    factory: object
    line: object
    columns: tuple = ()
    condition: object = True


def _node_count(field):
    value = FMEADocument.graph_data[field]
    return case((func.jsonb_typeof(value) == "array", func.jsonb_array_length(value)), else_=0)


QUALITY = {
    "iqc.read_inspection": Source(IqcInspection.inspection_id, IqcInspection.factory_id, IqcInspection.product_line_code,
        (IqcInspection.inspection_no, IqcInspection.lot_no, IqcInspection.inspection_result,
         IqcInspection.sample_qty, IqcInspection.defect_qty, IqcInspection.inspection_date, IqcInspection.updated_at)),
    "supplier.read_quality": Source(Supplier.supplier_id, Supplier.factory_id, Supplier.product_scope,
        (Supplier.supplier_no, Supplier.status, Supplier.updated_at)),
    "fmea.read_failure_chain": Source(FMEADocument.fmea_id, FMEADocument.factory_id, FMEADocument.product_line_code,
        (FMEADocument.document_no, FMEADocument.version, FMEADocument.lock_version, FMEADocument.status,
         FMEADocument.updated_at, _node_count("nodes").label("node_count"), _node_count("edges").label("edge_count")),
        FMEADocument.fmea_type == "PFMEA"),
    "cp.read_characteristics": Source(ControlPlan.cp_id, ControlPlan.factory_id, ControlPlan.product_line_code,
        (ControlPlan.document_no, ControlPlan.version, ControlPlan.status, ControlPlan.updated_at,
         select(func.count(ControlPlanItem.item_id)).where(ControlPlanItem.cp_id == ControlPlan.cp_id,
             ControlPlanItem.factory_id == ControlPlan.factory_id).correlate(ControlPlan).scalar_subquery().label("characteristic_count"))),
}


@dataclass(frozen=True)
class Integration:
    connection: type
    row: type
    row_id: object
    lookup: object
    job: type
    data_type: str
    columns: tuple
    condition: object = True


INTEGRATIONS = {
    "erp.read_receipt": Integration(ERPConnection, ERPPurchaseOrder, ERPPurchaseOrder.po_id, ERPPurchaseOrder.lot_no,
        ERPSyncJob, "purchase_orders",
        (ERPPurchaseOrder.po_number, ERPPurchaseOrder.line_number, ERPPurchaseOrder.received_quantity,
         ERPPurchaseOrder.actual_delivery_date, ERPPurchaseOrder.status, ERPPurchaseOrder.source_updated_at),
        and_(ERPPurchaseOrder.received_quantity > 0, ERPPurchaseOrder.actual_delivery_date.is_not(None))),
    "mes.read_production": Integration(MESConnection, MESProductionOrder, MESProductionOrder.order_id, MESProductionOrder.order_no,
        MESSyncJob, "production_orders",
        (MESProductionOrder.order_no, MESProductionOrder.status, MESProductionOrder.actual_qty,
         MESProductionOrder.started_at, MESProductionOrder.completed_at, MESProductionOrder.source_updated_at)),
    "plm.read_revision": Integration(PLMConnection, PLMPart, PLMPart.part_id, PLMPart.part_number,
        PLMSyncJob, "parts", (PLMPart.part_number, PLMPart.revision, PLMPart.status, PLMPart.source_updated_at)),
}
_RESULT_LIMIT = 20
_CACHE_MAX_AGE = timedelta(hours=24)
_FAILURE_TYPES = ("FailureCause", "FailureMode", "FailureEffect")
_FAILURE_EDGES = ("CAUSE_OF", "EFFECT_OF")


def _source(capability):
    if capability in QUALITY:
        return QUALITY[capability]
    conn = INTEGRATIONS[capability].connection
    return Source(conn.connection_id, conn.factory_id, conn.product_line_code)


async def source_scopes(db, capability: str, ids: set[UUID]) -> dict[UUID, tuple]:
    if not ids:
        return {}
    source = _source(capability)
    with db.no_autoflush:
        rows = await db.execute(select(source.key, source.factory, source.line)
            .where(source.key.in_(ids), source.condition))
        return {key: (factory, line) for key, factory, line in rows if line}


async def grant_scopes(db, grants) -> dict[str, dict[UUID, tuple]]:
    ids = {}
    for grant in grants:
        capability = grant.capability_id
        values = grant.object_ids
        if capability not in QUALITY and capability not in INTEGRATIONS:
            continue
        if not isinstance(values, list) or not 1 <= len(values) <= 100:
            continue
        try:
            objects = {UUID(str(value)) for value in values}
        except (ValueError, TypeError, AttributeError):
            continue
        ids.setdefault(capability, set()).update(objects)
    return {name: await source_scopes(db, name, values) for name, values in ids.items()}


def _serialize(row):
    return {key: None if isinstance(value, float) and not isfinite(value) else (
        str(value) if isinstance(value, (UUID, Decimal)) else (
        value.isoformat() if hasattr(value, "isoformat") else value)
        ) for key, value in row.items()}


async def _quality_details(db, capability, object_id, factory, line):
    if capability == "supplier.read_quality":
        evaluation = SupplierEvaluation
        rows = (await db.execute(select(evaluation.eval_id.label("evaluation_id"), evaluation.eval_period,
            evaluation.quality_score, evaluation.total_score, evaluation.grade)
            .where(evaluation.supplier_id == object_id, evaluation.factory_id == factory)
            .order_by(evaluation.created_at.desc(), evaluation.eval_id).limit(_RESULT_LIMIT))).mappings()
        return {"evaluations": [_serialize(row) for row in rows]}
    if capability == "cp.read_characteristics":
        item = ControlPlanItem
        rows = (await db.execute(select(item.item_id, item.characteristic_no, item.special_class)
            .where(item.cp_id == object_id, item.factory_id == factory)
            .order_by(item.sort_order, item.item_id).limit(_RESULT_LIMIT))).mappings()
        return {"characteristics": [_serialize(row) for row in rows]}
    if capability == "fmea.read_failure_chain":
        model = FMEADocument
        graph = await db.scalar(select(case((func.octet_length(cast(model.graph_data, Text)) <= 1024 * 1024, model.graph_data)))
            .where(model.fmea_id == object_id, model.factory_id == factory, model.product_line_code == line))
        if not isinstance(graph, dict):
            return {"failure_nodes": [], "failure_links": [], "failure_graph_limited": True}
        raw_nodes, raw_edges = graph.get("nodes"), graph.get("edges")
        if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
            return {"failure_nodes": [], "failure_links": [], "failure_graph_limited": True}
        nodes = [node for node in raw_nodes if isinstance(node, dict) and node.get("type") in _FAILURE_TYPES
                 and isinstance(node.get("id"), str) and 0 < len(node["id"]) <= 80]
        selected = {node["id"]: node for node in nodes[:_RESULT_LIMIT]}
        edges = [edge for edge in raw_edges if isinstance(edge, dict)
                 and edge.get("type") in _FAILURE_EDGES and isinstance(edge.get("source"), str)
                 and isinstance(edge.get("target"), str)
                 and edge["source"] in selected and edge["target"] in selected]
        return {
            "failure_nodes": [{key: node[key] for key in ("id", "type")} for node in selected.values()],
            "failure_links": [{key: edge[key] for key in ("type", "source", "target")} for edge in edges[:_RESULT_LIMIT]],
            "failure_graph_limited": len(nodes) > _RESULT_LIMIT or len(edges) > _RESULT_LIMIT,
        }
    return {}


async def read_evidence(binding, capability: str, object_id: UUID, factory: UUID, line: str, lookup: str | None):
    async with readonly_snapshot(binding) as db:
        return await _read_evidence(db, capability, object_id, factory, line, lookup)


def evidence_projection(body, capability, report_id, object_id, factory, line, lookup):
    return dict(body, projection_id=capability, source_capa_id=str(report_id),
                source_object_id=str(object_id), factory_id=str(factory), product_line_code=line,
                data_class="internal", lookup=lookup)


async def _read_evidence(db, capability: str, object_id: UUID, factory: UUID, line: str, lookup: str | None):
    if capability in QUALITY:
        if lookup is not None:
            raise ValueError("Lookup is not supported for this source")
        source = QUALITY[capability]
        row = (await db.execute(select(source.key.label("record_id"), *source.columns).where(
            source.key == object_id, source.factory == factory, source.line == line,
            source.condition))).mappings().one_or_none()
        if row is None:
            raise LookupError("Evidence source not found")
        details = await _quality_details(db, capability, object_id, factory, line)
        return {"state": "found", "records": [dict(_serialize(row), **details)]}
    if lookup is None:
        raise ValueError("An exact lookup is required")
    definition = INTEGRATIONS[capability]
    conn, row, job = definition.connection, definition.row, definition.job
    sync = (await db.execute(select(conn.is_active, job.status, job.consecutive_failures,
        job.completed_at).select_from(conn).outerjoin(job, and_(
            job.connection_id == conn.connection_id, job.factory_id == conn.factory_id,
            job.data_type == definition.data_type)).where(
        conn.connection_id == object_id, conn.factory_id == factory, conn.product_line_code == line))).one_or_none()
    if sync is None:
        raise LookupError("Evidence source not found")
    records = (await db.execute(select(definition.row_id.label("record_id"), *definition.columns)
        .where(row.connection_id == object_id, row.factory_id == factory, row.product_line_code == line,
               definition.lookup == lookup, definition.condition)
        .order_by(definition.row_id).limit(_RESULT_LIMIT + 1))).mappings().all()
    if len(records) > _RESULT_LIMIT:
        raise ValueError("Too many matching records")
    if not sync.is_active or sync.status in {"failed", "cancelled"} or (sync.consecutive_failures or 0) > 0:
        state = "stale" if records else "unavailable"
    elif sync.completed_at is None or not datetime.now(UTC) - _CACHE_MAX_AGE <= sync.completed_at <= datetime.now(UTC):
        state = "stale" if records else "unavailable"
    else:
        state = "found" if records else "not_found"
    return {"state": state, "records": [_serialize(record) for record in records]}
