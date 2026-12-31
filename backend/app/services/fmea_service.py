import hashlib
import json
import re
import uuid
from copy import deepcopy
from datetime import UTC, datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.fmea_limits import MAX_GRAPH_BYTES, check_graph_limits
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaD7NodeAction
from app.models.control_plan import ControlPlan
from app.models.customer_quality import CustomerComplaint, RMARecord
from app.models.fmea import FMEADocument
from app.models.graph_sync_outbox import GraphSyncOutbox
from app.models.spc import SPCAlarm
from app.models.special_characteristic import SpecialCharacteristic
from app.services.embedding_outbox import delete_embeddings_for_entity, enqueue_embedding
from app.services.fmea_submission import validate_fmea_submission
from app.services.product_line_service import lock_candidate_scopes, validate_product_line
from app.services.version_service import _create_fmea_version_no_commit
from app.state_machines.fmea_state import FMEAState, can_transition


def _enqueue_graph_sync(db: AsyncSession, fmea_id: uuid.UUID, event_type: str, **payload) -> None:
    if settings.graph_projection_enabled:
        db.add(GraphSyncOutbox(aggregate_type="fmea", aggregate_id=fmea_id, event_type=event_type, payload=payload))


async def list_fmeas(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    product_line: str | None = None,
    high_rpn: bool = False,
    pending: bool = False,
    allowed_product_line_codes: list[str] | None = None,
    factory_id: uuid.UUID | None = None,
    accessible_factory_ids: list[uuid.UUID] | None = None,
    fmea_type: str | None = None,
    search: str | None = None,
) -> tuple[list[FMEADocument], int]:
    query = select(FMEADocument)
    count_query = select(func.count(FMEADocument.fmea_id))

    if status:
        query = query.where(FMEADocument.status == status)
        count_query = count_query.where(FMEADocument.status == status)

    # 仪表盘「待办事项」下钻：草稿 + 评审中
    if pending:
        query = query.where(FMEADocument.status.in_(["draft", "in_review"]))
        count_query = count_query.where(FMEADocument.status.in_(["draft", "in_review"]))

    if product_line:
        query = query.where(FMEADocument.product_line_code == product_line)
        count_query = count_query.where(FMEADocument.product_line_code == product_line)

    if allowed_product_line_codes is not None:
        query = query.where(FMEADocument.product_line_code.in_(allowed_product_line_codes))
        count_query = count_query.where(FMEADocument.product_line_code.in_(allowed_product_line_codes))

    if accessible_factory_ids is not None:
        query = query.where(FMEADocument.factory_id.in_(accessible_factory_ids))
        count_query = count_query.where(FMEADocument.factory_id.in_(accessible_factory_ids))
    if factory_id is not None:
        query = query.where(FMEADocument.factory_id == factory_id)
        count_query = count_query.where(FMEADocument.factory_id == factory_id)

    if fmea_type:
        query = query.where(FMEADocument.fmea_type == fmea_type)
        count_query = count_query.where(FMEADocument.fmea_type == fmea_type)

    if search and search.strip():
        safe = re.sub(r"([%_\\])", r"\\\1", search.strip())
        like_clause = or_(
            FMEADocument.document_no.ilike(f"%{safe}%", escape="\\"),
            FMEADocument.title.ilike(f"%{safe}%", escape="\\"),
        )
        query = query.where(like_clause)
        count_query = count_query.where(like_clause)

    if high_rpn:
        from app.utils.fmea_graph import build_rpn_rows
        # TEMP: filter in Python. TODO: add max_rpn materialized column
        MAX_HIGH_RPN_SCAN = 500
        query = query.order_by(FMEADocument.created_at.desc()).limit(MAX_HIGH_RPN_SCAN)
        all_docs = (await db.execute(query)).scalars().all()
        filtered = []
        for doc in all_docs:
            nodes = doc.graph_data.get("nodes", []) if doc.graph_data else []
            edges = doc.graph_data.get("edges", []) if doc.graph_data else []
            rows = build_rpn_rows(nodes, edges, doc.fmea_type)
            has_high = any(
                r.get("severity", 0) * r.get("occurrence", 0) * r.get("detection", 0) >= 100
                for r in rows
                if r.get("severity", 0) > 0
            )
            if has_high:
                filtered.append(doc)
        total = len(filtered)
        items = filtered[(page - 1) * page_size : page * page_size]
        return items, total

    query = query.order_by(FMEADocument.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    return items, total


async def get_fmea(db: AsyncSession, fmea_id: uuid.UUID) -> FMEADocument | None:
    result = await db.execute(select(FMEADocument).where(FMEADocument.fmea_id == fmea_id))
    return result.scalar_one_or_none()


async def create_fmea(
    db: AsyncSession, title: str, document_no: str, fmea_type: str, user_id: uuid.UUID,
    product_line_code: str = "DC-DC-100",
    factory_id: uuid.UUID | None = None,
) -> FMEADocument:
    await lock_candidate_scopes(db, [(factory_id, product_line_code)])
    await validate_product_line(db, product_line_code)
    # Check if duplicate document_no exists
    existing_result = await db.execute(
        select(FMEADocument).where(FMEADocument.document_no == document_no)
    )
    if existing_result.scalar_one_or_none():
        raise ValueError(f"FMEA document number '{document_no}' already exists.")

    fmea_id = uuid.uuid4()
    
    # Initialize templates based on FMEA type
    graph_data = {"nodes": [], "edges": []}
    if fmea_type == "PFMEA":
        graph_data["nodes"].append({
            "id": f"pi_{uuid.uuid4().hex[:8]}",
            "type": "ProcessItem",
            "name": "新建过程项目",
            "severity": 0,
            "occurrence": 0,
            "detection": 0
        })
    elif fmea_type == "DFMEA":
        graph_data["nodes"].append({
            "id": f"sys_{uuid.uuid4().hex[:8]}",
            "type": "System",
            "name": "新建系统",
            "severity": 0,
            "occurrence": 0,
            "detection": 0
        })

    fmea = FMEADocument(
        fmea_id=fmea_id,
        title=title,
        document_no=document_no,
        fmea_type=fmea_type,
        product_line_code=product_line_code,
        created_by=user_id,
        updated_by=user_id,
        graph_data=graph_data,  # Inject template graph
        factory_id=factory_id,
    )
    db.add(fmea)

    # Audit log
    audit_log = AuditLog(
        table_name="fmea_documents",
        record_id=fmea_id,
        action="CREATE",
        changed_fields={
            "title": title,
            "document_no": document_no,
            "fmea_type": fmea_type,
            "product_line_code": product_line_code,
            "status": fmea.status,
        },
        operated_by=user_id,
    )
    db.add(audit_log)

    _enqueue_graph_sync(
        db, fmea_id, "fmea.created",
        version=1, product_line_code=product_line_code, fmea_type=fmea_type,
    )

    await enqueue_embedding(db, "fmea_node", fmea.fmea_id, fmea.product_line_code, fmea.factory_id)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"FMEA document number '{document_no}' already exists.") from e

    await db.refresh(fmea)
    return fmea


