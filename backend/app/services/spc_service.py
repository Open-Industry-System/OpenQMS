import difflib
import hashlib
import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import mean, stdev
from typing import Any, Dict, List, Literal, Optional, Tuple

from sqlalchemy import ARRAY, Uuid, and_, any_, cast, delete, false, func, select, true, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.deps import RequestScope
from app.core.factory_scope import apply_scope_filter
from app.core.permissions import Module
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan_version import ControlPlanVersion
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.gauge import Gauge, GaugeCalibration
from app.models.grr import GrrResult, GrrStudy
from app.models.spc import (
    DEFAULT_RULES_CONFIG,
    ControlLimitSnapshot,
    InspectionCharacteristic,
    SampleBatch,
    SampleValue,
    SPCAlarm,
)
from app.schemas.spc import (
    ControlLimitSnapshotOut,
    ExternalDataIngestion,
    SPCAlarmReview,
    SPCReactionOut,
    SPCReactionRequest,
)
from app.services.control_plan_measurement_service import specification_unit
from app.services.fmea_link_access import locked_fmea_link
from app.services.gauge_service import validate_gauge_for_use
from app.services.grr_service import ACCEPTABLE_CONCLUSIONS
from app.services.spc_calculation_engine import (
    SEVERITY_MAP,
    XBAR_R_CONSTANTS,
    calculate_c_limits,
    calculate_imr_limits,
    calculate_np_limits,
    calculate_p_limits,
    calculate_u_limits,
    calculate_xbar_r_limits,
    evaluate_western_electric,
)
from app.services.version_service import list_control_plan_versions_in_use
from app.state_machines.fmea_state import compute_ap

# ─── FMEA Match Helpers ───

def _extract_node_id(node: dict) -> str:
    """统一获取节点 ID：不同来源返回的字段名可能是 'id' 或 'node_id'。"""
    return node.get("id") or node.get("node_id", "")


def _compute_name_similarity(a: str, b: str) -> float:
    """中文特性名相似度计算。"""
    a, b = a.lower().strip(), b.lower().strip()
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 0.85
    return difflib.SequenceMatcher(None, a, b).ratio()


def _build_recommendation(
    node: dict,
    match_source: str,
    score: float,
    fmea_id: str,
    document_no: str | None = None,
) -> dict:
    """将 FMEA 节点装配为推荐条目。RPN/AP 等由 enrichment 填入。"""
    return {
        "node_id": _extract_node_id(node),
        "name": node.get("name", ""),
        "node_type": node.get("type", "FailureMode"),
        "fmea_id": fmea_id,
        "document_no": document_no or "",
        "match_source": match_source,
        "match_score": round(score, 2),
        "rpn": 0,
        "ap": "",
        "severity": 0,
        "occurrence": 0,
        "detection": 0,
        "path": "",
        "cause_preview": [],
        "control_count": 0,
    }


async def _get_graph_repo(db: AsyncSession):
    if settings.GRAPH_REPOSITORY == "neo4j":
        from app.graph.neo4j_driver import get_neo4j_driver
        from app.graph.neo4j_repository import Neo4jRepository
        driver = await get_neo4j_driver()
        return Neo4jRepository(driver)
    from app.graph.jsonb_repository import JSONBRepository
    return JSONBRepository(db)


async def compute_failure_mode_metrics(
    db: AsyncSession,
    fmea_id: uuid.UUID,
    fm_node_id: str
) -> dict:
    """按 FMEARow 语义计算单个 FailureMode 的 S/O/D/RPN/AP。

    口径与 JSONBRepository._collect_failure_mode_rpn 一致（backend/app/graph/jsonb_repository.py:59）。
    - S: 取第一个 FailureEffect 的 severity
    - O: 取每个 FailureCause 的 occurrence，取有最大 RPN 行的值
    - D: 优先取该 Cause 的第一个 DetectionControl，否则取 FailureMode 的第一个
    - RPN = S x O x D，取所有真实行的最大值
    """
    fmea_result = await db.execute(select(FMEADocument).where(FMEADocument.fmea_id == fmea_id))
    fmea = fmea_result.scalar_one_or_none()
    if not fmea or not fmea.graph_data:
        return {"severity": 0, "occurrence": 0, "detection": 0, "rpn": 0, "ap": ""}

    graph_data = fmea.graph_data
    nodes = graph_data.get("nodes", [])
    edges = graph_data.get("edges", [])
    node_map = {n["id"]: n for n in nodes}

    # 构建 edges 索引
    out_edges: dict[tuple[str, str], list[str]] = {}
    in_edges: dict[tuple[str, str], list[str]] = {}
    for e in edges:
        src = e.get("source", "")
        tgt = e.get("target", "")
        etype = e.get("type", "")
        if src and etype:
            out_edges.setdefault((src, etype), []).append(tgt)
        if tgt and etype:
            in_edges.setdefault((tgt, etype), []).append(src)

    def _first_detection(source_id: str) -> int:
        det_ids = out_edges.get((source_id, "DETECTED_BY"), [])
        first_id = det_ids[0] if det_ids else None
        node = node_map.get(first_id) if first_id else None
        return node.get("detection", 0) or 0 if node else 0

    fm = node_map.get(fm_node_id)
    if not fm or fm.get("type") != "FailureMode":
        return {"severity": 0, "occurrence": 0, "detection": 0, "rpn": 0, "ap": ""}

    # S: 第一个 FailureEffect 的 severity
    effect_ids = out_edges.get((fm_node_id, "EFFECT_OF"), [])
    first_effect = node_map.get(effect_ids[0]) if effect_ids else None
    s = first_effect.get("severity", 0) or 0 if first_effect else 0

    # Causes
    cause_ids = in_edges.get((fm_node_id, "CAUSE_OF"), [])
    rows: list[tuple[int, int, int]] = []  # (o, d, rpn)

    if not cause_ids:
        d = _first_detection(fm_node_id)
        rows.append((0, d, 0))
    else:
        for cause_id in cause_ids:
            cause = node_map.get(cause_id)
            o = cause.get("occurrence", 0) or 0 if cause else 0
            cause_dets = out_edges.get((cause_id, "DETECTED_BY"), [])
            if cause_dets:
                d = _first_detection(cause_id)
            else:
                d = _first_detection(fm_node_id)
            rows.append((o, d, s * o * d))

    best = max(rows, key=lambda x: x[2]) if rows else (0, 0, 0)
    o_best, d_best, max_rpn = best
    ap = compute_ap(s, o_best, d_best) if s > 0 and o_best > 0 and d_best > 0 else ""

    return {
        "severity": s,
        "occurrence": o_best,
        "detection": d_best,
        "rpn": max_rpn,
        "ap": ap,
    }


async def _enrich_recommendation(
    db: AsyncSession,
    node: dict,
    fmea_id: uuid.UUID,
    repo
) -> dict:
    """为推荐节点补充 UI 所需字段。"""
    enriched = dict(node)
    node_id = enriched["node_id"]

    # 1. 计算 RPN / AP
    metrics = await compute_failure_mode_metrics(db, fmea_id, node_id)
    enriched["rpn"] = metrics["rpn"]
    enriched["ap"] = metrics["ap"]
    enriched["severity"] = metrics["severity"]
    enriched["occurrence"] = metrics["occurrence"]
    enriched["detection"] = metrics["detection"]

    # 2. 构建 path
    chain = await repo.get_cause_chain(fmea_id, node_id)
    nodes = chain.get("nodes", [])
    edges = chain.get("edges", [])
    node_map = {n.get("node_id", n.get("id", "")): n for n in nodes}

    STRUCTURAL_EDGE_TYPES = ("HAS_FAILURE_MODE", "HAS_FUNCTION", "FUNCTION_MAPPED_TO")
    FUNCTION_TYPES = ("ProcessItemFunction", "ProcessStepFunction", "ProcessWorkElementFunction")

    def _pick_parent_edge(candidates):
        if not candidates:
            return None
        def _score(e):
            edge_type = e.get("type", "")
            parent = node_map.get(e.get("source", ""))
            parent_type = parent.get("type", "") if parent else ""
            if edge_type == "HAS_FUNCTION" and parent_type == "ProcessStep":
                return 3
            if edge_type == "HAS_FAILURE_MODE":
                return 2
            if edge_type == "HAS_FUNCTION" and parent_type in FUNCTION_TYPES:
                return 1
            return 0
        return max(candidates, key=_score)

    path_parts = []
    current_id = node_id
    for _ in range(5):
        parent_edges = [
            e for e in edges
            if e.get("target") == current_id and e.get("type") in STRUCTURAL_EDGE_TYPES
        ]
        best_edge = _pick_parent_edge(parent_edges)
        if not best_edge:
            break
        parent_id = best_edge.get("source", "")
        parent = node_map.get(parent_id)
        if not parent:
            break
        if parent.get("type") == "ProcessStep":
            path_parts.insert(0, parent.get("name", ""))
            break
        elif parent.get("type") in FUNCTION_TYPES:
            path_parts.insert(0, parent.get("name", ""))
        current_id = parent_id

    path_parts.append(enriched.get("name", ""))
    enriched["path"] = " -> ".join(path_parts)

    # 3. 失效原因预览
    cause_nodes = [n for n in nodes if n.get("type") == "FailureCause"]
    enriched["cause_preview"] = [c.get("name", "") for c in cause_nodes[:2]]

    # 4. 控制措施数量
    impact = await repo.get_impact_chain(fmea_id, node_id)
    all_nodes = {n.get("node_id", n.get("id", "")): n for n in nodes + impact.get("nodes", [])}
    all_edges = edges + impact.get("edges", [])

    control_node_ids = set()
    for e in all_edges:
        if e.get("type") in ("PREVENTED_BY", "DETECTED_BY"):
            ctrl_id = e.get("target", "")
            ctrl = all_nodes.get(ctrl_id)
            if ctrl and ctrl.get("type") in ("PreventionControl", "DetectionControl"):
                control_node_ids.add(ctrl_id)

    enriched["control_count"] = len(control_node_ids)

    return enriched


async def chart_fmea_ids(db, ic, ids):
    if not ids:
        return set()
    return set(await db.scalars(select(FMEADocument.fmea_id).where(
        FMEADocument.fmea_id.in_(ids),
        FMEADocument.factory_id == ic.factory_id,
        FMEADocument.product_line_code == ic.product_line,
    )))


async def current_alarm_recommendations(db, ic, recommendations):
    """Recheck each cached or newly generated failure mode against its live source."""
    checked = []
    for entry in (recommendations or [])[:3]:
        try:
            identity = uuid.UUID(entry["fmea_id"])
            node = entry["node_id"]
        except (AttributeError, TypeError, ValueError, KeyError):
            continue
        if not isinstance(node, str) or not node:
            continue
        source = await db.scalar(select(FMEADocument.fmea_id).where(
            FMEADocument.fmea_id == identity, FMEADocument.factory_id == ic.factory_id,
            FMEADocument.product_line_code == ic.product_line,
            FMEADocument.graph_data["nodes"].contains([{"id": node, "type": "FailureMode"}]),
        ))
        if source is not None:
            checked.append(entry)
    return checked