def _validate_step6_optimization(graph_data: dict) -> None:
    """AIAG-VDA Step6 风险处置门禁（spec US-E2E-02.6 / 02.13）。

    - status=completed → action_taken/completion_date/revised_occurrence/revised_detection/
      revised_ap 必填（revised_severity 可留空若 S 不变）
    - status=not_executed → 关联 FailureCause 的 control_sufficiency_reason 或
      risk_acceptance_reason 非空（placeholder 行回退到 FailureMode）
    - S=9-10 且 AP=H/M → 关联 FailureCause 的 management_review_evidence 非空

    抛 ValueError(sentinel) 由 API 层映射为 422。在 RecommendedAction.status
    归一化之后调用，确保检查的是 canonical 状态值。
    """
    from app.services.action_priority import calculate_ap
    nodes = graph_data.get("nodes") or []
    edges = graph_data.get("edges") or []
    node_map = {n.get("id"): n for n in nodes}
    wizard_scope = graph_data.get("wizardScope") or {}
    requires_verification = bool(wizard_scope.get("scope") or wizard_scope.get("purpose"))

    # First matching edge wins, as in the previous ordered scans.
    action_source, cause_mode, max_severity, detection = {}, {}, {}, {}
    for edge in edges:
        src, dst = edge.get("source"), edge.get("target")
        kind = edge.get("type")
        if kind == "OPTIMIZED_BY":
            action_source.setdefault(dst, node_map.get(src))
        elif kind == "CAUSE_OF":
            cause_mode.setdefault(src, dst)
        elif kind == "EFFECT_OF" and dst in node_map:
            max_severity[src] = max(max_severity.get(src, 0), node_map[dst].get("severity") or 0)
        elif kind == "DETECTED_BY" and dst in node_map:
            detection.setdefault(src, node_map[dst].get("detection") or 0)

    for node in nodes:
        if node.get("type") != "RecommendedAction":
            continue
        status = node.get("status")
        if status == "completed":
            missing = []
            if not (node.get("action_taken") or "").strip():
                missing.append("action_taken")
            if not (node.get("completion_date") or "").strip():
                missing.append("completion_date")
            if not (node.get("revised_occurrence") or 0) > 0:
                missing.append("revised_occurrence")
            if not (node.get("revised_detection") or 0) > 0:
                missing.append("revised_detection")
            if not (node.get("revised_ap") or "").strip():
                missing.append("revised_ap")
            if missing:
                raise ValueError("step6_completed_fields_required")
            if requires_verification and not (node.get("verification_evidence") or "").strip():
                raise ValueError("step6_verification_evidence_required")
        source = action_source.get(node.get("id"))
        if status == "not_executed":
            reason_ok = bool(source) and (
                bool((source.get("control_sufficiency_reason") or "").strip())
                or bool((source.get("risk_acceptance_reason") or "").strip())
            )
            if not reason_ok:
                raise ValueError("step6_not_executed_reason_required")
        # S=9-10 且 AP=H/M → management_review_evidence 必填（源节点 FC，或 FM 回退）。
        # S = 该失效模式各 FailureEffect severity 的最大值（镜像前端 getRowSeverity）；
        # O = 源节点 occurrence；D = 源节点（FC）DETECTED_BY 探测度，回退到 FM。
        if source is not None:
            src_id = source.get("id")
            fm_id = src_id if source.get("type") == "FailureMode" else cause_mode.get(src_id)
            if fm_id is not None:
                s = max_severity.get(fm_id, 0)
                o = source.get("occurrence") or 0
                d = detection.get(src_id) or detection.get(fm_id, 0)
                if s >= 9 and calculate_ap(s, o, d) in ("H", "M"):
                    if not (source.get("management_review_evidence") or "").strip():
                        raise ValueError("step6_management_review_required")


async def _apply_fmea_update(
    db: AsyncSession,
    fmea: FMEADocument,
    title: str | None,
    graph_data: dict | None,
    user_id: uuid.UUID,
    product_line_code: str | None = None,
    lock_version: int | None = None,
    confirmed_latest_lock_version: int | None = None,
    scope=None,
    *, plm_import: bool = False,
) -> FMEADocument:
    """无提交核心：执行 update_fmea 的全部副作用但不 commit/refresh，供 auto_fill_d7 单事务复用。"""
    if graph_data is not None:
        check_graph_limits(graph_data)
    observed_factory_id = fmea.factory_id
    observed_product_line = fmea.product_line_code
    if product_line_code is not None:
        await lock_candidate_scopes(db, [
            (fmea.factory_id, observed_product_line),
            (fmea.factory_id, product_line_code),
        ])
    result = await db.execute(
        select(FMEADocument)
        .where(FMEADocument.fmea_id == fmea.fmea_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    fresh = result.scalar_one()
    if scope is not None:
        from app.core.factory_scope import check_product_line_access, is_factory_visible, resolve_create_factory_id
        if not is_factory_visible(fresh.factory_id, scope):
            raise ValueError("FMEA not found")
        check_product_line_access(fresh.product_line_code, scope)
    if fresh.status not in ("draft", "rework"):
        raise ValueError("fmea_edit_state_changed")
    if fresh.factory_id != observed_factory_id or fresh.product_line_code != observed_product_line:
        raise ValueError("product_line_changed_again")
    if scope is not None and product_line_code is not None and product_line_code != fresh.product_line_code:
        check_product_line_access(product_line_code, scope)
        destination_factory = await resolve_create_factory_id(db, scope, product_line_code)
        if destination_factory != fresh.factory_id:
            raise ValueError("产品线必须属于当前工厂")

    if confirmed_latest_lock_version is not None:
        if fresh.lock_version != confirmed_latest_lock_version:
            raise ValueError("lock_version_changed_again")
    elif lock_version is not None:
        if fresh.lock_version != lock_version:
            raise ValueError("lock_version_mismatch")

    changed_fields = {}
    if title is not None and title != fmea.title:
        changed_fields["title"] = title
        fmea.title = title
    if graph_data is not None:
        existing_scope = (fmea.graph_data or {}).get("wizardScope")
        if existing_scope is not None and graph_data.get("wizardScope") is None:
            raise ValueError("wizard_scope_required")
        from app.services.fmea_characteristics import validate_characteristics
        validate_characteristics(fmea.fmea_type, graph_data)
        # 归一 RecommendedAction.status：legacy（planned/done/undecided/notExecuted/closed）
        # → canonical 4-state（open/in_progress/completed/not_executed）。
        # 在 diff 比较前做，确保归一后的值随 graph_data 落库并计入 changed_fields。
        from app.services.recommended_action_status import normalize_action_status
        for node in graph_data.get("nodes") or []:
            if node.get("type") == "RecommendedAction" and "status" in node:
                normalized = normalize_action_status(node.get("status"))
                if normalized is not None:
                    node["status"] = normalized
        _validate_step6_optimization(graph_data)
        # A BOM reimport also replaces trace links, even when the JSON is unchanged.
        if plm_import or graph_data != fmea.graph_data:
            canonical = json.dumps(graph_data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if len(canonical) > MAX_GRAPH_BYTES:  # Normalization can expand legacy status strings.
                raise ValueError("FMEA 图超过 2 MiB")
            changed_fields["graph_data"] = {
                "node_count": len(graph_data.get("nodes", [])),
                "edge_count": len(graph_data.get("edges", [])),
                "sha256": hashlib.sha256(canonical).hexdigest(),
            }
            fmea.graph_data = graph_data
    if product_line_code is not None and product_line_code != fmea.product_line_code:
        await validate_product_line(db, product_line_code)
        changed_fields["product_line_code"] = product_line_code
        fmea.product_line_code = product_line_code
    fmea.updated_by = user_id

    if changed_fields:
        fmea.lock_version += 1
        db.add(AuditLog(
            table_name="fmea_documents", record_id=fmea.fmea_id,
            action="UPDATE", changed_fields=changed_fields, operated_by=user_id,
            factory_id=fmea.factory_id,
        ))
        _enqueue_graph_sync(
            db, fmea.fmea_id, "fmea.updated",
            version=fmea.version, product_line_code=fmea.product_line_code,
        )
        if confirmed_latest_lock_version is not None:
            db.add(AuditLog(
                table_name="fmea_documents", record_id=fmea.fmea_id,
                action="FORCE_SAVE_OVERRIDE",
                changed_fields={"reason": "User confirmed overwrite after conflict detection"},
                operated_by=user_id, factory_id=fmea.factory_id,
            ))
        if graph_data is not None or product_line_code is not None:
            from app.services.recommendation_service import RecommendationService, _NullGraphRepo
            rec_service = RecommendationService(db=db, graph_repo=_NullGraphRepo())
            await rec_service.invalidate_cache_for_fmea(fmea.fmea_id)

        # Search hits are bound to lock_version. Even metadata-only revisions
        # must rebind retained vectors, but a no-op has no new version to index.
        await enqueue_embedding(db, "fmea_node", fmea.fmea_id, fmea.product_line_code, fmea.factory_id)
    return fmea


async def update_fmea(
    db: AsyncSession,
    fmea: FMEADocument,
    title: str | None,
    graph_data: dict | None,
    user_id: uuid.UUID,
    product_line_code: str | None = None,
    lock_version: int | None = None,
    confirmed_latest_lock_version: int | None = None,
    adoptions: list | None = None,
    scope=None,
) -> FMEADocument:
    fmea = await _apply_fmea_update(
        db, fmea, title, graph_data, user_id, product_line_code,
        lock_version, confirmed_latest_lock_version, scope=scope,
    )
    if adoptions:
        from app.services.adoption_audit import write_adoption_audits
        await write_adoption_audits(db, fmea.fmea_id, adoptions, user_id)
    await db.commit()
    await db.refresh(fmea)
    return fmea


async def delete_fmea(
    db: AsyncSession,
    fmea_id: uuid.UUID,
    user_id: uuid.UUID,
    scope=None,
    *,
    expected_scope: tuple[uuid.UUID, str] | None = None,
) -> None:
    from app.services.capa_review_source_guard import (
        assert_source_references_unchanged,
        lock_source_capa_references,
    )

    fmea = await get_fmea(db, fmea_id)
    if fmea is None:
        raise ValueError("FMEA not found")
    observed_scope = expected_scope or (fmea.factory_id, fmea.product_line_code)
    locked_capa_ids = await lock_source_capa_references(db, "fmea", fmea_id)
    await lock_candidate_scopes(
        db, [observed_scope]
    )
    fresh = await db.scalar(
        select(FMEADocument)
        .where(FMEADocument.fmea_id == fmea_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None:
        raise ValueError("FMEA not found")
    if (fresh.factory_id, fresh.product_line_code) != observed_scope:
        raise ValueError("product_line_changed_again")
    if expected_scope is not None and fresh.status not in ("draft", "rework"):
        raise ValueError("fmea_edit_state_changed")
    if scope is not None:
        from app.core.factory_scope import check_factory_access, check_product_line_access
        check_factory_access(fresh.factory_id, scope)
        check_product_line_access(fresh.product_line_code, scope)
    fmea = fresh
    await assert_source_references_unchanged(db, "fmea", fmea_id, locked_capa_ids)
    # Audit log for deletion
    audit_log = AuditLog(
        table_name="fmea_documents",
        record_id=fmea_id,
        action="DELETE",
        changed_fields={"title": fmea.title, "document_no": fmea.document_no, "fmea_type": fmea.fmea_type},
        operated_by=user_id,
    )
    db.add(audit_log)
    _enqueue_graph_sync(
        db, fmea_id, "fmea.deleted",
        product_line_code=fmea.product_line_code, fmea_type=fmea.fmea_type,
    )
    # document_embeddings has no FK to fmea_documents (denormalized
    # entity_type/entity_id), so the row delete does not cascade — clean the
    # FMEA's node embeddings explicitly, in the same transaction, BEFORE commit.
    await delete_embeddings_for_entity(db, "fmea_node", fmea_id)
    # Several nullable FKs to fmea_documents have no ondelete clause (Postgres
    # NO ACTION): control_plans / capa_eightd / customer_complaints /
    # rma_records / special_characteristics / spc_alarms. Null them out in the
    # same transaction so deleting a (rework) FMEA that's still referenced by a
    # ControlPlan / CAPA / etc. doesn't raise IntegrityError. Mirrors the
    # ondelete=SET NULL already used by apqp.
    await _null_out_fmea_references(db, fmea_id)
    # capa_d7_node_action.fmea_id is NOT NULL (ON DELETE CASCADE at DB level for
    # fresh schemas), but also clean explicitly so deletion works on schemas
    # where the constraint is still NO ACTION, and to mirror the app-level
    # cleanup pattern above. D7 action state is meaningless once the FMEA is
    # gone; the AuditLog D7_NODE_* / D7_AUTO_FILLED_FMEA entries still record
    # what happened.
    await db.execute(delete(CapaD7NodeAction).where(CapaD7NodeAction.fmea_id == fmea_id))
    await db.delete(fmea)
    await db.commit()


async def _null_out_fmea_references(db: AsyncSession, fmea_id: uuid.UUID) -> None:
    """Set nullable fmea_ref_id / source_fmea_id / confirmed_fmea_id columns
    that point at fmea_id to NULL, so the FMEA row can be deleted without
    tripping a NO-ACTION FK constraint."""
    for model, column in (
        (ControlPlan, ControlPlan.fmea_ref_id),
        (CAPAEightD, CAPAEightD.fmea_ref_id),
        (CustomerComplaint, CustomerComplaint.fmea_ref_id),
        (RMARecord, RMARecord.fmea_ref_id),
        (SpecialCharacteristic, SpecialCharacteristic.source_fmea_id),
        (SPCAlarm, SPCAlarm.confirmed_fmea_id),
    ):
        await db.execute(update(model).where(column == fmea_id).values({column: None}))


async def transition_fmea(
    db: AsyncSession,
    fmea: FMEADocument,
    target_status: str,
    user_id: uuid.UUID,
    reason: str | None = None,
    scope=None,
) -> FMEADocument:
    fmea = await _stage_transition(db, fmea, target_status, user_id, reason, scope)
    await db.commit()
    await db.refresh(fmea)
    return fmea


async def stage_control_revision(db, fmea, graph, user_id, reason, *, scope):
    """Open and snapshot a working revision in the caller's audit transaction."""
    if fmea.fmea_type != "PFMEA" or fmea.status != "approved" or not reason.strip():
        raise ValueError("PFMEA cannot be revised")
    lock = fmea.lock_version
    fmea = await _stage_transition(db, fmea, "rework", user_id, reason, scope)
    await db.flush()
    await _apply_fmea_update(db, fmea, None, graph, user_id, lock_version=lock, scope=scope)
    return await _create_fmea_version_no_commit(db, fmea, "manual", "控制措施修订草稿", user_id)


async def _stage_transition(
    db: AsyncSession,
    fmea: FMEADocument,
    target_status: str,
    user_id: uuid.UUID,
    reason: str | None = None,
    scope=None,
) -> FMEADocument:
    original_scope = (fmea.factory_id, fmea.product_line_code)
    original_status = fmea.status
    fmea = (
        await db.execute(
            select(FMEADocument)
            .where(FMEADocument.fmea_id == fmea.fmea_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if fmea is None or (fmea.factory_id, fmea.product_line_code) != original_scope:
        raise ValueError("FMEA 的数据范围已变化，请刷新后重试")
    if fmea.status != original_status:
        raise ValueError("FMEA 的状态已变化，请刷新后重试")
    if scope is not None:
        from app.core.factory_scope import authorize_object
        from app.core.permissions import Module, PermissionLevel
        minimum = PermissionLevel.APPROVE if target_status == "approved" or (
            target_status == "rework" and original_status != "approved"
        ) else PermissionLevel.EDIT
        fmea = await authorize_object(db, scope, FMEADocument, fmea.fmea_id, Module.FMEA, minimum, lock=True)
    current = FMEAState(fmea.status)
    target = FMEAState(target_status)

    if not can_transition(current, target):
        allowed = [s.value for s in FMEAState if can_transition(current, s)]
        raise ValueError(f"Cannot transition from {fmea.status} to {target_status}. Allowed: {allowed}")

    if target == FMEAState.IN_REVIEW:
        current_graph = deepcopy(fmea.graph_data or {})
        validate_fmea_submission(current_graph, process_fmea=fmea.fmea_type == "PFMEA")
        if current_graph != fmea.graph_data:
            fmea.graph_data = current_graph

    old_status = fmea.status
    fmea.status = target_status
    fmea.updated_by = user_id

    if target == FMEAState.APPROVED:
        fmea.approved_by = user_id
        fmea.approved_at = datetime.now(UTC)

    # Create version snapshot on submit or approve
    version = None
    if target in (FMEAState.IN_REVIEW, FMEAState.APPROVED):
        change_type = "approve" if target == FMEAState.APPROVED else "submit"
        change_summary = (
            f"状态变更：{old_status} → {target_status}"
            if target == FMEAState.IN_REVIEW
            else "审批通过，版本发布"
        )
        version = await _create_fmea_version_no_commit(db, fmea, change_type, change_summary, user_id)

    # Audit log
    transition_changed = {
        "old_status": old_status,
        "new_status": target_status,
    }
    if reason and reason.strip():
        transition_changed["reason"] = reason.strip()
    audit_log = AuditLog(
        table_name="fmea_documents",
        record_id=fmea.fmea_id,
        action="TRANSITION",
        changed_fields=transition_changed,
        operated_by=user_id,
    )
    db.add(audit_log)

    _enqueue_graph_sync(
        db, fmea.fmea_id, "fmea.approved" if target == FMEAState.APPROVED else "fmea.updated",
        version=fmea.version, product_line_code=fmea.product_line_code, status=target_status,
    )

    # CP sync_pending outbox — 仅 PFMEA 审批触发（DFMEA 不关联控制计划）。
    if target == FMEAState.APPROVED and version is not None and fmea.fmea_type == "PFMEA":
        from app.models.cp_sync_outbox import CPSyncOutbox
        db.add(CPSyncOutbox(
            fmea_id=fmea.fmea_id,
            fmea_version_id=version.version_id,
            event_type="cp.sync_pending_set",
            payload={"user_id": str(user_id)},
        ))

    return fmea