async def _match_via_control_plan(
    db: AsyncSession,
    ic: InspectionCharacteristic,
    seen: set[tuple[str, str]]
) -> list[dict]:
    """通过控制计划 spc_chart_id -> source_fmea_node_id 桥接。"""
    plans = await list_control_plan_versions_in_use(
        db, factory_id=ic.factory_id, product_line=ic.product_line, include_unpublished=True,
    )
    links = []
    for cp, version in plans:
        if version is None:
            if cp.fmea_ref_id:
                links.extend((cp.fmea_ref_id, item.source_fmea_node_id) for item in cp.items if item.spc_chart_id == ic.ic_id)
            continue
        source_id = version.header_snapshot.get("fmea_ref_id")
        if source_id:
            links.extend((uuid.UUID(source_id), item.get("source_fmea_node_id")) for item in version.items_snapshot
                         if item.get("spc_chart_id") == str(ic.ic_id))

    # 批量查 FMEADocument document_no
    fmea_ids = {fmea_id for fmea_id, _ in links}
    fmea_doc_map: dict[uuid.UUID, str] = {}
    if fmea_ids:
        fmea_query = select(FMEADocument).where(
            FMEADocument.fmea_id.in_(fmea_ids),
            FMEADocument.factory_id == ic.factory_id,
            FMEADocument.product_line_code == ic.product_line,
        )
        fmea_result = await db.execute(fmea_query)
        for fd in fmea_result.scalars().all():
            fmea_doc_map[fd.fmea_id] = fd.document_no

    repo = await _get_graph_repo(db)
    recommendations = []
    for fmea_id, source_node_id in links:
        if not source_node_id or fmea_id not in fmea_doc_map:
            continue
        doc_no = fmea_doc_map[fmea_id]
        chain = await repo.get_impact_chain(fmea_id, source_node_id)
        failure_modes = [n for n in chain.get("nodes", []) if n.get("type") == "FailureMode"]

        for fm in failure_modes:
            node_id = _extract_node_id(fm)
            key = (str(fmea_id), node_id)
            if key in seen:
                continue
            seen.add(key)
            recommendations.append(_build_recommendation(
                fm, match_source="control_plan", score=1.0,
                fmea_id=str(fmea_id), document_no=doc_no
            ))
    return recommendations


async def _match_via_name(
    db: AsyncSession,
    ic: InspectionCharacteristic,
    seen: set[tuple[str, str]]
) -> list[dict]:
    """工序名/特性名模糊匹配 PFMEA 节点。"""
    repo = await _get_graph_repo(db)
    recommendations = []

    # 步骤 A：工序名匹配 ProcessStep
    similar_steps = await repo.find_similar_nodes(
        node_type="ProcessStep",
        name_keyword=ic.process_name,
        product_line_code=ic.product_line,
        limit=5
    )

    allowed = await chart_fmea_ids(db, ic, {uuid.UUID(step["fmea_id"]) for step in similar_steps})
    for step in similar_steps:
        if uuid.UUID(step["fmea_id"]) not in allowed:
            continue
        chain = await repo.get_impact_chain(
            fmea_id=uuid.UUID(step["fmea_id"]),
            node_id=step["node_id"]
        )
        fmea_id = step["fmea_id"]
        for node in chain.get("nodes", []):
            if node.get("type") != "FailureMode":
                continue
            node_id = _extract_node_id(node)
            key = (fmea_id, node_id)
            if key in seen:
                continue
            score = _compute_name_similarity(ic.characteristic_name, node.get("name", ""))
            if score > 0.3:
                seen.add(key)
                doc_no = node.get("document_no", "") or step.get("document_no", "")
                recommendations.append(_build_recommendation(
                    node, match_source="process_name", score=score,
                    fmea_id=fmea_id, document_no=doc_no
                ))

    # 步骤 B：特性名直接匹配 FailureMode（兜底）
    if len(recommendations) < 3:
        similar_fms = await repo.find_similar_nodes(
            node_type="FailureMode",
            name_keyword=ic.characteristic_name,
            product_line_code=ic.product_line,
            limit=5
        )
        allowed = await chart_fmea_ids(db, ic, {uuid.UUID(fm["fmea_id"]) for fm in similar_fms})
        for fm in similar_fms:
            fmea_id = fm["fmea_id"]
            if uuid.UUID(fmea_id) not in allowed:
                continue
            doc_no = fm.get("document_no", "")
            node_id = _extract_node_id(fm)
            key = (fmea_id, node_id)
            if key in seen:
                continue
            score = _compute_name_similarity(ic.characteristic_name, fm["name"])
            if score > 0.5:
                seen.add(key)
                recommendations.append(_build_recommendation(
                    fm, match_source="characteristic_name", score=score,
                    fmea_id=fmea_id, document_no=doc_no
                ))

    return recommendations


async def match_fmea_for_alarm(
    db: AsyncSession,
    alarm: SPCAlarm
) -> list[dict]:
    """为 SPC 告警匹配关联的 FMEA 失效模式。

    双路径：控制计划桥接（精确）+ 名称模糊匹配（兜底）。
    返回最多 3 条推荐。
    """
    ic = await get_inspection_characteristic(db, alarm.ic_id)
    if not ic:
        return []

    seen: set[tuple[str, str]] = set()
    recommendations = []

    # 路径 1：控制计划桥接
    cp_recs = await _match_via_control_plan(db, ic, seen)
    recommendations.extend(cp_recs)

    # 路径 2：名称模糊匹配（如果控制计划结果不足 3 条）
    if len(recommendations) < 3:
        name_recs = await _match_via_name(db, ic, seen)
        recommendations.extend(name_recs)

    # 排序并截取前 3
    recommendations.sort(key=lambda x: x["match_score"], reverse=True)
    top_recs = await current_alarm_recommendations(db, ic, recommendations)

    # Enrichment：补充 RPN/AP/path/cause/control_count
    repo = await _get_graph_repo(db)
    enriched = []
    for rec in top_recs:
        try:
            rec = await _enrich_recommendation(db, rec, uuid.UUID(rec["fmea_id"]), repo)
        except Exception:
            # Enrichment 失败不影响返回，使用默认值
            pass
        enriched.append(rec)

    # 写入缓存
    alarm.fmea_recommendations = enriched
    await db.commit()

    return enriched


async def _add_audit_log_no_commit(
    db: AsyncSession, user_id: uuid.UUID | None, action: str, table_name: str,
    record_id: uuid.UUID, changed_fields: Optional[dict] = None, *, factory_id: uuid.UUID | None = None,
) -> None:
    """db.add(AuditLog) + db.flush()，不 commit。"""
    db.add(AuditLog(
        table_name=table_name,
        record_id=record_id,
        action=action,
        changed_fields=changed_fields or {},
        operated_by=user_id,
        factory_id=factory_id,
    ))
    await db.flush()


async def _create_audit_log(
    db: AsyncSession, user_id: uuid.UUID, action: str, table_name: str,
    record_id: uuid.UUID, changed_fields: Optional[dict] = None
) -> None:
    await _add_audit_log_no_commit(db, user_id, action, table_name, record_id, changed_fields)
    await db.commit()


# Trial limits use a finite operating baseline. Frozen limits keep their
# recorded source and do not need to read any trial history at ingestion.
TRIAL_BATCHES = 256
# Rule 7 has the longest window (15 points). A late insertion may also
# affect up to 14 later endpoints. An I-MR range needs one preceding point.
RULE_NEIGHBORS = 14
ALARM_GROUP_SIZE = 64


def alarm_groups(batch_ids: list[uuid.UUID]):
    """Consume a bounded group including its alarm records and outbox before the next."""
    for start in range(0, len(batch_ids), ALARM_GROUP_SIZE):
        yield batch_ids[start:start + ALARM_GROUP_SIZE]


def _active_batches(ic):
    return select(SampleBatch).where(
        SampleBatch.ic_id == ic.ic_id, SampleBatch.is_locked.is_(False),
    )


async def _trial_batches(db, ic):
    recent = await db.scalars(_active_batches(ic).order_by(
        SampleBatch.sampled_at.desc(), SampleBatch.batch_id.desc(),
    ).limit(TRIAL_BATCHES))
    return list(reversed(recent.all()))


async def _readings(db, batches):
    values = {b.batch_id: [] for b in batches}
    if values:
        rows = await db.execute(select(SampleValue.batch_id, SampleValue.value)
            .where(SampleValue.batch_id == any_(cast(list(values), ARRAY(Uuid))))
            .order_by(SampleValue.batch_id, SampleValue.sequence_no))
        for batch_id, value in rows:
            values[batch_id].append(float(value))
    return values


async def _affected_batches(db, ic, changed_ids):
    """Two ordered index seeks per changed batch. Gaps between windows
    need no values: only endpoints with complete local context can emit.
    """
    anchors = _active_batches(ic).where(SampleBatch.batch_id.in_(changed_ids)).subquery()
    key = tuple_(SampleBatch.sampled_at, SampleBatch.batch_id)
    pivot = tuple_(anchors.c.sampled_at, anchors.c.batch_id)
    base = select(SampleBatch.batch_id).where(
        SampleBatch.ic_id == ic.ic_id, SampleBatch.is_locked.is_(False),
    ).correlate(anchors)
    before = base.where(key < pivot).order_by(
        SampleBatch.sampled_at.desc(), SampleBatch.batch_id.desc(),
    ).limit(RULE_NEIGHBORS).lateral()
    after = base.where(key >= pivot).order_by(
        SampleBatch.sampled_at, SampleBatch.batch_id,
    ).limit(RULE_NEIGHBORS + 1).lateral()
    candidates = select(before.c.batch_id, false()).select_from(anchors.join(before, true())).union_all(
        select(after.c.batch_id, true()).select_from(anchors.join(after, true())),
    )
    context = set()
    affected = set()
    for batch_id, evaluate in await db.execute(candidates):
        context.add(batch_id)
        if evaluate:
            affected.add(batch_id)
    batches = await db.scalars(_active_batches(ic).where(SampleBatch.batch_id.in_(context))
                               .order_by(SampleBatch.sampled_at, SampleBatch.batch_id))
    return batches.all(), affected


async def _get_active_control_limits(
    db: AsyncSession, ic: InspectionCharacteristic, *, point_batches=None
) -> Dict[str, Any]:
    """Return current control limits: read snapshot if locked, else recalculate from samples."""
    if ic.control_limits_locked:
        # First, try to get the active snapshot
        result = await db.execute(
            select(ControlLimitSnapshot)
            .where(and_(
                ControlLimitSnapshot.ic_id == ic.ic_id,
                ControlLimitSnapshot.is_locked == True,
                ControlLimitSnapshot.is_active == True,
            ))
            .order_by(ControlLimitSnapshot.calculated_at.desc())
            .limit(1)
        )
        snapshot = result.scalar_one_or_none()

        # Fall back to latest locked snapshot if no active snapshot is found
        if not snapshot:
            result = await db.execute(
                select(ControlLimitSnapshot)
                .where(and_(
                    ControlLimitSnapshot.ic_id == ic.ic_id,
                    ControlLimitSnapshot.is_locked == True,
                ))
                .order_by(ControlLimitSnapshot.calculated_at.desc())
                .limit(1)
            )
            snapshot = result.scalar_one_or_none()

        if snapshot:
            if ic.chart_type in {"p", "u"}:
                attr_batches = point_batches if point_batches is not None else await _trial_batches(db, ic)
                cl_val = float(snapshot.cl)
                ucl_list = []
                lcl_list = []
                for b in attr_batches:
                    n = b.inspected_count
                    if n is None or n == 0:
                        ucl_list.append(None)
                        lcl_list.append(0.0)
                        continue
                    if ic.chart_type == "p":
                        spread = 3 * math.sqrt(cl_val * (1 - cl_val) / n)
                    else:  # u chart
                        spread = 3 * math.sqrt(cl_val / n)
                    upper = round(cl_val + spread, 4)
                    ucl_list.append(min(1.0, upper) if ic.chart_type == "p" else upper)
                    lcl_list.append(max(0.0, round(cl_val - spread, 4)))
                return {
                    "cl": cl_val,
                    "_snapshot_id": snapshot.snapshot_id,
                    "ucl_list": ucl_list,
                    "lcl_list": lcl_list,
                    "ucl": cl_val,  # Nominal value to bypass the old scalar check
                    "lcl": cl_val,
                }
            else:
                return {
                    "ucl": float(snapshot.ucl),
                    "_snapshot_id": snapshot.snapshot_id,
                    "lcl": float(snapshot.lcl),
                    "cl": float(snapshot.cl),
                    "r_ucl": float(snapshot.r_ucl) if snapshot.r_ucl is not None else None,
                    "r_lcl": float(snapshot.r_lcl) if snapshot.r_lcl is not None else None,
                    "r_cl": float(snapshot.r_cl) if snapshot.r_cl is not None else None,
                }

    baseline = await _trial_batches(db, ic)
    if ic.chart_type in {"p", "np", "c", "u"}:
        attr_batches = baseline
        batch_data = [
            {"inspected_count": b.inspected_count, "defect_count": b.defect_count}
            for b in attr_batches
            if b.inspected_count is not None and b.inspected_count > 0 and b.defect_count is not None
        ]
        if len(batch_data) < 2:
            return {"status": "insufficient_subgroups"}
        calculator = {"p": calculate_p_limits, "np": calculate_np_limits, "c": calculate_c_limits, "u": calculate_u_limits}
        options = {}
        if point_batches is not None and ic.chart_type in {"p", "u"}:
            options["point_batches"] = [{"inspected_count": b.inspected_count} for b in point_batches]
        limits = calculator[ic.chart_type](batch_data, **options)
        if all(batch["defect_count"] == 0 for batch in batch_data):
            limits["status"] = "zero_variation"
        return limits
    readings = await _readings(db, baseline)
    groups = [values for values in readings.values() if values]
    if ic.chart_type == "xbar_r":
        return calculate_xbar_r_limits(groups) if len(groups) >= 2 else {}
    values = [value for group in groups for value in group]
    return calculate_imr_limits(values) if len(values) >= 2 else {}


async def create_inspection_characteristic(
    db: AsyncSession, user_id: uuid.UUID, data: dict, *, factory_id: uuid.UUID | None = None
) -> InspectionCharacteristic:
    product_line = data.get("product_line", "DC-DC-100")
    process_name = data["process_name"]
    characteristic_name = data["characteristic_name"]
    ic_code = f"{product_line}-{process_name}-{characteristic_name}"

    # Check uniqueness
    existing = await db.execute(
        select(InspectionCharacteristic).where(InspectionCharacteristic.ic_code == ic_code)
    )
    if existing.scalar_one_or_none():
        raise ValueError(f"Inspection characteristic with code '{ic_code}' already exists")
    _validate_specification(data.get("spec_lower"), data.get("spec_upper"))
    binding, unit = await _measurement_binding(db, factory_id, product_line, data)

    rules_config = data.get("rules_config")
    if rules_config:
        merged = dict(DEFAULT_RULES_CONFIG)
        merged.update(rules_config)
        rules_config = merged
    else:
        rules_config = dict(DEFAULT_RULES_CONFIG)

    ic = InspectionCharacteristic(
        ic_code=ic_code,
        product_line=product_line,
        process_name=process_name,
        characteristic_name=characteristic_name,
        unit=unit,
        spec_upper=data.get("spec_upper"),
        spec_lower=data.get("spec_lower"),
        spec_version=data.get("spec_version") or f"SPEC-{uuid.uuid4().hex[:12]}",
        rules_version=data.get("rules_version") or f"RULE-{uuid.uuid4().hex[:12]}",
        product_no=data.get("product_no"),
        capability_criterion=data.get("capability_criterion"),
        plan_binding=binding,
        target_value=data.get("target_value"),
        chart_type=data["chart_type"],
        subgroup_size=data.get("subgroup_size", 5),
        rules_config=rules_config,
        created_by_id=user_id,
        factory_id=factory_id,
    )
    db.add(ic)
    await db.commit()
    await db.refresh(ic)

    await _create_audit_log(
        db, user_id, "CREATE", "inspection_characteristics", ic.ic_id,
        {"ic_code": ic_code, "chart_type": data["chart_type"]}
    )
    return ic


async def _bound_plan_item(
    db: AsyncSession, factory_id: uuid.UUID, product_line: str, version_id: str, item_id: str,
) -> tuple[ControlPlanVersion, dict]:
    version = await db.get(ControlPlanVersion, uuid.UUID(version_id))
    if not version or version.change_type != "approve" or version.factory_id != factory_id or (
        version.header_snapshot.get("product_line_code") != product_line
    ):
        raise ValueError("须引用当前工厂及产品线已批准的控制计划版本")
    item = next((row for row in version.items_snapshot if row["item_id"] == item_id), None)
    if not item:
        raise ValueError("已批准版本中缺少指定控制计划特性")
    return version, item


async def _measurement_binding(
    db: AsyncSession, factory_id: uuid.UUID, product_line: str, data: dict,
) -> tuple[dict | None, str | None]:
    version_id, item_id, gauge_id = (data.get(key) for key in ("control_plan_version_id", "control_plan_item_id", "gauge_id"))
    unit = data.get("unit")
    metadata = {key: data[key] for key in ("measurement_method", "sampling_frequency") if data.get(key)}
    if not any((version_id, item_id, gauge_id, data.get("msa_required"))):
        return metadata or None, unit
    if not (version_id and item_id):
        raise ValueError("请选择控制计划批准版本及其量测特性")
    _, item = await _bound_plan_item(db, factory_id, product_line, str(version_id), str(item_id))
    if data["process_name"] != item.get("process_name") or data["characteristic_name"] not in {
        item.get("product_characteristic"), item.get("process_characteristic"),
    }:
        raise ValueError("控制图工序和特性须对应控制计划所选特性")
    method = item.get("evaluation_method")
    if metadata.get("measurement_method", method) != method:
        raise ValueError("量测方法须与已批准的控制计划一致")
    frequency = item.get("sample_frequency")
    if metadata.get("sampling_frequency", frequency) != frequency:
        raise ValueError("采样频率须与已批准的控制计划一致")
    bound_gauge = item.get("gauge_id")
    if gauge_id and str(gauge_id) != bound_gauge:
        raise ValueError("量具须与已批准控制计划特性的量具一致")
    if bound_gauge:
        gauge = await db.get(Gauge, uuid.UUID(bound_gauge))
        if gauge is None or gauge.factory_id != factory_id or gauge.product_line_code not in {None, product_line}:
            raise ValueError("控制计划量具不在本工厂及产品线范围内")
    expected = specification_unit(item.get("specification_tolerance"))
    if expected and unit and unit != expected:
        raise ValueError("量测单位须与已批准的控制计划规格单位一致")
    return {
        "control_plan_version_id": str(version_id), "control_plan_item_id": str(item_id), "gauge_id": bound_gauge,
        "measurement_method": method, "sampling_frequency": frequency,
        "msa_required": bool(bound_gauge or data.get("msa_required")),
    }, unit or expected


async def list_approved_measurement_sources(db: AsyncSession, factory_id: uuid.UUID, product_line: str) -> list[dict]:
    plans = await list_control_plan_versions_in_use(db, factory_id=factory_id, product_line=product_line)
    return [
        {
            "document_no": plan.document_no, "version": f"{version.major_no}.{version.minor_no}",
            "control_plan_version_id": version.version_id, "control_plan_item_id": item["item_id"],
            "process_name": item["process_name"], "characteristic_name": item.get("process_characteristic") or item["product_characteristic"],
            "unit": specification_unit(item.get("specification_tolerance")),
        }
        for plan, version in plans if version is not None
        for item in version.items_snapshot
        if item.get("process_name") and (item.get("process_characteristic") or item.get("product_characteristic"))
    ]


async def list_inspection_characteristics(
    db: AsyncSession, page: int = 1, page_size: int = 20,
    product_line: Optional[str] = None, process_name: Optional[str] = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    abnormal: bool = False,
    *, allowed_factory_ids: list[uuid.UUID] | None = None,
) -> Tuple[List[InspectionCharacteristic], int]:
    query = select(InspectionCharacteristic)
    count_query = select(func.count(InspectionCharacteristic.ic_id))

    filters = []
    if product_line:
        filters.append(InspectionCharacteristic.product_line == product_line)
    if process_name:
        filters.append(InspectionCharacteristic.process_name.ilike(f"%{process_name}%"))
    if factory_id:
        filters.append(InspectionCharacteristic.factory_id == factory_id)
    if allowed_factory_ids is not None:
        filters.append(InspectionCharacteristic.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        filters.append(InspectionCharacteristic.product_line.in_(allowed_product_line_codes))
    # 仪表盘「SPC 异常」下钻：近 7 天有未关闭告警的检验特性
    if abnormal:
        week_ago = datetime.now(UTC) - timedelta(days=7)
        abnormal_ic_ids = select(SPCAlarm.ic_id).where(
            SPCAlarm.status == "open",
            SPCAlarm.triggered_at >= week_ago,
        )
        filters.append(InspectionCharacteristic.ic_id.in_(abnormal_ic_ids))

    if filters:
        query = query.where(and_(*filters))
        count_query = count_query.where(and_(*filters))

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    result = await db.execute(
        query.offset((page - 1) * page_size).limit(page_size)
        .order_by(InspectionCharacteristic.created_at.desc())
    )
    items = result.scalars().all()
    return list(items), total


async def get_inspection_characteristic(db: AsyncSession, ic_id: uuid.UUID) -> Optional[InspectionCharacteristic]:
    result = await db.execute(
        select(InspectionCharacteristic).where(InspectionCharacteristic.ic_id == ic_id)
    )
    return result.scalar_one_or_none()


async def update_inspection_characteristic(
    db: AsyncSession, user_id: uuid.UUID, ic_id: uuid.UUID, data: dict
) -> InspectionCharacteristic:
    ic = await db.get(InspectionCharacteristic, ic_id, with_for_update={"key_share": True}, populate_existing=True)
    if not ic:
        raise ValueError("Inspection characteristic not found")

    _validate_specification(data.get("spec_lower", ic.spec_lower), data.get("spec_upper", ic.spec_upper))
    changed = {}
    for field in ["process_name", "characteristic_name", "spec_upper", "spec_lower",
                  "target_value", "chart_type", "subgroup_size", "control_limits_locked", "capability_criterion"]:
        if field in data and (data[field] is not None or field in {"spec_lower", "spec_upper", "capability_criterion"}):
            old = getattr(ic, field)
            new = data[field]
            if (float(old) if field in {"spec_lower", "spec_upper"} and old is not None else old) != new:
                changed[field] = {"before": str(old) if old is not None else None, "after": str(new)}
                setattr(ic, field, new)

    if "rules_config" in data and data["rules_config"] is not None:
        merged = dict(ic.rules_config)
        merged.update(data["rules_config"])
        if merged != ic.rules_config:
            changed["rules_config"] = {"before": ic.rules_config, "after": merged}
            ic.rules_config = merged

    for field, prefix, basis_changed in (
        ("spec_version", "SPEC", bool({"spec_upper", "spec_lower"} & changed.keys())),
        ("rules_version", "RULE", "rules_config" in changed),
    ):
        old = getattr(ic, field)
        version = data.get(field)
        if basis_changed and (not version or version == old):
            version = f"{prefix}-{uuid.uuid4().hex[:12]}"
        if version and version != old:
            setattr(ic, field, version)
            changed[field] = {"before": old, "after": version}

    # Handle process_name / characteristic_name change -> regenerate ic_code
    if "process_name" in data and data["process_name"] is not None:
        new_code = f"{ic.product_line}-{ic.process_name}-{ic.characteristic_name}"
        if new_code != ic.ic_code:
            existing = await db.execute(
                select(InspectionCharacteristic).where(InspectionCharacteristic.ic_code == new_code)
            )
            if existing.scalar_one_or_none():
                raise ValueError(f"Inspection characteristic with code '{new_code}' already exists")
            changed["ic_code"] = {"before": ic.ic_code, "after": new_code}
            ic.ic_code = new_code

    if changed:
        await _add_audit_log_no_commit(
            db, user_id, "UPDATE", "inspection_characteristics", ic_id, changed, factory_id=ic.factory_id,
        )
    await db.commit()
    await db.refresh(ic)
    return ic


def _validate_specification(lower, upper) -> None:
    if lower is None and upper is None:
        raise ValueError("请设置至少一个产品规格限")
    if lower is not None and upper is not None and float(lower) >= float(upper):
        raise ValueError("产品规格上限 spec_upper 必须大于下限")


async def delete_inspection_characteristic(db: AsyncSession, user_id: uuid.UUID, ic_id: uuid.UUID) -> None:
    ic = await get_inspection_characteristic(db, ic_id)
    if not ic:
        raise ValueError("Inspection characteristic not found")

    await _add_audit_log_no_commit(
        db, user_id, "DELETE", "inspection_characteristics", ic_id,
        {"ic_code": ic.ic_code}, factory_id=ic.factory_id,
    )
    # Let PostgreSQL cascade the chart, including both ends of its sample correction links.
    await db.execute(delete(InspectionCharacteristic).where(InspectionCharacteristic.ic_id == ic_id))
    await db.commit()


async def lock_unlock_control_limits(
    db: AsyncSession, user_id: uuid.UUID, ic_id: uuid.UUID,
    locked: bool
) -> InspectionCharacteristic:
    ic = await db.get(InspectionCharacteristic, ic_id, with_for_update={"key_share": True}, populate_existing=True)
    if not ic:
        raise ValueError("Inspection characteristic not found")

    old_state = ic.control_limits_locked
    if locked == old_state:
        return ic

    # If locking, snapshot current limits
    if locked:
        await _require_msa_for_control_plan_bindings(db, ic)
        limits = await _get_active_control_limits(db, ic)
        if ic.chart_type in {"p", "u"}:
            # The live chart uses per-lot limits. The scalar snapshot columns retain
            # the limits of the last eligible lot alongside the frozen center line.
            for upper, lower in reversed(list(zip(limits.get("ucl_list", []), limits.get("lcl_list", []), strict=True))):
                if upper is not None and lower is not None:
                    limits.update({"ucl": upper, "lcl": lower})
                    break
        if any(limits.get(field) is None for field in ("ucl", "cl", "lcl")):
            raise ValueError("请先录入试算基线的样本。")
        # Compute next version_no for this ic
        version_result = await db.execute(
            select(func.max(ControlLimitSnapshot.version_no))
            .where(ControlLimitSnapshot.ic_id == ic_id)
        )
        max_version = version_result.scalar() or 0
        next_version = max_version + 1

        # Deactivate all existing snapshots for this ic
        await db.execute(
            update(ControlLimitSnapshot)
            .where(ControlLimitSnapshot.ic_id == ic_id)
            .values(is_active=False)
        )

        r_ucl = limits.get("r_ucl")
        r_lcl = limits.get("r_lcl")
        r_cl = limits.get("r_cl")
        baseline = [b.batch_id for b in await _trial_batches(db, ic)]
        plan_versions = list(dict.fromkeys(str(version.version_id) for version, _ in await _linked_plan_items(db, ic)))
        snapshot = ControlLimitSnapshot(
            ic_id=ic_id,
            ucl=limits["ucl"],
            lcl=limits["lcl"],
            cl=limits["cl"],
            r_ucl=r_ucl,
            r_lcl=r_lcl,
            r_cl=r_cl,
            baseline_evidence={
                "sample_ids": [str(batch_id) for batch_id in baseline], "spec_version": ic.spec_version,
                "rules_version": ic.rules_version, "rules_config": ic.rules_config, "control_plan_version_ids": plan_versions,
            },
            is_locked=True,
            version_no=next_version,
            is_active=True,
            factory_id=ic.factory_id,
        )
        db.add(snapshot)
    else:
        await db.execute(update(ControlLimitSnapshot).where(
            ControlLimitSnapshot.ic_id == ic_id, ControlLimitSnapshot.is_active.is_(True),
        ).values(is_active=False))

    ic.control_limits_locked = locked
    await _add_audit_log_no_commit(
        db, user_id, "TRANSITION", "inspection_characteristics", ic_id,
        {"control_limits_locked": {"before": old_state, "after": locked}}
    )
    await db.commit()
    await db.refresh(ic)
    return ic


async def _linked_plan_items(db: AsyncSession, ic: InspectionCharacteristic) -> list[tuple[ControlPlanVersion, dict]]:
    metadata = ic.plan_binding or {}
    if metadata.get("control_plan_version_id"):
        return [await _bound_plan_item(db, ic.factory_id, ic.product_line,
                                       metadata["control_plan_version_id"], metadata["control_plan_item_id"])]
    plans = await list_control_plan_versions_in_use(db, factory_id=ic.factory_id, product_line=ic.product_line)
    return [(version, item) for _, version in plans if version for item in version.items_snapshot
            if item.get("spc_chart_id") == str(ic.ic_id)]


async def _require_msa_for_control_plan_bindings(db: AsyncSession, ic: InspectionCharacteristic) -> None:
    """A published gauge-backed control method carries its approved study and result."""
    explicit = (ic.plan_binding or {}).get("msa_required", False)
    for _, item in await _linked_plan_items(db, ic):
        if not item.get("gauge_id") and not explicit:
            continue
        study_id, result_id = item.get("msa_study_id"), item.get("msa_result_id")
        if not study_id or not result_id or not item.get("gauge_id"):
            raise ValueError("已发布控制计划的量测控制项缺少正式 MSA 证据。")
        gauge = await validate_gauge_for_use(db, uuid.UUID(item["gauge_id"]))
        failed_since_study = select(GaugeCalibration.calibration_id).where(
            GaugeCalibration.gauge_id == gauge.gauge_id, GaugeCalibration.factory_id == ic.factory_id,
            GaugeCalibration.result == "fail", GaugeCalibration.calibration_date <= func.current_date(),
            GaugeCalibration.calibration_date >= func.coalesce(GrrStudy.study_date, func.date(GrrStudy.created_at)),
        ).exists()
        evidence = await db.scalar(select(GrrStudy.study_id).join(GrrResult, GrrResult.study_id == GrrStudy.study_id).where(
            GrrStudy.study_id == uuid.UUID(study_id), GrrResult.result_id == uuid.UUID(result_id),
            GrrStudy.factory_id == ic.factory_id, GrrResult.factory_id == ic.factory_id,
            GrrStudy.gauge_id == gauge.gauge_id, GrrStudy.status == "completed", GrrStudy.accepted_by.is_not(None),
            GrrResult.conclusion.in_(ACCEPTABLE_CONCLUSIONS), ~failed_since_study,
        ))
        if evidence is None or gauge.factory_id != ic.factory_id or gauge.product_line_code not in (None, ic.product_line):
            raise ValueError("已发布控制计划的 MSA 证据已失效，请重新确认。")


async def _fixed_inspection_quantity(db: AsyncSession, ic: InspectionCharacteristic) -> int | None:
    if ic.chart_type not in {"c", "np"}:
        return None
    await db.refresh(ic, with_for_update={"key_share": True})
    return await db.scalar(
        select(SampleBatch.inspected_count)
        .where(SampleBatch.ic_id == ic.ic_id, SampleBatch.inspected_count > 0)
        .order_by(SampleBatch.created_at, SampleBatch.batch_id)
        .limit(1)
    )


def _inspection_quantity_error(chart_type: str, count: int, fixed_count: int | None) -> str | None:
    if type(count) is not int or count < 1:
        return "inspected_count 必须为正整数"
    if fixed_count is not None and fixed_count != count:
        return f"{chart_type.upper()} 图要求固定检验数 {fixed_count}"
    return None


def _defect_count_error(chart_type: str, defects: int, count: int | None) -> str | None:
    if type(defects) is not int or defects < 0:
        return "defect_count 必须为非负整数"
    if chart_type in {"p", "np"} and count is not None and defects > count:
        return "defect_count 不合格品数不能超过 inspected_count 检验数"
    return None


@dataclass(frozen=True)
class MESMeasurementActor:
    connection_id: uuid.UUID
    external_id: str
    path: Literal["push", "pull"]


async def _create_sample_batch_inner(
    db: AsyncSession, user_id: uuid.UUID | None, ic_id: uuid.UUID, data: dict, *,
    mes_actor: MESMeasurementActor | None = None,
) -> SampleBatch:
    """创建 SampleBatch + SampleValues + AuditLog，flush 但不 commit。"""
    # Connector identity is supplied separately by the authenticated ingest
    # path. A payload can neither impersonate a service nor override its actor.
    if data.get("source") == "mes":
        if mes_actor is None or user_id is not None:
            raise ValueError("MES measurements require a connection actor only")
    elif mes_actor is not None or user_id is None:
        raise ValueError("Employee samples require an employee actor only")
    ic = await db.get(InspectionCharacteristic, ic_id, with_for_update={"key_share": True}, populate_existing=True)
    if not ic:
        raise ValueError("Inspection characteristic not found")

    inspected_count = None
    defect_count = None
    attribute_charts = {"p", "np", "c", "u"}

    if ic.chart_type in attribute_charts:
        inspected_count = data.get("inspected_count")
        defect_count = data.get("defect_count")
        if inspected_count is None or defect_count is None:
            raise ValueError(f"计数值图（{ic.chart_type}）必须提供 inspected_count 和 defect_count")
        fixed_count = await _fixed_inspection_quantity(db, ic)
        error = _inspection_quantity_error(ic.chart_type, inspected_count, fixed_count) or _defect_count_error(
            ic.chart_type, defect_count, inspected_count,
        )
        if error:
            raise ValueError(error)
        values = []
    else:
        values = data.get("values")
        if not values:
            raise ValueError("Values cannot be empty")
        if any(isinstance(value, bool) or not math.isfinite(value) or abs(value) >= 100_000_000 for value in values):
            raise ValueError("计量样本须使用量测范围内的实际数值")
        if ic.chart_type == "xbar_r" and len(values) != ic.subgroup_size:
            raise ValueError(f"Expected {ic.subgroup_size} values for xbar_r, got {len(values)}")
        if ic.chart_type == "imr" and len(values) != 1:
            raise ValueError(f"Expected 1 value for imr, got {len(values)}")

    sampled_at = data["sampled_at"]
    if isinstance(sampled_at, str):
        sampled_at = datetime.fromisoformat(sampled_at.replace("Z", "+00:00"))
    sampled_at = sampled_at.replace(tzinfo=UTC) if sampled_at.tzinfo is None else sampled_at.astimezone(UTC)
    unit = data.get("unit") or ic.unit
    if ic.unit and unit != ic.unit:
        raise ValueError(f"样本单位 {unit} 与控制图单位 {ic.unit} 不一致")
    record_id = data.get("sample_record_id") or data.get("sample_key")
    if data.get("sample_record_id") and data.get("sample_key") not in {None, record_id}:
        raise ValueError("两个采样记录标识不一致")
    trace = {
        "ic_id": str(ic_id), "batch_no": data["batch_no"], "sampled_at": sampled_at.isoformat(),
        "values": [float(value) for value in values], "count": len(values),
        "inspected_count": inspected_count, "defect_count": defect_count,
        "sample_record_id": record_id, "unit": unit, "equipment": data.get("equipment"),
        "source": data.get("source", "manual"), "reason": data.get("reason"),
    }
    if mes_actor is not None:
        trace.update(actor_type="mes_connection", actor_id=str(mes_actor.connection_id),
                     external_id=mes_actor.external_id, ingestion_path=mes_actor.path)
    if trace["source"] == "external" and not record_id:
        # Older collectors send no record ID. Deduplicate identical normalized observations.
        fingerprint = hashlib.sha256(json.dumps(trace, sort_keys=True).encode()).hexdigest()
        record_id = trace["sample_record_id"] = f"external:{fingerprint}"
    digest = hashlib.sha256(json.dumps(trace, sort_keys=True).encode()).hexdigest()
    replaces = data.get("replaces_batch_id")
    existing = None
    if record_id:
        existing = await db.scalar(select(SampleBatch).where(
            SampleBatch.ic_id == ic_id, SampleBatch.sample_record_id == record_id,
        ))
    elif replaces:
        existing = await db.scalar(select(SampleBatch).where(
            SampleBatch.ic_id == ic_id, SampleBatch.replaces_batch_id == replaces,
        ))
    if existing:
        if existing.submission_hash != digest:
            raise ValueError("采样标识或更正记录冲突，原记录已保留")
        return existing

    last = await db.scalar(select(func.max(SampleBatch.sampled_at)).where(
        SampleBatch.ic_id == ic_id, SampleBatch.is_locked.is_(False),
    ))
    if last and sampled_at < last:
        trace["recalculation_window"] = {"start": sampled_at.isoformat(), "end": last.isoformat()}

    batch = SampleBatch(
        ic_id=ic_id,
        batch_no=data["batch_no"],
        sample_record_id=record_id,
        submission_hash=digest,
        replaces_batch_id=replaces,
        sampled_at=sampled_at,
        subgroup_size=len(values),
        inspected_count=inspected_count,
        defect_count=defect_count,
        factory_id=ic.factory_id,
    )
    db.add(batch)
    await db.flush()

    for i, val in enumerate(values):
        db.add(SampleValue(batch_id=batch.batch_id, sequence_no=i + 1, value=val, factory_id=ic.factory_id))

    await _add_audit_log_no_commit(
        db, user_id, "CREATE", "sample_batches", batch.batch_id,
        trace | ({"replaces_batch_id": str(replaces)} if replaces else {}),
        factory_id=ic.factory_id,
    )
    return batch


async def fetch_sample_batch(db: AsyncSession, ic: InspectionCharacteristic, batch_id: uuid.UUID) -> SampleBatch | None:
    return await db.scalar(select(SampleBatch).where(
        SampleBatch.batch_id == batch_id, SampleBatch.ic_id == ic.ic_id, SampleBatch.factory_id == ic.factory_id,
    ))


async def correct_sample_batch(
    db: AsyncSession, ic: InspectionCharacteristic, batch_id: uuid.UUID, user_id: uuid.UUID, data: dict,
) -> SampleBatch:
    await db.refresh(ic, with_for_update={"key_share": True})
    original = await fetch_sample_batch(db, ic, batch_id)
    if original is None:
        raise LookupError("原始样本不存在")
    if original.is_locked and not await db.scalar(select(SampleBatch.batch_id).where(SampleBatch.replaces_batch_id == batch_id)):
        raise ValueError("该历史样本已锁定")
    replacement = await _create_sample_batch_inner(db, user_id, ic.ic_id, data | {
        "batch_no": original.batch_no, "sampled_at": original.sampled_at,
        "source": "correction", "replaces_batch_id": original.batch_id,
    })
    if not original.is_locked:
        original.is_locked = True
        await _add_audit_log_no_commit(db, user_id, "CORRECT", "sample_batches", original.batch_id, {
            "replacement_batch_id": str(replacement.batch_id), "reason": data["reason"],
        }, factory_id=ic.factory_id)
        await _reevaluate_alarms_no_commit(db, ic, [replacement.batch_id])
    await db.commit()
    await db.refresh(replacement)
    return replacement


async def add_sample_batch(
    db: AsyncSession, user_id: uuid.UUID, ic_id: uuid.UUID,
    data: dict, commit: bool = True,
) -> SampleBatch:
    batch = await _create_sample_batch_inner(db, user_id, ic_id, data)
    if commit:
        ic = await get_inspection_characteristic(db, ic_id)
        if ic:
            new_alarms = await _reevaluate_alarms_no_commit(db, ic, [batch.batch_id])
            # Only write outbox if new alarms were actually created
            if new_alarms and ic.product_line:
                from sqlalchemy import select

                from app.models.mes import MESConnection
                from app.services.mes_service import MESPushService

                query = select(MESConnection).where(
                    MESConnection.is_active == True,
                    MESConnection.product_line_code == ic.product_line,
                )
                result = await db.execute(query)
                for conn in result.scalars().all():
                    # Only push to connections with push_enabled (mock always enabled)
                    cfg = conn.config or {}
                    if conn.connector_type != "mock" and not cfg.get("push_enabled", False):
                        continue
                    await MESPushService.push_event(
                        db,
                        event_type="spc_alarm",
                        connection_id=conn.connection_id,
                        factory_id=conn.factory_id,
                        payload={
                            "ic_id": str(ic.ic_id),
                            "ic_code": ic.ic_code,
                            "alarm_count": len(new_alarms),
                            "product_line": ic.product_line,
                        },
                    )

        # Single commit for batch + alarms + outbox
        await db.commit()
        await db.refresh(batch)
    return batch


async def _compute_chart_data(db: AsyncSession, ic: InspectionCharacteristic, *, batches=None) -> Dict[str, Any]:
    """Interactive history and finite ingestion windows share the same point calculations."""
    if batches is None:
        batches = (await db.scalars(_active_batches(ic).order_by(SampleBatch.sampled_at, SampleBatch.batch_id))).all()
    attr_batches = None
    batch_list = []
    if ic.chart_type in {"p", "np", "c", "u"}:
        attr_batches = [b for b in batches if b.inspected_count and b.defect_count is not None]
    else:
        readings = await _readings(db, batches)
        batch_list = [{"batch": b, "values": readings[b.batch_id]} for b in batches if readings[b.batch_id]]

    limits = await _get_active_control_limits(db, ic, point_batches=attr_batches)
    control_limit_snapshot_id = limits.pop("_snapshot_id", None)

    if ic.chart_type == "xbar_r":
        data_points = []
        for i, b in enumerate(batch_list):
            vals = b["values"]
            data_points.append({
                "batch_index": i,
                "batch_id": b["batch"].batch_id,
                "batch_no": b["batch"].batch_no,
                "sampled_at": b["batch"].sampled_at,
                "x_value": round(mean(vals), 8) if vals else None,
                "r_value": round(max(vals) - min(vals), 8) if vals else None,
                "alarm_flags": [],
                "range_alarm_flags": [],
            })
    elif ic.chart_type in {"p", "np", "c", "u"}:
        data_points = []
        for i, b in enumerate(attr_batches):
            if b.inspected_count is None or b.defect_count is None:
                continue
            if ic.chart_type in {"p", "u"}:
                stat = b.defect_count / b.inspected_count if b.inspected_count > 0 else 0
            else:
                stat = float(b.defect_count)
            data_points.append({
                "batch_index": i,
                "batch_id": b.batch_id,
                "batch_no": b.batch_no,
                "sampled_at": b.sampled_at,
                "x_value": round(stat, 4),
                "r_value": None,
                "alarm_flags": [],
                "range_alarm_flags": [],
            })
        batch_list = []  # cleared so total uses data_points length below
    else:  # imr
        values_1d = []
        for b in batch_list:
            values_1d.extend(b["values"])
        data_points = []
        idx = 0
        for b in batch_list:
            for val in b["values"]:
                mr = None
                if idx > 0:
                    mr = round(abs(val - values_1d[idx - 1]), 8)
                data_points.append({
                    "batch_index": idx,
                    "batch_id": b["batch"].batch_id,
                    "batch_no": b["batch"].batch_no,
                    "sampled_at": b["batch"].sampled_at,
                    "x_value": round(val, 4),
                    "r_value": mr,
                    "alarm_flags": [],
                    "range_alarm_flags": [],
                })
                idx += 1

    violations = _chart_violations(ic, data_points, limits)
    for violation in violations:
        point = data_points[violation["batch_index"]]
        field = "range_alarm_flags" if violation["series"] == "range" else "alarm_flags"
        point[field].append(violation["rule_no"])
    total = len(batch_list) if ic.chart_type not in {"p", "np", "c", "u"} else len(data_points)
    return {
        "chart_type": ic.chart_type,
        "data_points": data_points,
        "limits": limits,
        "_control_limit_snapshot_id": control_limit_snapshot_id,
        "_violations": violations,
        "total_batches": total,
    }


def _chart_violations(ic: InspectionCharacteristic, data_points: list[dict], limits: dict) -> list[dict]:
    stats = [point["x_value"] for point in data_points]
    rules = ic.rules_config
    if ic.chart_type in {"p", "np", "c", "u"}:
        rules = {f"rule_{n}": n == 1 and rules.get("rule_1", True) for n in range(1, 9)}
    violations = [violation | {"series": "main"} for violation in evaluate_western_electric(stats, limits, rules)]
    upper, lower = limits.get("r_ucl"), limits.get("r_lcl")
    if ic.chart_type in {"xbar_r", "imr"} and rules.get("rule_1", True) and upper is not None and lower is not None:
        violations.extend(
            {"batch_index": index, "rule_no": 1, "severity": SEVERITY_MAP[1], "series": "range"}
            for index, point in enumerate(data_points)
            if point["r_value"] is not None and not lower <= point["r_value"] <= upper
        )
    return violations


async def _reevaluate_alarms_no_commit(
    db: AsyncSession, ic: InspectionCharacteristic, changed_ids: list[uuid.UUID],
) -> list[SPCAlarm]:
    """Serialize writes with snapshot switches and bound each rule evaluation."""
    await db.refresh(ic, with_for_update={"key_share": True})
    new_alarms = []
    if len(changed_ids) > ALARM_GROUP_SIZE:
        raise ValueError("SPC alarm group too large")
    batches, affected = await _affected_batches(db, ic, changed_ids)
    chart = await _compute_chart_data(db, ic, batches=batches)
    candidates = {}
    for alarm in chart["_violations"]:
        batch_id = chart["data_points"][alarm["batch_index"]]["batch_id"]
        if batch_id in affected:
            candidates[batch_id, alarm["rule_no"], alarm["series"]] = alarm["severity"]
    if not candidates:
        return []

    # Legacy alarms with no series are main-chart alarms. A single
    # indexed read replaces one existence query per historical violation.
    series = func.coalesce(SPCAlarm.series, "main")
    scope = (SPCAlarm.ic_id == ic.ic_id, SPCAlarm.factory_id == ic.factory_id)
    existing = await db.execute(select(SPCAlarm.batch_id, SPCAlarm.rule_no, series)
                                .where(*scope, SPCAlarm.batch_id.in_(affected)))
    for key in existing:
        candidates.pop(tuple(key), None)
    if not candidates:
        return []

    # Only human-closed alarms can be predecessors. Fetch at most one
    # link per rule and series for each affected point, in a single query.
    targets = select(SampleBatch.batch_id, SampleBatch.sampled_at).where(
        SampleBatch.batch_id.in_({key[0] for key in candidates}),
    ).subquery()
    previous = (select(SPCAlarm.alarm_id, SPCAlarm.rule_no, series.label("series"))
        .join(SampleBatch, SampleBatch.batch_id == SPCAlarm.batch_id)
        .where(*scope, SPCAlarm.status == "closed", SampleBatch.sampled_at < targets.c.sampled_at)
        .distinct(SPCAlarm.rule_no, series)
        .order_by(SPCAlarm.rule_no, series, SampleBatch.sampled_at.desc(),
                  SPCAlarm.triggered_at.desc(), SPCAlarm.alarm_id)
        .correlate(targets).lateral())
    links = await db.execute(select(targets.c.batch_id, previous.c.rule_no,
                                    previous.c.series, previous.c.alarm_id)
                             .select_from(targets.join(previous, true())))
    previous_ids = {(bid, n, kind): aid for bid, n, kind, aid in links}
    for key, severity in candidates.items():
        batch_id, rule_no, kind = key
        record = SPCAlarm(
            ic_id=ic.ic_id, factory_id=ic.factory_id, batch_id=batch_id,
            previous_alarm_id=previous_ids.get(key),
            control_limit_snapshot_id=chart["_control_limit_snapshot_id"],
            rule_no=rule_no, series=kind, rules_version=ic.rules_version,
            severity=severity, status="open",
        )
        db.add(record)
        new_alarms.append(record)
    await db.flush()
    return new_alarms


async def bulk_import_samples(
    db: AsyncSession,
    ic: InspectionCharacteristic,
    rows: list[dict],
    user_id: uuid.UUID,
) -> "ImportResult":  # noqa: F821
    from app.utils.excel import MAX_IMPORT_ROWS, ImportResult, coerce_datetime, coerce_int_strict
    from app.utils.excel import ImportError as ExcelImportError

    if len(rows) > MAX_IMPORT_ROWS:
        return ImportResult(0, [ExcelImportError(0, "", f"导入行数超过上限 {MAX_IMPORT_ROWS}")])

    if not rows:
        return ImportResult(0, [ExcelImportError(0, "", "没有可导入的数据行")])

    await db.refresh(ic, with_for_update={"key_share": True})
    incoming = [str(row.get("batch_no") or "") for row in rows]
    result = await db.execute(
        select(SampleBatch.batch_no).distinct().where(SampleBatch.ic_id == ic.ic_id, SampleBatch.batch_no.in_(incoming))
    )
    existing_batch_nos = {bn for (bn,) in result.all()}

    errors = []
    seen = set()
    validated = []
    attribute_charts = {"p", "np", "c", "u"}
    fixed_count = await _fixed_inspection_quantity(db, ic)

    for row in rows:
        row_no = row["_row"]
        errs = []

        if not row.get("batch_no"):
            errs.append(ExcelImportError(row_no, "batch_no", "批次号为必填项"))
        if not row.get("sampled_at"):
            errs.append(ExcelImportError(row_no, "sampled_at", "采样时间为必填项"))

        sampled_at = coerce_datetime(row.get("sampled_at"))
        if sampled_at is None and row.get("sampled_at"):
            errs.append(ExcelImportError(row_no, "sampled_at", "日期格式无效"))
        elif sampled_at:
            row["sampled_at"] = sampled_at

        for field, max_length in (("sample_record_id", 100), ("unit", 32), ("equipment", 100)):
            raw = row.get(field)
            row[field] = str(raw).strip() or None if raw is not None else None
            if row[field] and len(row[field]) > max_length:
                errs.append(ExcelImportError(row_no, field, "长度超出允许范围"))
        if row["unit"] and ic.unit and row["unit"] != ic.unit:
            errs.append(ExcelImportError(row_no, "unit", "样本单位与控制图单位不一致"))

        batch_no = row.get("batch_no")
        if batch_no and not row["sample_record_id"]:
            if batch_no in seen:
                errs.append(ExcelImportError(row_no, "batch_no", f"批次内重复: {batch_no}"))
            if batch_no in existing_batch_nos:
                errs.append(ExcelImportError(row_no, "batch_no", f"数据库已存在: {batch_no}"))
            seen.add(batch_no)

        if ic.chart_type in attribute_charts:
            ic_val = row.get("inspected_count")
            parsed_inspected_count = None
            if ic_val is None:
                errs.append(ExcelImportError(row_no, "inspected_count", "计数值图需要检验数"))
            else:
                try:
                    ic_int = coerce_int_strict(ic_val)
                    count_error = _inspection_quantity_error(ic.chart_type, ic_int, fixed_count)
                    if count_error:
                        errs.append(ExcelImportError(row_no, "inspected_count", count_error))
                    else:
                        parsed_inspected_count = ic_int
                        row["inspected_count"] = ic_int
                except (ValueError, TypeError):
                    errs.append(ExcelImportError(row_no, "inspected_count", "检验数必须为整数（不能为小数）"))

            dc_val = row.get("defect_count")
            if dc_val is None:
                errs.append(ExcelImportError(row_no, "defect_count", "计数值图需要缺陷数"))
            else:
                try:
                    dc_int = coerce_int_strict(dc_val)
                    defect_error = _defect_count_error(ic.chart_type, dc_int, parsed_inspected_count)
                    if defect_error:
                        errs.append(ExcelImportError(row_no, "defect_count", defect_error))
                    else:
                        row["defect_count"] = dc_int
                except (ValueError, TypeError):
                    errs.append(ExcelImportError(row_no, "defect_count", "缺陷数必须为整数（不能为小数）"))
        else:
            values = []
            for i in range(1, ic.subgroup_size + 1):
                key = f"value_{i}"
                val = row.get(key)
                if val is None:
                    errs.append(ExcelImportError(row_no, key, f"样本值{i}为必填项"))
                else:
                    try:
                        value = float(val)
                        if isinstance(val, bool) or not math.isfinite(value) or abs(value) >= 100_000_000:
                            raise ValueError
                        values.append(value)
                    except (ValueError, TypeError):
                        errs.append(ExcelImportError(row_no, key, f"样本值{i}必须为数字"))
            if not errs:
                row["_values"] = values

        if errs:
            errors.extend(errs)
        else:
            validated.append(row)
            if fixed_count is None and ic.chart_type in {"c", "np"}:
                fixed_count = row["inspected_count"]

    if errors:
        return ImportResult(0, errors)

    created = []
    try:
        for row in validated:
            data = {key: row[key] for key in ("batch_no", "sampled_at", "sample_record_id", "unit", "equipment")}
            data["source"] = "import"
            if ic.chart_type in attribute_charts:
                data["inspected_count"] = row["inspected_count"]
                data["defect_count"] = row["defect_count"]
                data["values"] = []
            else:
                data["values"] = row["_values"]
            batch = await _create_sample_batch_inner(db, user_id, ic.ic_id, data)
            created.append(batch)

        for group in alarm_groups([batch.batch_id for batch in created]):
            await _reevaluate_alarms_no_commit(db, ic, group)
        await db.commit()
    except ValueError as exc:
        await db.rollback()
        return ImportResult(0, [ExcelImportError(row["_row"], "sample_record_id", str(exc))])
    except Exception:
        await db.rollback()
        return ImportResult(0, [ExcelImportError(0, "", "数据库写入失败，请重试")])

    return ImportResult(len(created), [])


async def get_chart_data(db: AsyncSession, ic_id: uuid.UUID) -> Dict[str, Any]:
    ic = await get_inspection_characteristic(db, ic_id)
    if not ic:
        raise ValueError("Inspection characteristic not found")
    chart_data = await _compute_chart_data(db, ic)
    snapshot_id = chart_data.pop("_control_limit_snapshot_id")
    chart_data.pop("_violations")
    if snapshot_id:
        snapshot = await db.get(ControlLimitSnapshot, snapshot_id)
        if snapshot is not None:
            chart_data["active_snapshot"] = ControlLimitSnapshotOut.model_validate(snapshot)
    return chart_data


async def calculate_capability(db: AsyncSession, ic_id: uuid.UUID) -> Dict[str, Any]:
    ic = await db.get(InspectionCharacteristic, ic_id, with_for_update={"read": True}, populate_existing=True)
    if not ic:
        raise ValueError("Inspection characteristic not found")
    chart = await _compute_chart_data(db, ic)
    criterion = ic.capability_criterion
    points = chart["data_points"]
    source = {
        "product_no": ic.product_no, "product_line": ic.product_line, "process_name": ic.process_name,
        "characteristic_name": ic.characteristic_name, "limit_snapshot_id": chart["_control_limit_snapshot_id"],
        "criterion_version": criterion.get("version") if criterion else None, "spec_version": ic.spec_version,
        "sampled_from": points[0]["sampled_at"] if points else None, "sampled_through": points[-1]["sampled_at"] if points else None,
    }
    result = {"status": "pending_evaluation", "grade": "待评估", "spec_version": ic.spec_version, "criterion": criterion, "source": source}
    if ic.chart_type in {"p", "np", "c", "u"}:
        reason = "计数图不适用计量型能力指数"
        if ic.chart_type in {"p", "np"} and criterion and criterion.get("method") == "batch_conformance":
            observed = (await db.execute(select(SampleBatch.inspected_count, SampleBatch.defect_count).where(
                SampleBatch.ic_id == ic_id, SampleBatch.is_locked.is_(False),
                SampleBatch.inspected_count > 0, SampleBatch.defect_count.is_not(None),
            ))).all()
            result["alternative_evidence"] = {
                "method": "batch_conformance", "criterion_version": criterion["version"], "batch_count": len(observed),
                "inspected_count": sum(row.inspected_count for row in observed),
                "nonconforming_count": sum(row.defect_count for row in observed),
            }
            reason = "按项目准则提供批次符合性证据"
            if len(observed) < criterion["minimum_sample_count"]:
                reason = "批次数不足，批次符合性证据待评估"
        return result | {"reason": reason, "advice": reason}

    groups = await active_sample_groups(db, ic_id)
    values = [value for group in groups.values() for value in group]
    lower = float(ic.spec_lower) if ic.spec_lower is not None else None
    upper = float(ic.spec_upper) if ic.spec_upper is not None else None
    result.update(measurement_capability(ic.chart_type, list(groups.values()), lower, upper))
    status, reason = "pending_evaluation", "项目能力准则待确认"
    try:
        _validate_specification(lower, upper)
        await _require_msa_for_control_plan_bindings(db, ic)
    except ValueError as exc:
        reason = str(exc)
    else:
        # Setup data alone can be used to examine indices and a configured
        # criterion. Only violations observed against frozen limits prevent a
        # decision for an otherwise eligible project.
        if len(values) < 2 or (criterion and len(values) < criterion["minimum_sample_count"]):
            reason = "样本量不足"
        elif result["actual_ppm"] is not None and not any(result.get(key) is not None for key in ("cpu", "cpl")):
            reason = "计量变差为零或未能估计组内变差"
        elif chart["_control_limit_snapshot_id"] and chart["_violations"]:
            reason = "监控窗口存在过程失控"
        elif criterion and criterion.get("index"):
            index = result.get(criterion["index"])
            if index is None:
                reason = "当前规格不适用选定的能力指数"
            else:
                status = "达标" if index >= criterion["threshold"] else "未达标"
                reason = "按项目能力准则评估"
    if (lower is None) != (upper is None):
        reason += "。当前采用单侧规格"
    return result | {"status": status, "grade": "待评估" if status == "pending_evaluation" else status, "reason": reason, "advice": reason}


async def active_sample_groups(db: AsyncSession, ic_id: uuid.UUID, *, include_superseded: bool = False) -> dict[uuid.UUID, list[float]]:
    statement = (select(SampleBatch.batch_id, SampleValue.value)
        .join(SampleValue, SampleBatch.batch_id == SampleValue.batch_id)
        .where(SampleBatch.ic_id == ic_id)
        .order_by(SampleBatch.sampled_at, SampleBatch.batch_id, SampleValue.sequence_no))
    if not include_superseded:
        statement = statement.where(SampleBatch.is_locked.is_(False))
    rows = await db.execute(statement)
    groups: dict[uuid.UUID, list[float]] = {}
    for batch_id, value in rows:
        groups.setdefault(batch_id, []).append(float(value))
    return groups


def measurement_capability(chart_type: str, groups: list[list[float]], lower: float | None, upper: float | None) -> dict:
    values = [value for group in groups for value in group]
    valid_spec = (lower is not None or upper is not None) and (lower is None or upper is None or lower < upper)
    result = {"observed_sample_count": len(values), "observed_nonconforming_count": None, "actual_ppm": None}
    if not values or not valid_spec:
        return result
    outside = sum((lower is not None and value < lower) or (upper is not None and value > upper) for value in values)
    result.update(observed_nonconforming_count=outside, actual_ppm=round(outside * 1_000_000 / len(values), 2))
    if len(values) < 2:
        return result
    overall = stdev(values)
    within = None
    if chart_type == "xbar_r" and len(groups) >= 2:
        n = len(groups[0])
        if n in XBAR_R_CONSTANTS and all(len(group) == n for group in groups):
            within = mean(max(group) - min(group) for group in groups) / XBAR_R_CONSTANTS[n]["d2"]
    elif chart_type == "imr":
        within = mean(abs(a - b) for a, b in zip(values, values[1:])) / XBAR_R_CONSTANTS[2]["d2"]
    center = mean(values)
    for prefix, sigma in (("c", within), ("p", overall)):
        if not sigma:
            continue
        upper_index = (upper - center) / (3 * sigma) if upper is not None else None
        lower_index = (center - lower) / (3 * sigma) if lower is not None else None
        if upper_index is not None:
            result[f"{prefix}pu"] = round(upper_index, 4)
        if lower_index is not None:
            result[f"{prefix}pl"] = round(lower_index, 4)
        if upper_index is not None and lower_index is not None:
            result[f"{prefix}p"] = round((upper_index + lower_index) / 2, 4)
            result[f"{prefix}pk"] = round(min(upper_index, lower_index), 4)
    if overall:
        tails = [math.erfc((upper - center) / (math.sqrt(2) * overall))] if upper is not None else []
        if lower is not None:
            tails.append(math.erfc((center - lower) / (math.sqrt(2) * overall)))
        result["theoretical_ppm"] = round(sum(tails) * 500_000, 2)
    return result


async def list_alarms(
    db: AsyncSession, ic_id: Optional[uuid.UUID] = None,
    page: int = 1, page_size: int = 20
) -> Tuple[List[SPCAlarm], int]:
    query = select(SPCAlarm)
    count_query = select(func.count(SPCAlarm.alarm_id))

    if ic_id:
        query = query.where(SPCAlarm.ic_id == ic_id)
        count_query = count_query.where(SPCAlarm.ic_id == ic_id)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    result = await db.execute(
        query.offset((page - 1) * page_size).limit(page_size)
        .order_by(SPCAlarm.triggered_at.desc())
    )
    items = result.scalars().all()
    return list(items), total


async def acknowledge_alarm(db: AsyncSession, user_id: uuid.UUID, alarm_id: uuid.UUID) -> SPCAlarm:
    alarm = await db.get(SPCAlarm, alarm_id, with_for_update=True, populate_existing=True)
    if not alarm:
        raise ValueError("Alarm not found")
    if alarm.status == "acknowledged" and alarm.acknowledged_by_id == user_id:
        return alarm
    if alarm.status != "open":
        raise ValueError("只有未处理告警可以接手")

    alarm.status = "acknowledged"
    alarm.acknowledged_by_id = user_id
    alarm.acknowledged_at = datetime.now(UTC)
    await _add_audit_log_no_commit(
        db, user_id, "UPDATE", "spc_alarms", alarm_id,
        {"status": {"before": "open", "after": "acknowledged"}}, factory_id=alarm.factory_id,
    )
    await db.commit()
    await db.refresh(alarm)
    return alarm


async def published_alarm_reaction_plans(db: AsyncSession, ic: InspectionCharacteristic) -> list[dict]:
    return [
        {
            "document_no": version.header_snapshot.get("document_no") or str(version.cp_id), "version_id": str(version.version_id),
            "version": f"{version.major_no}.{version.minor_no}", "reaction_plan": item["reaction_plan"],
        }
        for version, item in await _linked_plan_items(db, ic) if item.get("reaction_plan")
    ]


def _failure_mode_belongs_to_step(graph: dict, roots: set[str], mode_id: str) -> bool:
    nodes = {_extract_node_id(node): node for node in graph.get("nodes", [])}
    if nodes.get(mode_id, {}).get("type") != "FailureMode":
        return False
    edges: dict[str, list[str]] = {}
    for edge in graph.get("edges", []):
        if edge.get("type") in {"HAS_FAILURE_MODE", "HAS_FUNCTION", "FUNCTION_MAPPED_TO"}:
            edges.setdefault(edge.get("source", ""), []).append(edge.get("target", ""))
    remaining, visited = list(roots), set()
    while remaining:
        node_id = remaining.pop()
        if node_id == mode_id:
            return True
        if node_id not in visited:
            visited.add(node_id)
            remaining.extend(edges.get(node_id, ()))
    return False


async def confirmed_alarm_fmea_version(db: AsyncSession, alarm: SPCAlarm) -> str | None:
    return await db.scalar(select(AuditLog.changed_fields["confirmed_fmea_version_id"].astext).where(
        AuditLog.table_name == "spc_alarms", AuditLog.record_id == alarm.alarm_id,
        AuditLog.factory_id == alarm.factory_id, AuditLog.action == "UPDATE",
        AuditLog.changed_fields["confirmed_fmea_id"].astext == str(alarm.confirmed_fmea_id),
        AuditLog.changed_fields["confirmed_fmea_node_id"].astext == alarm.confirmed_fmea_node_id,
    ).order_by(AuditLog.operated_at.desc(), AuditLog.log_id.desc()).limit(1))


async def confirm_alarm_fmea(
    db: AsyncSession, alarm_id: uuid.UUID, ic: InspectionCharacteristic, user_id: uuid.UUID,
    fmea_id: uuid.UUID, node_id: str,
) -> None:
    alarm = await db.get(SPCAlarm, alarm_id, with_for_update=True, populate_existing=True)
    if alarm is None or (alarm.ic_id, alarm.factory_id) != (ic.ic_id, ic.factory_id):
        raise LookupError("告警不存在")
    fmea = await locked_fmea_link(db, user_id, fmea_id, ic.factory_id, ic.product_line)
    bindings = [
        (version.source_fmea_version_id, item["source_fmea_node_id"])
        for version, item in await _linked_plan_items(db, ic)
        if version.header_snapshot.get("fmea_ref_id") == str(fmea_id) and item.get("source_fmea_node_id")
    ]
    version_id = None
    if bindings:
        permitted = False
        for bound_version_id, root in bindings:
            bound_version = await db.get(FMEAVersion, bound_version_id) if bound_version_id else None
            if bound_version_id and (not bound_version or
                    (bound_version.factory_id, bound_version.fmea_id) != (ic.factory_id, fmea_id)):
                continue
            graph = bound_version.snapshot if bound_version else (fmea.graph_data or {})
            if _failure_mode_belongs_to_step(graph, {root}, node_id):
                version_id = bound_version_id
                permitted = True
                break
    else:
        released = await db.scalar(select(FMEAVersion).where(
            FMEAVersion.fmea_id == fmea_id, FMEAVersion.factory_id == ic.factory_id, FMEAVersion.change_type == "approve",
        ).order_by(FMEAVersion.major_no.desc(), FMEAVersion.minor_no.desc()).limit(1))
        graph = released.snapshot if released else (fmea.graph_data or {})
        roots = {_extract_node_id(node) for node in graph.get("nodes", [])
                 if node.get("type") == "ProcessStep" and node.get("name") == ic.process_name}
        permitted = _failure_mode_belongs_to_step(graph, roots, node_id)
        version_id = released.version_id if released else None
    if not permitted:
        raise ValueError("失效模式不属于控制图关联的工序")
    version = str(version_id) if version_id else None
    if (alarm.confirmed_fmea_id, alarm.confirmed_fmea_node_id) == (fmea_id, node_id) and (
        await confirmed_alarm_fmea_version(db, alarm) == version
    ):
        return
    alarm.confirmed_fmea_id = fmea_id
    alarm.confirmed_fmea_node_id = node_id
    await _add_audit_log_no_commit(db, user_id, "UPDATE", "spc_alarms", alarm_id, {
        "confirmed_fmea_id": str(fmea_id), "confirmed_fmea_node_id": node_id,
        "confirmed_fmea_version_id": version,
    }, factory_id=alarm.factory_id)
    await db.commit()


async def record_alarm_reaction(
    db: AsyncSession, alarm_id: uuid.UUID, user_id: uuid.UUID, request: SPCReactionRequest,
) -> SPCAlarm:
    alarm = await db.get(SPCAlarm, alarm_id, with_for_update=True, populate_existing=True)
    if not alarm or alarm.status not in {"acknowledged", "pending_review"}:
        raise ValueError("请先接手告警，已关闭告警不能改写处置")
    previous = alarm.reaction
    current_version = previous["version"] if previous else None
    payload = request.model_dump(mode="json", exclude={"expected_version"})
    if request.expected_version != current_version:
        if previous and previous["recorded_by_id"] == str(user_id) and current_version == (request.expected_version or 0) + 1:
            if all(previous.get(key) == value for key, value in payload.items()):
                return alarm
        raise ValueError("处置记录已变化，请刷新后复核")
    batch = await db.get(SampleBatch, alarm.batch_id) if alarm.batch_id else None
    if batch is not None and batch.batch_no not in request.affected_batches:
        raise ValueError("受影响批次须包含触发告警的批次")
    ic = await db.get(InspectionCharacteristic, alarm.ic_id)
    reaction = SPCReactionOut(
        **request.model_dump(exclude={"expected_version"}), version=(current_version or 0) + 1,
        recorded_by_id=user_id, recorded_at=datetime.now(UTC),
    )
    alarm.reaction = reaction.model_dump(mode="json", exclude={"expected_version"}) | {
        "plans": await published_alarm_reaction_plans(db, ic),
    }
    alarm.status = "pending_review"
    await _add_audit_log_no_commit(db, user_id, "RECORD_REACTION", "spc_alarms", alarm_id, {
        "before": previous, "after": alarm.reaction,
    }, factory_id=alarm.factory_id)
    await db.commit()
    await db.refresh(alarm)
    return alarm


async def review_alarm_reaction(
    db: AsyncSession, alarm_id: uuid.UUID, user_id: uuid.UUID, request: SPCAlarmReview,
) -> SPCAlarm:
    alarm = await db.get(SPCAlarm, alarm_id, with_for_update=True, populate_existing=True)
    if not alarm or not alarm.reaction:
        raise ValueError("缺少已登记的处置与恢复证据")
    if alarm.reaction["version"] != request.reaction_version:
        raise ValueError("处置版本已变化，请重新复核")
    if alarm.status == "closed" and alarm.closed_by_id == user_id and alarm.reaction.get("review_reason") == request.reason:
        return alarm
    if alarm.status != "pending_review":
        raise ValueError("告警不在待复核状态")
    alarm.status = "closed"
    alarm.closed_by_id = user_id
    alarm.closed_at = datetime.now(UTC)
    alarm.reaction = alarm.reaction | {"review_reason": request.reason}
    await _add_audit_log_no_commit(db, user_id, "CLOSE", "spc_alarms", alarm_id, {
        "reaction_version": request.reaction_version, "reason": request.reason,
    }, factory_id=alarm.factory_id)
    await db.commit()
    await db.refresh(alarm)
    return alarm


async def create_capa_from_alarm(
    db: AsyncSession, user_id: uuid.UUID, alarm_id: uuid.UUID
) -> CAPAEightD:
    alarm = await db.get(SPCAlarm, alarm_id, with_for_update=True, populate_existing=True)
    if not alarm:
        raise ValueError("Alarm not found")

    ic = await get_inspection_characteristic(db, alarm.ic_id)
    if not ic:
        raise ValueError("Inspection characteristic not found")

    if alarm.factory_id != ic.factory_id:
        raise LookupError("告警不存在")
    if alarm.confirmed_fmea_id or alarm.confirmed_fmea_node_id:
        fmea = await locked_fmea_link(db, user_id, alarm.confirmed_fmea_id, ic.factory_id, ic.product_line)
        version_id = await confirmed_alarm_fmea_version(db, alarm)
        graph = fmea.graph_data or {}
        if version_id:
            version = await db.get(FMEAVersion, uuid.UUID(version_id))
            if not version or (version.fmea_id, version.factory_id) != (fmea.fmea_id, ic.factory_id):
                raise LookupError("确认的 FMEA 版本不可用")
            graph = version.snapshot
        if not alarm.confirmed_fmea_node_id or not any(
            node.get("type") == "FailureMode" and _extract_node_id(node) == alarm.confirmed_fmea_node_id
            for node in graph.get("nodes", [])
        ):
            raise LookupError("确认的 FMEA 失效模式不可用")

    if alarm.linked_capa_id:
        capa = await db.get(CAPAEightD, alarm.linked_capa_id)
        if capa and (capa.factory_id, capa.product_line_code) == (ic.factory_id, ic.product_line):
            return capa
        raise ValueError("已关联的 8D 无法在当前工厂和产品线访问")

    year = datetime.now(UTC).year
    capa = CAPAEightD(
        document_no=f"8D-{year}-{str(uuid.uuid4())[:8].upper()}",
        title=f"SPC异常: {ic.ic_code} 触发规则{alarm.rule_no}",
        product_line_code=ic.product_line,
        status="D1_TEAM",
        severity="严重",
        created_by=user_id,
        fmea_ref_id=alarm.confirmed_fmea_id,
        fmea_node_id=alarm.confirmed_fmea_node_id,
        factory_id=ic.factory_id,
    )
    db.add(capa)
    await db.flush()

    alarm.linked_capa_id = capa.report_id
    batch = await db.get(SampleBatch, alarm.batch_id) if alarm.batch_id else None
    await _add_audit_log_no_commit(
        db, user_id, "CREATE", "capa_eightd", capa.report_id,
        {
            "alarm_id": str(alarm_id),
            "ic_code": ic.ic_code,
            "confirmed_fmea_id": str(alarm.confirmed_fmea_id) if alarm.confirmed_fmea_id else None,
            "confirmed_fmea_node_id": alarm.confirmed_fmea_node_id,
            "spc_source": {
                "ic_id": str(ic.ic_id), "batch_id": str(batch.batch_id) if batch else None,
                "batch_no": batch.batch_no if batch else None, "sampled_at": batch.sampled_at.isoformat() if batch else None,
                "rule_no": alarm.rule_no,
                "control_limit_snapshot_id": str(alarm.control_limit_snapshot_id) if alarm.control_limit_snapshot_id else None,
                "reaction": alarm.reaction,
            },
        }, factory_id=ic.factory_id,
    )
    await db.commit()
    await db.refresh(capa)
    return capa


async def ingest_external_data(
    db: AsyncSession, scope: RequestScope, data: ExternalDataIngestion,
) -> SampleBatch:
    # Lock the authorized chart through the sample, alarm and outbox transaction.
    query = apply_scope_filter(
        select(InspectionCharacteristic.ic_id).where(InspectionCharacteristic.ic_code == data.ic_code),
        InspectionCharacteristic, Module.SPC, scope.factory_scope, scope.effective_factory_id,
        scope.pl_scope, scope.user, db,
    )
    ic_id = await db.scalar(query.with_for_update())
    if ic_id is None:
        raise LookupError("检验特性不存在")

    return await add_sample_batch(db, scope.user.user_id, ic_id, {
        "batch_no": data.batch_no,
        "sampled_at": data.sampled_at,
        "sample_record_id": data.sample_record_id,
        "values": data.values,
        "source": "external",
    })


async def list_snapshots(db: AsyncSession, ic_id: uuid.UUID) -> list:
    ic = await get_inspection_characteristic(db, ic_id)
    if not ic:
        raise ValueError("Inspection characteristic not found")
    result = await db.execute(
        select(ControlLimitSnapshot)
        .where(ControlLimitSnapshot.ic_id == ic_id)
        .order_by(ControlLimitSnapshot.version_no.desc())
    )
    return result.scalars().all()


async def activate_snapshot(
    db: AsyncSession, user_id: uuid.UUID, ic_id: uuid.UUID, snapshot_id: uuid.UUID,
    change_reason: str = "",
) -> ControlLimitSnapshot:
    ic = await db.get(InspectionCharacteristic, ic_id, with_for_update={"key_share": True}, populate_existing=True)
    if not ic:
        raise ValueError("Inspection characteristic not found")
    if not change_reason.strip():
        raise ValueError("激活控制限必须提供变更原因 (change_reason)")

    snap_result = await db.execute(
        select(ControlLimitSnapshot).where(
            and_(
                ControlLimitSnapshot.snapshot_id == snapshot_id,
                ControlLimitSnapshot.ic_id == ic_id,
            )
        )
    )
    snapshot = snap_result.scalar_one_or_none()
    if not snapshot:
        raise ValueError("Snapshot not found for this characteristic")
    if snapshot.is_active and snapshot.is_locked and ic.control_limits_locked:
        return snapshot
    await _require_msa_for_control_plan_bindings(db, ic)
    await db.execute(
        update(ControlLimitSnapshot)
        .where(ControlLimitSnapshot.ic_id == ic_id)
        .values(is_active=False)
    )
    snapshot.is_active = True
    snapshot.is_locked = True
    ic.control_limits_locked = True
    await _add_audit_log_no_commit(
        db, user_id, "TRANSITION", "control_limit_snapshots", snapshot_id,
        {"action": "activate_control_limit", "version_no": snapshot.version_no, "change_reason": change_reason.strip()}
    )
    await db.commit()
    await db.refresh(snapshot)
    return snapshot


async def get_spc_measurements_for_msa(
    db: AsyncSession,
    ic_id: uuid.UUID,
    limit: int | None = None,
) -> list[dict]:
    """Extract SPC sample measurements for MSA study auto-population.
    
    Returns a flat list of {value, batch_no, sampled_at, sequence_no} dicts
    suitable for populating MSA study measurements (Bias, GRR, Stability, etc.).
    """
    batches_result = await db.execute(
        select(SampleBatch)
        .where(SampleBatch.ic_id == ic_id)
        .options(selectinload(SampleBatch.values))
        .order_by(SampleBatch.sampled_at.desc())
        .limit(limit or 50)
    )
    batches = batches_result.scalars().all()
    
    measurements: list[dict] = []
    for batch in batches:
        for val in sorted(batch.values, key=lambda v: v.sequence_no or 0):
            measurements.append({
                "value": float(val.value),
                "batch_no": batch.batch_no,
                "sampled_at": batch.sampled_at.isoformat() if batch.sampled_at else None,
                "sequence_no": val.sequence_no,
            })
    return measurements
