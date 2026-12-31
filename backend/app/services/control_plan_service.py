import asyncio
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.permissions import PermissionLevel
from app.database import get_tenant_aware_session
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.services.control_plan_measurement_service import (
    MEASUREMENT_LINK_FIELDS,
    check_measurement_links,
    measure_plan_evidence,
)
from app.schemas.characteristic import CharacteristicSourceRef
from app.schemas.control_plan import (
    ControlPlanCreate, ControlPlanItemCreate, ControlPlanItemResponse, ControlPlanUpdate, ImportFromFMEARequest,
)
from app.services.cp_validation.engine import CPValidationEngine
from app.services.cp_validation.rule_engine import rule_r001_control_method, rule_r002_reaction_plan
from app.services.cp_validation.source import require_source
from app.services.product_line_service import lock_candidate_scopes, validate_product_line
from app.services.version_service import (
    create_cp_version,
    get_latest_approved_cp_version,
    restore_control_plan_snapshot,
    stage_cp_version,
    verify_fmea_version,
)


async def _run_validation_background(cp_id: uuid.UUID, user_id: uuid.UUID, trigger: str) -> None:
    """Run CP validation in a background task with an isolated DB session."""
    async with get_tenant_aware_session() as db:
        try:
            engine = CPValidationEngine()
            await engine.validate(db, cp_id, user_id, trigger=trigger)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Background CP validation failed for %s", cp_id)


async def create_audit_log(
    db: AsyncSession,
    user_id: uuid.UUID,
    action: str,
    target_type: str,
    target_id: uuid.UUID,
    detail: dict | None = None,
) -> AuditLog:
    """Create an AuditLog entry."""
    audit_log = AuditLog(
        table_name=target_type,
        record_id=target_id,
        action=action,
        changed_fields=detail or {},
        operated_by=user_id,
    )
    db.add(audit_log)
    return audit_log


async def generate_document_no(db: AsyncSession) -> str:
    """Return next CP-2026-XXX number based on count of existing control plans."""
    count_query = select(func.count(ControlPlan.cp_id))
    result = await db.execute(count_query)
    count = result.scalar() or 0
    next_num = count + 1
    return f"CP-2026-{next_num:03d}"


async def create_control_plan(
    db: AsyncSession, data: ControlPlanCreate, user_id: uuid.UUID, *, factory_id: uuid.UUID | None = None
) -> ControlPlan:
    """Create a new ControlPlan. Use provided document_no if given, else auto-generate."""
    await lock_candidate_scopes(db, [(factory_id, data.product_line_code)])
    await validate_product_line(db, data.product_line_code)
    await require_source(db, user_id, data.fmea_ref_id, factory_id, data.product_line_code, PermissionLevel.CREATE)
    document_no = data.document_no if data.document_no else await generate_document_no(db)

    cp = ControlPlan(
        cp_id=uuid.uuid4(),
        document_no=document_no,
        title=data.title,
        product_line_code=data.product_line_code,
        fmea_ref_id=data.fmea_ref_id,
        phase=data.phase,
        part_no=data.part_no,
        part_name=data.part_name,
        contact_info=data.contact_info,
        drawing_rev=data.drawing_rev,
        org_factory=data.org_factory,
        core_group=data.core_group,
        created_by=user_id,
        updated_by=user_id,
        factory_id=factory_id,
        items=[],
    )
    db.add(cp)

    await create_audit_log(
        db,
        user_id=user_id,
        action="CREATE",
        target_type="control_plans",
        target_id=cp.cp_id,
        detail={
            "document_no": document_no,
            "title": data.title,
            "phase": data.phase,
        },
    )

    await db.commit()
    await db.refresh(cp)
    await db.refresh(cp, ["items"])
    return cp


async def get_control_plan(
    db: AsyncSession, cp_id: uuid.UUID, *, for_update: bool = False
) -> ControlPlan | None:
    """Get a ControlPlan by UUID with items eagerly loaded."""
    query = (
        select(ControlPlan)
        .options(selectinload(ControlPlan.items))
        .where(ControlPlan.cp_id == cp_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        query = query.with_for_update()
    return await db.scalar(query)


async def list_control_plans(
    db: AsyncSession, page: int = 1, page_size: int = 20, product_line: str | None = None,
    factory_id: uuid.UUID | None = None,
    accessible_factory_ids: list[uuid.UUID] | None = None, allowed_product_lines: list[str] | None = None,
) -> dict:
    """Return paginated list of control plans."""
    query = (
        select(ControlPlan)
        .options(selectinload(ControlPlan.items))
        .order_by(ControlPlan.created_at.desc())
    )
    count_query = select(func.count(ControlPlan.cp_id))

    if product_line:
        query = query.where(ControlPlan.product_line_code == product_line)
        count_query = count_query.where(ControlPlan.product_line_code == product_line)
    if accessible_factory_ids is not None:
        query = query.where(ControlPlan.factory_id.in_(accessible_factory_ids))
        count_query = count_query.where(ControlPlan.factory_id.in_(accessible_factory_ids))
    if factory_id:
        query = query.where(ControlPlan.factory_id == factory_id)
        count_query = count_query.where(ControlPlan.factory_id == factory_id)
    if allowed_product_lines is not None:
        query = query.where(ControlPlan.product_line_code.in_(allowed_product_lines))
        count_query = count_query.where(ControlPlan.product_line_code.in_(allowed_product_lines))

    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def update_control_plan(
    db: AsyncSession,
    cp: ControlPlan,
    data: ControlPlanUpdate,
    user_id: uuid.UUID,
    scope=None,
) -> ControlPlan:
    """Update control plan fields while the plan is a draft."""
    lock_version = data.lock_version
    confirmed_latest_lock_version = data.confirmed_latest_lock_version

    requested_product_line = data.product_line_code
    observed_factory = cp.factory_id
    observed_product_line = cp.product_line_code
    if requested_product_line is not None:
        await lock_candidate_scopes(db, [
            (cp.factory_id, observed_product_line),
            (cp.factory_id, requested_product_line),
        ])

    # 原子乐观锁校验：强制刷新 + SELECT ... FOR UPDATE
    result = await db.execute(
        select(ControlPlan)
        .where(ControlPlan.cp_id == cp.cp_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    fresh = result.scalar_one_or_none()
    if fresh is None:
        raise ValueError("Control plan not found")
    if scope is not None:
        from app.core.factory_scope import check_factory_access, check_product_line_access
        check_factory_access(fresh.factory_id, scope)
        check_product_line_access(fresh.product_line_code, scope)
    if (fresh.factory_id, fresh.product_line_code) != (observed_factory, observed_product_line):
        raise ValueError("product_line_changed_again")
    if fresh.status != "draft":
        raise ValueError("仅草稿控制计划可以编辑。")
    if scope is not None and requested_product_line is not None and requested_product_line != observed_product_line:
        check_product_line_access(requested_product_line, scope)
        from app.core.factory_scope import resolve_create_factory_id
        destination_factory = await resolve_create_factory_id(db, scope, requested_product_line)
        if destination_factory != fresh.factory_id:
            raise ValueError("产品线必须属于当前工厂")
    if confirmed_latest_lock_version is not None:
        if fresh.lock_version != confirmed_latest_lock_version:
            raise ValueError("lock_version_changed_again")
    elif lock_version is not None:
        if fresh.lock_version != lock_version:
            raise ValueError("lock_version_mismatch")

    if data.product_line_code is not None:
        await validate_product_line(db, data.product_line_code)
    if requested_product_line and requested_product_line != observed_product_line:
        if await get_latest_approved_cp_version(db, cp):
            raise ValueError("已发布的控制计划不能迁移产品线，请为目标产品线新建计划。")
    await require_source(
        db, user_id, data.fmea_ref_id or fresh.fmea_ref_id, fresh.factory_id, requested_product_line or observed_product_line,
    )
    if data.items is None and requested_product_line and requested_product_line != observed_product_line:
        existing_items = await db.scalars(select(ControlPlanItem).where(ControlPlanItem.cp_id == cp.cp_id))
        await check_measurement_links(db, cp, requested_product_line, [
            {field: getattr(item, field) for field in MEASUREMENT_LINK_FIELDS}
            for item in existing_items
        ])

    changed_fields = {}

    # Handle items replacement if provided
    if data.items is not None:
        import json
        items_result = await db.execute(
            select(ControlPlanItem).where(ControlPlanItem.cp_id == cp.cp_id)
            .order_by(ControlPlanItem.sort_order)
        )
        existing_items = list(items_result.scalars().all())
        existing_by_id = {str(i.item_id): i for i in existing_items}

        # Always validate IDs first (even when content looks unchanged) so
        # duplicate / foreign / garbage IDs cannot bypass checks via
        # items_changed == false. Only empty or temp-* may mean "new".
        resolved: list[tuple[ControlPlanItemCreate, str | None]] = []
        seen_uuid_ids: set[str] = set()  # canonical UUID form (catches case/brace/hex variants)
        seen_temp_ids: set[str] = set()  # raw temp-* string form
        for item_data in data.items:
            raw_id = getattr(item_data, "item_id", None)
            raw_s = str(raw_id).strip() if raw_id is not None else ""
            if not raw_s:
                resolved.append((item_data, None))
                continue
            if raw_s.lower().startswith("temp-"):
                if raw_s in seen_temp_ids:
                    raise ValueError(f"重复 item_id: {raw_s}")
                seen_temp_ids.add(raw_s)
                resolved.append((item_data, None))
                continue
            # Canonicalize UUID BEFORE dedup so different text forms of the same
            # UUID (case/braces/no-dashes) cannot bypass duplicate detection.
            try:
                cand = uuid.UUID(raw_s)
            except (ValueError, AttributeError, TypeError) as e:
                raise ValueError(f"非法 item_id（须为空、temp-* 或本 CP 的 UUID）: {raw_s}") from e
            sid = str(cand)
            if sid in seen_uuid_ids:
                raise ValueError(f"重复 item_id: {sid}")
            seen_uuid_ids.add(sid)
            if sid not in existing_by_id:
                raise ValueError(f"item_id 不属于当前控制计划: {sid}")
            source_ref = existing_by_id[sid].source_characteristic_ref
            if source_ref is not None:
                try:
                    source_step_id = CharacteristicSourceRef.model_validate(source_ref).step_id
                except ValueError as exc:
                    raise ValueError("stored source_characteristic_ref is invalid") from exc
                if item_data.source_fmea_node_id not in (None, source_step_id):
                    raise ValueError("source_fmea_node_id must match source_characteristic_ref.step_id")
            resolved.append((item_data, sid))

        measurement_links = [
            {
                field: (getattr(existing_by_id[reuse_key], field)
                        if reuse_key and field not in row.model_fields_set else getattr(row, field))
                for field in MEASUREMENT_LINK_FIELDS
            }
            for row, reuse_key in resolved
        ]
        await check_measurement_links(
            db, cp, requested_product_line or cp.product_line_code, measurement_links,
        )

        # Detect content + identity change (include item_id so temp→new is not skipped)
        items_changed = len(existing_items) != len(data.items)
        if not items_changed:
            for old, (new, reuse_key), links in zip(existing_items, resolved, measurement_links, strict=True):
                if reuse_key != str(old.item_id):
                    items_changed = True
                    break
                old_dict = {
                    k: getattr(old, k) for k in [
                        "step_no", "process_name", "equipment", "characteristic_no",
                        "product_characteristic", "process_characteristic", "special_class",
                        "specification_tolerance", "evaluation_method", "sample_size",
                        "sample_frequency", "control_method", "reaction_plan",
                        "source_fmea_node_id", "sort_order",
                    ]
                }
                new_dict = {
                    k: getattr(new, k) for k in [
                        "step_no", "process_name", "equipment", "characteristic_no",
                        "product_characteristic", "process_characteristic", "special_class",
                        "specification_tolerance", "evaluation_method", "sample_size",
                        "sample_frequency", "control_method", "reaction_plan",
                        "source_fmea_node_id", "sort_order",
                    ]
                }
                if old.source_characteristic_ref is not None:
                    new_dict["source_fmea_node_id"] = old.source_fmea_node_id
                if (
                    json.dumps(old_dict, sort_keys=True, default=str) != json.dumps(new_dict, sort_keys=True, default=str)
                    or any(getattr(old, field) != value for field, value in links.items())
                ):
                    items_changed = True
                    break

        if items_changed:
            keep_ids: set[str] = set()
            created = 0
            for idx, ((item_data, reuse_key), links) in enumerate(zip(resolved, measurement_links, strict=True)):
                if reuse_key is not None:
                    keep_ids.add(reuse_key)
                    old = existing_by_id[reuse_key]
                    old.step_no = item_data.step_no
                    old.process_name = item_data.process_name
                    old.equipment = item_data.equipment
                    old.characteristic_no = item_data.characteristic_no
                    old.product_characteristic = item_data.product_characteristic
                    old.process_characteristic = item_data.process_characteristic
                    old.special_class = item_data.special_class
                    old.specification_tolerance = item_data.specification_tolerance
                    old.evaluation_method = item_data.evaluation_method
                    old.sample_size = item_data.sample_size
                    old.sample_frequency = item_data.sample_frequency
                    old.control_method = item_data.control_method
                    old.reaction_plan = item_data.reaction_plan
                    old.gauge_id = links["gauge_id"]
                    old.spc_chart_id = links["spc_chart_id"]
                    old.source_fmea_node_id = (
                        CharacteristicSourceRef.model_validate(old.source_characteristic_ref).step_id
                        if old.source_characteristic_ref is not None
                        else item_data.source_fmea_node_id
                    )
                    old.sort_order = idx
                    continue
                db.add(ControlPlanItem(
                    item_id=uuid.uuid4(),
                    cp_id=cp.cp_id,
                    factory_id=cp.factory_id,
                    step_no=item_data.step_no,
                    process_name=item_data.process_name,
                    equipment=item_data.equipment,
                    characteristic_no=item_data.characteristic_no,
                    product_characteristic=item_data.product_characteristic,
                    process_characteristic=item_data.process_characteristic,
                    special_class=item_data.special_class,
                    specification_tolerance=item_data.specification_tolerance,
                    evaluation_method=item_data.evaluation_method,
                    sample_size=item_data.sample_size,
                    sample_frequency=item_data.sample_frequency,
                    control_method=item_data.control_method,
                    reaction_plan=item_data.reaction_plan,
                    source_fmea_node_id=item_data.source_fmea_node_id,
                    sort_order=idx,
                    **links,
                ))
                created += 1
            deleted = 0
            for sid, old in existing_by_id.items():
                if sid not in keep_ids:
                    await db.delete(old)
                    deleted += 1

            changed_fields["items_count"] = len(keep_ids) + created
            changed_fields["items_updated"] = len(keep_ids)
            changed_fields["items_created"] = created
            changed_fields["items_deleted"] = deleted

    for field in (
        "title", "document_no", "fmea_ref_id", "phase", "part_no", "part_name",
        "contact_info", "drawing_rev", "org_factory", "core_group", "product_line_code",
    ):
        value = getattr(data, field)
        if value is not None and value != getattr(cp, field):
            changed_fields[field] = str(value) if isinstance(value, uuid.UUID) else value
            setattr(cp, field, value)
            if field == "fmea_ref_id":
                cp.source_fmea_version_id = None
    cp.updated_by = user_id

    if changed_fields:
        cp.lock_version += 1  # 只在有实际变更时递增乐观锁版本
        await create_audit_log(
            db,
            user_id=user_id,
            action="UPDATE",
            target_type="control_plans",
            target_id=cp.cp_id,
            detail=changed_fields,
        )

        # 强制覆盖时记录审计日志
        if confirmed_latest_lock_version is not None:
            await create_audit_log(
                db,
                user_id=user_id,
                action="FORCE_SAVE_OVERRIDE",
                target_type="control_plans",
                target_id=cp.cp_id,
                detail={"reason": "User confirmed overwrite after conflict detection"},
            )

    await require_source(db, user_id, cp.fmea_ref_id, cp.factory_id, cp.product_line_code)
    await db.commit()
    await db.refresh(cp, ["updated_at", "items"])

    # Trigger background validation only when fields actually changed
    if changed_fields:
        asyncio.create_task(
            _run_validation_background(cp.cp_id, user_id, trigger="auto_on_save")
        )

    return cp


async def stage_legacy_classifications(db: AsyncSession, cp: ControlPlan, changes, *, scope) -> None:
    """Apply one locked draft edit. The caller commits the SC links with this edit."""
    from app.core.factory_scope import authorize_object
    from app.core.permissions import Module, PermissionLevel

    if not changes:
        return
    expected = cp.lock_version
    fresh = await authorize_object(db, scope, ControlPlan, cp.cp_id, Module.PLANNING, PermissionLevel.EDIT, lock=True)
    if fresh.status != "draft" or fresh.lock_version != expected:
        raise ValueError("控制计划已变化，请刷新后重试")
    edits = []
    for item, new_class in changes:
        if (item.cp_id != fresh.cp_id or item.factory_id != fresh.factory_id
                or item.source_characteristic_ref is not None or new_class not in ("CC", "SC")):
            raise ValueError("仅允许同步同一控制计划的旧版草稿行")
        edits.append({"item_id": str(item.item_id), "before": item.special_class, "after": new_class})
    for item, new_class in changes:
        item.special_class = new_class
    fresh.lock_version += 1
    fresh.updated_by = scope.user.user_id
    await create_audit_log(db, scope.user.user_id, "UPDATE", "control_plans", fresh.cp_id,
                           {"special_class": edits, "lock_version": fresh.lock_version})


async def delete_control_plan(
    db: AsyncSession, cp: ControlPlan, user_id: uuid.UUID, scope=None
) -> None:
    """Delete a control plan and log the action."""
    from app.services.capa_review_source_guard import (
        assert_source_references_unchanged,
        lock_source_capa_references,
    )

    locked_capa_ids = await lock_source_capa_references(db, "control_plan", cp.cp_id)
    observed_scope = (cp.factory_id, cp.product_line_code)
    await lock_candidate_scopes(
        db, [observed_scope]
    )
    fresh = await db.scalar(
        select(ControlPlan)
        .where(ControlPlan.cp_id == cp.cp_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None:
        raise ValueError("Control plan not found")
    if (fresh.factory_id, fresh.product_line_code) != observed_scope:
        raise ValueError("product_line_changed_again")
    if await get_latest_approved_cp_version(db, fresh):
        raise ValueError("已发布的控制计划保留历史，不可删除。")

    if scope is not None:
        from app.core.factory_scope import check_factory_access, check_product_line_access
        check_factory_access(fresh.factory_id, scope)
        check_product_line_access(fresh.product_line_code, scope)
    cp_id = fresh.cp_id
    await assert_source_references_unchanged(db, "control_plan", cp_id, locked_capa_ids)
    await db.delete(fresh)

    await create_audit_log(
        db,
        user_id=user_id,
        action="DELETE",
        target_type="control_plans",
        target_id=cp_id,
        detail={"document_no": fresh.document_no, "title": fresh.title},
    )

    await db.commit()


async def _validate_control_plan_release(
    db: AsyncSession, cp: ControlPlan, *, approving: bool = False,
) -> FMEAVersion | None:
    from app.services.gauge_service import validate_gauge_for_use

    await check_measurement_links(db, cp, cp.product_line_code, [
        {field: getattr(item, field) for field in MEASUREMENT_LINK_FIELDS}
        for item in cp.items
    ])
    for item in cp.items:
        if item.gauge_id:
            await validate_gauge_for_use(db, item.gauge_id)

    if approving:
        _, _, measurement_blockers = await measure_plan_evidence(db, cp, cp.items)
        if measurement_blockers:
            raise ValueError(measurement_blockers[0])

    missing_headers = [
        label
        for value, label in [
            (cp.part_no, "零件编号"), (cp.drawing_rev, "图纸版本"), (cp.core_group, "核心小组"),
        ]
        if not (value or "").strip()
    ]
    if missing_headers:
        raise ValueError(f"请补齐控制计划表头：{'、'.join(missing_headers)}。")
    if not cp.items:
        raise ValueError("请填写至少一条控制明细。")

    for item in cp.items:
        characteristic = (item.product_characteristic or "").strip() or (item.process_characteristic or "").strip()
        row_label = item.characteristic_no or characteristic or str(item.item_id)
        missing = [
            label
            for value, label in [
                (item.step_no, "工序号"),
                (characteristic, "特性"),
                (item.specification_tolerance, "规范或公差"),
                (item.evaluation_method, "测量或检查方法"),
                (item.sample_size, "样本量"),
                (item.sample_frequency, "检验频次"),
                (item.control_method, "控制方法"),
            ]
            if not (value or "").strip()
        ]
        if missing:
            raise ValueError(f"控制明细 {row_label} 缺少：{'、'.join(missing)}。")

        method_findings, _ = rule_r001_control_method([item])
        if method_findings:
            raise ValueError(f"控制明细 {row_label} 需要填写具体控制方法。")
        reaction_findings, _ = rule_r002_reaction_plan([item])
        reaction = (item.reaction_plan or "").strip()
        notification_only = re.fullmatch(r"(?:仅|只)?(?:通知|告知|报告)[^，。；、,;且并]+", reaction.rstrip("。！!"))
        if reaction_findings or notification_only:
            raise ValueError(f"控制明细 {row_label} 的反应计划需要填写异常处置和恢复条件。")

    if cp.fmea_ref_id is None:
        return None

    source = await get_approved_pfmea_version(
        db, cp, cp.fmea_ref_id, cp.source_fmea_version_id,
    )
    if source is None or not await verify_fmea_version(db, source.version_id):
        raise ValueError("请选择本工厂及产品线适用的已批准 PFMEA 版本。")

    graph = source.snapshot
    nodes = {node["id"]: node for node in graph.get("nodes", []) if "id" in node}
    edges = graph.get("edges", [])
    work_element_steps = {
        edge["target"]: nodes.get(edge["source"], {})
        for edge in edges if edge.get("type") == "HAS_WORK_ELEMENT"
    }
    for edge in edges:
        owner = nodes.get(edge.get("source"), {})
        function = nodes.get(edge.get("target"), {})
        if edge.get("type") not in (None, "HAS_FUNCTION"):
            continue
        if owner.get("type") == "ProcessStep" and function.get("type") == "ProcessStepFunction":
            step, kind = owner, "product"
        elif owner.get("type") == "ProcessWorkElement" and function.get("type") == "ProcessWorkElementFunction":
            step, kind = work_element_steps.get(owner["id"], {}), "process"
        else:
            continue
        if step.get("type") != "ProcessStep":
            continue
        features = function.get("characteristics")
        if features is None:
            features = [function] if kind == "product" else []
        for feature in features:
            classification = (feature.get("classification") or "").upper()
            if classification not in {"SC", "CC"}:
                continue
            if not any(
                item.step_no == step.get("process_number")
                and item.source_fmea_node_id == step["id"]
                and getattr(item, f"{kind}_characteristic") == feature.get("name")
                and (item.special_class or "").upper() == classification
                and (function.get("characteristics") is None or (
                    (item.source_characteristic_ref or {}).get("characteristic_id") == feature.get("id")
                    and (item.source_characteristic_ref or {}).get("function_id") == function["id"]
                ))
                for item in cp.items
            ):
                raise ValueError(
                    f"缺少工序 {step.get('process_number')} 的特殊特性 {feature.get('name')} ({classification})。"
                )
    return source


async def get_approved_pfmea_version(
    db: AsyncSession,
    cp: ControlPlan,
    fmea_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
) -> FMEAVersion | None:
    query = (
        select(FMEAVersion)
        .join(FMEADocument, FMEADocument.fmea_id == FMEAVersion.fmea_id)
        .where(
            FMEAVersion.fmea_id == fmea_id,
            FMEAVersion.factory_id == cp.factory_id,
            FMEAVersion.change_type == "approve",
            FMEAVersion.major_no >= 1,
            FMEAVersion.minor_no == 0,
            FMEADocument.fmea_type == "PFMEA",
            FMEADocument.factory_id == cp.factory_id,
            FMEADocument.product_line_code == cp.product_line_code,
        )
    )
    if version_id is not None:
        query = query.where(FMEAVersion.version_id == version_id)
    versions = (await db.scalars(query.order_by(FMEAVersion.major_no.desc()).limit(2))).all()
    if not versions or (len(versions) > 1 and versions[0].major_no == versions[1].major_no):
        return None
    return versions[0]


async def submit_control_plan(
    db: AsyncSession, cp: ControlPlan, user_id: uuid.UUID
) -> ControlPlan:
    """Submit a complete draft to review and keep its submitted snapshot."""
    if cp.status != "draft":
        raise ValueError("仅草稿控制计划可以送审。")
    source = await _validate_control_plan_release(db, cp)
    if source:
        cp.source_fmea_version_id = source.version_id
    cp.status = "review"
    cp.lock_version += 1
    cp.updated_by = user_id
    await create_cp_version(
        db, cp, "submit", "提交评审", user_id,
        source_fmea_version_id=cp.source_fmea_version_id, commit=False,
    )
    await create_audit_log(
        db, user_id, "SUBMIT", "control_plans", cp.cp_id,
        {"old_status": "draft", "new_status": "review"},
    )
    await db.commit()
    await db.refresh(cp, ["updated_at", "items"])
    return cp


async def revise_control_plan(db: AsyncSession, cp: ControlPlan, reason: str, user_id: uuid.UUID) -> ControlPlan:
    if cp.status != "approved":
        raise ValueError("仅已批准的控制计划可以开启修订。")
    base = await get_latest_approved_cp_version(db, cp)
    if base is None:
        raise ValueError("控制计划缺少批准快照，无法从正式版本开启修订。")
    if base.header_snapshot.get("product_line_code") not in (None, cp.product_line_code):
        raise ValueError("当前产品线与已批准版本不一致，无法开启修订。")
    await restore_control_plan_snapshot(db, cp, base, revising=True, user_id=user_id)
    cp.status = "draft"
    cp.version = base.major_no + 1
    # Keep the last approval and its PFMEA source available during the revision.
    cp.approved_by = cp.approved_by or base.created_by
    cp.approved_at = cp.approved_at or base.created_at
    cp.source_fmea_version_id = base.source_fmea_version_id
    cp.lock_version += 1
    cp.updated_by = user_id
    await create_cp_version(
        db, cp, "revision", reason, user_id,
        source_fmea_version_id=cp.source_fmea_version_id,
        revision_base_version_id=base.version_id, commit=False,
    )
    await create_audit_log(db, user_id, "REVISE", "control_plans", cp.cp_id, {
        "old_status": "approved", "new_status": "draft", "reason": reason,
        "base_version_id": str(base.version_id),
    })
    await db.commit()
    await db.refresh(cp, ["updated_at", "items"])
    return cp


async def return_control_plan(db: AsyncSession, cp: ControlPlan, reason: str, user_id: uuid.UUID) -> ControlPlan:
    if cp.status != "review":
        raise ValueError("仅待评审的控制计划可以退回。")
    cp.status = "draft"
    cp.lock_version += 1
    cp.updated_by = user_id
    await create_cp_version(
        db, cp, "return", reason, user_id,
        source_fmea_version_id=cp.source_fmea_version_id, commit=False,
    )
    await create_audit_log(db, user_id, "RETURN", "control_plans", cp.cp_id, {
        "old_status": "review", "new_status": "draft", "reason": reason,
    })
    await db.commit()
    await db.refresh(cp, ["updated_at", "items"])
    return cp


async def approve_control_plan(
    db: AsyncSession, cp: ControlPlan, user_id: uuid.UUID, scope=None,
) -> ControlPlan:
    """Approve a reviewed and complete control plan."""
    if scope is not None:
        from app.core.factory_scope import authorize_object
        from app.core.permissions import Module, PermissionLevel
        cp = await authorize_object(db, scope, ControlPlan, cp.cp_id, Module.PLANNING, PermissionLevel.APPROVE, lock=True)
        await db.refresh(cp, attribute_names=["items"])
    if cp.status != "review":
        raise ValueError("仅待评审的控制计划可以批准，请先送审。")
    source = await _validate_control_plan_release(db, cp, approving=True)
    if source:
        cp.source_fmea_version_id = source.version_id

    cp.status = "approved"
    cp.approved_by = user_id
    cp.approved_at = datetime.now(UTC)
    cp.updated_by = user_id
    cp.lock_version += 1

    # Create version snapshot on approve
    version = await create_cp_version(
        db, cp, "approve", "审批通过，版本发布", user_id,
        source_fmea_version_id=cp.source_fmea_version_id, commit=False,
    )
    cp.version = version.major_no

    await create_audit_log(
        db,
        user_id=user_id,
        action="APPROVE",
        target_type="control_plans",
        target_id=cp.cp_id,
        detail={"old_status": "review", "new_status": "approved"},
    )

    await db.commit()
    await db.refresh(cp, ["updated_at", "items"])
    return cp


class CharacteristicImportError(ValueError):
    """Safe API-facing failure, without disclosing source names."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


async def _import_tenant_boundary(db: AsyncSession, *, extra_tables=()) -> str:
    """No tenant table may resolve through public fallback (ADR-0012)."""
    from sqlalchemy import text
    from app.core.tenant_utils import current_tenant_schema

    schema = current_tenant_schema.get()
    actual = await db.scalar(text("SELECT current_schema()"))
    if schema is not None:
        if actual != schema:
            raise CharacteristicImportError("资源不存在", 404)
        for table in (
            "control_plans", "control_plan_items", "control_plan_versions",
            "fmea_documents", "fmea_versions", "users", "role_definitions",
            "role_permissions", "user_factories", "user_product_lines",
            "product_lines", "audit_logs",
        ) + tuple(extra_tables):
            namespace = await db.scalar(text(
                "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE c.oid=to_regclass(:table)"
            ), {"table": table})
            if namespace != schema:
                raise CharacteristicImportError("资源不存在", 404)
    return actual


async def _import_authority(db: AsyncSession, scope, *, write: bool, lock: bool):
    """Re-resolve authority; neither digest nor cached RequestScope grants access.

    UPDATE locks on user/role also exclude FK insertions into absent grant
    sets (first explicit factory grant replaces fallback-own semantics). Positive
    grant rows are SHARE locked against revocation, in deterministic key order.
    """
    from app.core.permissions import PermissionLevel
    from sqlalchemy.orm import lazyload
    from sqlalchemy.orm.attributes import set_committed_value
    from app.core.factory_scope import resolve_factory_scope, resolve_product_line_scope
    from app.models.user import User
    from app.models.role import RoleDefinition, RolePermission, UserProductLine
    from app.models.factory import UserFactory

    async def fresh(stmt, *, parent=False):
        if lock:
            stmt = stmt.with_for_update(read=not parent)
        return await db.execute(stmt.execution_options(populate_existing=True))

    user = (await fresh(select(User).options(lazyload(User.role_definition)).where(
        User.user_id == scope.user.user_id
    ), parent=True)).scalar_one_or_none()
    if user is None or not user.is_active:
        raise CharacteristicImportError("无导入权限", 403)
    role = (await fresh(select(RoleDefinition).where(RoleDefinition.id == user.role_id), parent=True)).scalar_one_or_none()
    if role is None or not role.is_active:
        raise CharacteristicImportError("无导入权限", 403)
    permissions = (await fresh(select(RolePermission).where(
        RolePermission.role_id == role.id,
        RolePermission.module.in_(["planning", "fmea", "group"]),
    ).order_by(RolePermission.module))).scalars().all()
    levels = {p.module: p.permission_level for p in permissions}
    required = PermissionLevel.EDIT if write else PermissionLevel.VIEW
    if levels.get("planning", 0) < required or levels.get("fmea", 0) < PermissionLevel.VIEW:
        raise CharacteristicImportError("需要计划编辑和 FMEA 查看权限" if write else "需要计划和 FMEA 查看权限", 403)
    factories = (await fresh(select(UserFactory).where(UserFactory.user_id == user.user_id)
                             .order_by(UserFactory.factory_id))).scalars().all()
    lines = (await fresh(select(UserProductLine).where(UserProductLine.user_id == user.user_id)
                         .order_by(UserProductLine.product_line_code))).scalars().all()
    set_committed_value(user, "role_definition", role)
    factory_scope = resolve_factory_scope(user, [r.factory_id for r in factories], levels.get("group", 0) >= 5)
    pl_scope = resolve_product_line_scope(user, [r.product_line_code for r in lines], factory_scope)
    return factory_scope, pl_scope


def _import_check_access(entity, scope, factory_scope, pl_scope):
    if (
        (scope.effective_factory_id is not None and entity.factory_id != scope.effective_factory_id)
        or (factory_scope.accessible_factory_ids is not None and entity.factory_id not in factory_scope.accessible_factory_ids)
        or (scope.factory_scope.accessible_factory_ids is not None and entity.factory_id not in scope.factory_scope.accessible_factory_ids)
        or pl_scope.mode == "NONE"
        or (pl_scope.mode == "EXPLICIT" and entity.product_line_code not in (pl_scope.codes or []))
        or scope.pl_scope.mode == "NONE"
        or (scope.pl_scope.mode == "EXPLICIT" and entity.product_line_code not in (scope.pl_scope.codes or []))
    ):
        raise CharacteristicImportError("资源不存在", 404)


async def _characteristic_import_context(db, cp_id, req, scope, *, lock=False):
    from app.models.fmea_version import FMEAVersion
    from app.services.version_service import lock_version_parents_in_order, verify_fmea_version

    tenant = await _import_tenant_boundary(db)
    factory_scope, pl_scope = await _import_authority(db, scope, write=lock, lock=False)
    if req.source_fmea_version_id is None or req.expected_lock_version is None:
        raise CharacteristicImportError("缺少预览上下文，请重新 preview / 预览后导入")
    cp = await db.scalar(select(ControlPlan).where(ControlPlan.cp_id == cp_id)
                         .execution_options(populate_existing=True))
    fmea = await db.scalar(select(FMEADocument).where(FMEADocument.fmea_id == req.fmea_id)
                           .execution_options(populate_existing=True))
    if cp is None or fmea is None:
        raise CharacteristicImportError("资源不存在", 404)
    if lock:
        # Existing scope-before-parent ordering and deterministic version locks.
        observed = (cp.factory_id, cp.product_line_code, fmea.factory_id, fmea.product_line_code)
        try:
            await lock_candidate_scopes(db, [(cp.factory_id, cp.product_line_code), (fmea.factory_id, fmea.product_line_code)])
            await lock_version_parents_in_order(db, [("control_plan", cp_id), ("fmea", req.fmea_id)])
        except ValueError as exc:
            raise CharacteristicImportError("资源范围已变化，请重新预览") from exc
        await db.refresh(cp)
        await db.refresh(fmea)
        if observed != (cp.factory_id, cp.product_line_code, fmea.factory_id, fmea.product_line_code):
            raise CharacteristicImportError("资源范围已变化，请重新预览")
        # Keep scope/parent/authority lock ordering and check for intervening revocation.
        factory_scope, pl_scope = await _import_authority(db, scope, write=True, lock=True)
    for entity in (cp, fmea):
        _import_check_access(entity, scope, factory_scope, pl_scope)
    if cp.factory_id != fmea.factory_id or cp.product_line_code != fmea.product_line_code:
        raise CharacteristicImportError("来源与目标范围不一致")
    if cp.status != "draft":
        raise CharacteristicImportError("仅草稿控制计划允许首次导入")
    if cp.lock_version != req.expected_lock_version:
        raise CharacteristicImportError("控制计划已变化，请重新预览")
    if cp.fmea_ref_id not in (None, fmea.fmea_id):
        raise CharacteristicImportError("source_conflict: 控制计划已关联其他来源")
    if cp.source_fmea_version_id is not None:
        accepted_source = await db.scalar(select(FMEAVersion).where(
            FMEAVersion.version_id == cp.source_fmea_version_id,
            FMEAVersion.fmea_id == fmea.fmea_id,
            FMEAVersion.factory_id == cp.factory_id,
        ))
        if accepted_source is None:
            raise CharacteristicImportError("source_conflict: 控制计划版本关联其他来源")
    if fmea.fmea_type != "PFMEA":
        raise CharacteristicImportError("仅允许 PFMEA 来源")
    version = await db.scalar(select(FMEAVersion).where(
        FMEAVersion.version_id == req.source_fmea_version_id,
        FMEAVersion.fmea_id == fmea.fmea_id,
        FMEAVersion.factory_id == fmea.factory_id,
    ))
    # Actual writer: approve publishes a major; snapshot is graph-only, not
    # a status wrapper. The current document may already be in rework.
    if (version is None or version.change_type != "approve" or version.major_no < 1
            or version.minor_no != 0 or not await verify_fmea_version(db, version.version_id)):
        raise CharacteristicImportError("来源必须为本 PFMEA 的真实批准快照，请重新预览")
    return cp, fmea, version, tenant


def _import_step_ids(req, graph):
    if req.step_ids is not None and req.step_nos is not None:
        raise CharacteristicImportError("step_ids 与 step_nos 不可同时指定")
    if req.step_nos is not None:
        ids = []
        for number in req.step_nos:
            matches = [str(n["id"]) for n in graph.get("nodes", [])
                       if n.get("type") == "ProcessStep" and n.get("process_number") == number]
            if len(matches) != 1:
                raise CharacteristicImportError("step_nos 必须唯一匹配工序，请按 ID 重新预览")
            ids.extend(matches)
    else:
        ids = req.step_ids or []
    if not ids:
        raise CharacteristicImportError("请选择工序后重新预览；空选择不代表全部")
    return tuple(sorted(set(ids)))


async def _build_characteristic_import_preview(db, cp, fmea, version, tenant, req):
    from dataclasses import asdict
    from app.services.cp_characteristic_mapping import candidate_key, derive_cp_items
    from app.services.fmea_characteristics import source_key
    from app.services.version_service import compute_snapshot_hash

    step_ids = _import_step_ids(req, version.snapshot)
    result = derive_cp_items(fmea_id=fmea.fmea_id, fmea_type=fmea.fmea_type,
                             graph=version.snapshot, step_ids=step_ids)
    if any(i.code == "invalid_step_selection" for i in result.issues):
        raise CharacteristicImportError("工序选择无效，请重新预览")
    existing = list((await db.scalars(select(ControlPlanItem).where(
        ControlPlanItem.cp_id == cp.cp_id
    ).order_by(ControlPlanItem.sort_order, ControlPlanItem.item_id)
        .execution_options(populate_existing=True))).all())
    by_source = {}
    for row in existing:
        if row.factory_id != cp.factory_id:
            raise CharacteristicImportError("控制计划行范围不一致")
        if row.source_characteristic_ref is not None:
            try:
                ref = CharacteristicSourceRef.model_validate(row.source_characteristic_ref)
            except ValueError as exc:
                raise CharacteristicImportError("旧来源需人工确认，不可首次导入覆盖") from exc
            if ref.fmea_id != fmea.fmea_id:
                raise CharacteristicImportError("source_conflict: 已有行关联其他来源")
            by_source.setdefault(source_key(ref), []).append(row)
        elif row.source_fmea_node_id is not None:
            raise CharacteristicImportError("旧自由文本来源需人工确认，请使用同步流程")
    issues = [asdict(i) for i in result.issues]
    items = []
    for mapped in result.items:
        ref = mapped.source_ref.model_copy(update={"accepted_source_version_id": version.version_id})
        matches = by_source.get(source_key(ref), [])
        if len(matches) > 1:
            issues.append({"code": "ambiguous_existing_rows", "node_id": ref.step_id,
                           "blocking": True, "message": "同源多个控制行，请人工确认；不覆盖或合并"})
        if len(matches) == 1:
            issues.append({"code": "existing_source_requires_sync", "node_id": ref.step_id,
                           "blocking": False, "message": "已有同源行原样保留，变更请使用同步流程"})
        action = "existing" if matches else "add"
        item_id = matches[0].item_id if len(matches) == 1 else None
        items.append({"candidate_key": candidate_key(action, ref, item_id), "action": action,
                      "item_id": str(item_id) if item_id else None,
                      "source_ref": ref.model_dump(mode="json"), "fields": mapped.fields})
    preview = {"source_fmea_version_id": str(version.version_id), "expected_lock_version": cp.lock_version,
               "mapping_version": 1, "items": items, "issues": issues}
    preview["preview_digest"] = compute_snapshot_hash({
        **preview, "tenant_schema": tenant, "cp_id": str(cp.cp_id), "cp_status": cp.status,
        "cp_factory_id": str(cp.factory_id), "cp_product_line": cp.product_line_code,
        "cp_fmea_ref_id": str(cp.fmea_ref_id) if cp.fmea_ref_id else None,
        "cp_source_version_id": str(cp.source_fmea_version_id) if cp.source_fmea_version_id else None,
        "source_snapshot_hash": version.sha256_hash, "step_ids": list(step_ids),
        # Bind actual row material too, even if a legacy writer omitted a lock bump.
        "existing_rows": [{"item_id": str(r.item_id), "source_ref": r.source_characteristic_ref,
                           "fields": {c.name: str(getattr(r, c.name)) if isinstance(getattr(r, c.name), uuid.UUID)
                                      else getattr(r, c.name) for c in ControlPlanItem.__table__.columns
                                      if c.name != "source_characteristic_ref"}} for r in existing],
    })
    return preview, existing


async def preview_import_from_fmea(db, cp_id, req, scope):
    """Read-only projection of an explicitly requested immutable approved snapshot."""
    with db.no_autoflush:
        context = await _characteristic_import_context(db, cp_id, req, scope)
        preview, _ = await _build_characteristic_import_preview(db, *context, req)
        return preview


async def import_from_fmea(
    db: AsyncSession, cp_id: uuid.UUID, req: ImportFromFMEARequest, user_id: uuid.UUID,
    *, scope=None,
) -> list["ControlPlanItemResponse"]:
    """Apply a fresh authorized full preview; never overwrite/delete existing rows.

    Stage the shared snapshot without committing; materialize the response before
    the sole commit. No post-commit business queries can lose tenant binding.
    """
    if scope is None or scope.user.user_id != user_id:
        raise CharacteristicImportError("需要当前请求授权上下文", 403)
    if not req.preview_digest or req.selected_candidate_keys is None:
        raise CharacteristicImportError("缺少预览上下文，请重新 preview / 预览后导入")
    if not req.selected_candidate_keys or len(set(req.selected_candidate_keys)) != len(req.selected_candidate_keys):
        raise CharacteristicImportError("请选择有效候选，空或重复选择不可导入")
    savepoint = await db.begin_nested()
    released = False
    try:
        context = await _characteristic_import_context(db, cp_id, req, scope, lock=True)
        cp, fmea, version, _ = context
        preview, existing = await _build_characteristic_import_preview(db, *context, req)
        if preview["preview_digest"] != req.preview_digest:
            raise CharacteristicImportError("预览已过期，请重新预览")
        candidates = {i["candidate_key"]: i for i in preview["items"]}
        if not set(req.selected_candidate_keys) <= candidates.keys():
            raise CharacteristicImportError("候选键不属于本次预览")
        if any(i["blocking"] for i in preview["issues"]):
            raise CharacteristicImportError("预览存在阻塞问题，请人工确认后重新预览")
        selected = set(req.selected_candidate_keys)
        by_id = {str(r.item_id): r for r in existing}
        accepted = []
        added = 0
        order = max((r.sort_order for r in existing), default=-1) + 1
        for candidate in preview["items"]:
            if candidate["candidate_key"] not in selected:
                continue
            if candidate["action"] == "existing":
                accepted.append(by_id[candidate["item_id"]])
                continue
            row = ControlPlanItem(
                item_id=uuid.uuid4(), cp_id=cp_id, factory_id=cp.factory_id,
                source_fmea_node_id=candidate["source_ref"]["step_id"],
                source_characteristic_ref=candidate["source_ref"], item_source="fmea",
                sort_order=order + added, **candidate["fields"],
            )
            db.add(row)
            accepted.append(row)
            added += 1
        if added:
            cp.fmea_ref_id = fmea.fmea_id
            cp.source_fmea_version_id = version.version_id
            cp.updated_by = user_id
            cp.lock_version += 1
            await create_audit_log(db, user_id, "IMPORT_FMEA", "control_plans", cp_id, {
                "fmea_id": str(fmea.fmea_id), "source_fmea_version_id": str(version.version_id),
                "preview_digest": preview["preview_digest"], "items_created": added,
                "selected_candidate_keys": req.selected_candidate_keys,
            })
            await db.flush()
            # Approval may already have been delivered before this CP existed.
            # Persist incomplete coverage now; never wait for another event.
            cp.sync_pending = not await _cp_has_handled_latest_approval(db, cp)
            await stage_cp_version(db, cp, "import", "PFMEA 特性首次导入", user_id,
                                    source_fmea_version_id=version.version_id)
        response = [ControlPlanItemResponse.model_validate(row) for row in accepted]
        await savepoint.commit()
        released = True
        await db.commit()
        return response
    except Exception:
        if released:
            await db.rollback()
        else:
            # Includes a nested transaction deactivated by failed flush.
            await savepoint.rollback()
        raise


async def check_stale_items(db: AsyncSession, cp_id: uuid.UUID, *, scope, source_fmea_version_id=None) -> list[dict]:
    """Use the exact approved-snapshot sync projection, including conflicts and protection."""
    from app.services.version_service import build_sync_preview
    preview = await build_sync_preview(db, cp_id, source_fmea_version_id, scope=scope)
    return [{**item, "status": "deleted" if item["action"] == "delete" else "modified"}
            for item in preview["items"]] + [
                {**i, "status": "conflict" if i["blocking"] else "modified",
                 "diff_fields": i.get("diff_fields", []), "issues": [i]}
                for i in preview["issues"] if i.get("item_id")]


async def _cp_has_handled_latest_approval(db, cp) -> bool:
    """Completion must cover the highest approval, not only a chosen historical source.

    Writers already hold scope and CP/FMEA parent locks. Verify ownership/hash
    and actual accepted coverage with the same conservative worker predicate.
    """
    from app.models.fmea_version import FMEAVersion

    versions = list((await db.scalars(select(FMEAVersion).where(
        FMEAVersion.fmea_id == cp.fmea_ref_id, FMEAVersion.factory_id == cp.factory_id,
        FMEAVersion.change_type == "approve", FMEAVersion.major_no >= 1,
        FMEAVersion.minor_no == 0).order_by(FMEAVersion.major_no.desc()).limit(2))).all())
    if not versions or (len(versions) > 1 and versions[0].major_no == versions[1].major_no):
        return False
    return await _cp_has_handled_approval(db, cp, versions[0].version_id)


async def _cp_has_handled_approval(db, cp, event_version_id) -> bool:
    """Acknowledge only a valid complete accepted baseline, never a guess.

    The document pointer alone is insufficient (partial imports can carry it).
    Unchanged rows may retain older per-row accepted versions.
    """
    from app.models.fmea_version import FMEAVersion
    from app.services.fmea_characteristics import source_key
    from app.services.version_service import verify_fmea_version, _mapped_snapshot

    source = await db.scalar(select(FMEADocument).where(FMEADocument.fmea_id == cp.fmea_ref_id)
                             .execution_options(populate_existing=True))
    if (source is None or source.fmea_type != 'PFMEA' or source.factory_id != cp.factory_id
            or source.product_line_code != cp.product_line_code):
        return False
    cache = {}

    async def approved(version_id):
        if version_id not in cache:
            version = await db.scalar(select(FMEAVersion).where(
                FMEAVersion.version_id == version_id, FMEAVersion.fmea_id == cp.fmea_ref_id,
                FMEAVersion.factory_id == cp.factory_id, FMEAVersion.change_type == 'approve',
                FMEAVersion.major_no >= 1, FMEAVersion.minor_no == 0)) if version_id else None
            cache[version_id] = version if version and await verify_fmea_version(db, version.version_id) else None
        return cache[version_id]

    event = await approved(event_version_id)
    accepted = await approved(cp.source_fmea_version_id)
    if event is None or accepted is None or accepted.major_no < event.major_no:
        return False
    projections = {}

    def projection(version):
        if version.version_id not in projections:
            mapped = _mapped_snapshot(cp.fmea_ref_id, version.snapshot)
            projections[version.version_id] = None if any(i.blocking for i in mapped.issues) else {
                source_key(item.source_ref): item for item in mapped.items}
        return projections[version.version_id]

    target = projection(accepted)
    if target is None:
        return False
    rows = list((await db.scalars(select(ControlPlanItem).where(ControlPlanItem.cp_id == cp.cp_id)
                                 .order_by(ControlPlanItem.item_id)
                                 .execution_options(populate_existing=True))).all())
    covered = set()
    for row in rows:
        try:
            ref = CharacteristicSourceRef.model_validate(row.source_characteristic_ref)
        except (ValueError, TypeError):
            return False
        key = source_key(ref)
        expected = target.get(key)
        baseline = await approved(ref.accepted_source_version_id)
        if (row.factory_id != cp.factory_id or ref.mapping_version != 1 or expected is None
                or ref.step_id != row.source_fmea_node_id
                or ref.work_element_id != expected.source_ref.work_element_id
                or baseline is None or baseline.major_no > accepted.major_no):
            return False
        base_items = projection(baseline)
        base = base_items.get(key) if base_items is not None else None
        # Match _sync_projection's unchanged-source completion semantics:
        # trusted accepted SOURCE material must match the completed document
        # baseline. Current local values may differ as a permitted nonblocking
        # override; neither explicit acknowledgment nor notification rewrites it.
        if (base is None or base.source_ref.work_element_id != ref.work_element_id
                or base.fields != expected.fields or base.controls != expected.controls):
            return False
        covered.add(key)
    return covered == set(target)


async def apply_cp_sync_pending(db: AsyncSession, outbox, user_id: uuid.UUID) -> int:
    """Notify genuinely unhandled approvals under the existing CP mutex.

    Scope locks precede CP parent locks, in deterministic order as import/sync
    writers. Refresh after waiting so late delivery cannot overwrite their clear.
    Only sync_pending and its actual false-to-true audit are written; the caller
    completes the outbox atomically in the same transaction.
    """
    from app.services.version_service import lock_version_parents_in_order

    query = select(ControlPlan.cp_id, ControlPlan.factory_id, ControlPlan.product_line_code).where(
        ControlPlan.fmea_ref_id == outbox.fmea_id).order_by(ControlPlan.cp_id)
    observed = list((await db.execute(query)).all())
    source_scope = (await db.execute(select(FMEADocument.factory_id, FMEADocument.product_line_code)
                                    .where(FMEADocument.fmea_id == outbox.fmea_id))).first()
    scopes = {(row.factory_id, row.product_line_code) for row in observed}
    if source_scope is not None:
        scopes.add((source_scope.factory_id, source_scope.product_line_code))
    if not scopes:
        return 0
    await lock_candidate_scopes(db, scopes)
    # A create may have committed while discovery waited on the scope mutex.
    candidates = list((await db.execute(query)).all())
    if any((row.factory_id, row.product_line_code) not in scopes for row in candidates):
        raise ValueError('CP candidate scope changed; retry approval notification')
    await lock_version_parents_in_order(db, [('control_plan', row.cp_id) for row in candidates])
    cps = list((await db.scalars(select(ControlPlan).where(
        ControlPlan.cp_id.in_([row.cp_id for row in candidates])).order_by(ControlPlan.cp_id)
        .execution_options(populate_existing=True))).all())
    identities = {row.cp_id: (row.factory_id, row.product_line_code) for row in candidates}
    if any(cp.fmea_ref_id != outbox.fmea_id or identities[cp.cp_id] != (cp.factory_id, cp.product_line_code) for cp in cps):
        raise ValueError('CP source or scope changed; retry approval notification')
    processed = 0
    for cp in cps:
        if cp.sync_pending or await _cp_has_handled_approval(db, cp, outbox.fmea_version_id):
            continue
        cp.sync_pending = True
        db.add(AuditLog(table_name='control_plans', record_id=cp.cp_id, action='UPDATE',
            changed_fields={'sync_pending': 'false->true',
                            'trigger_fmea_version_id': str(outbox.fmea_version_id)}, operated_by=user_id))
        processed += 1
    return processed


# ─── CSR Sync ───

async def sync_csr_to_control_plan(
    db: AsyncSession,
    plan_id: uuid.UUID,
    customer_ids: list[uuid.UUID],
    user_id: uuid.UUID,
    scope=None,
):
    from app.models.audit import AuditLog
    from app.models.control_plan import ControlPlan
    from app.models.customer_quality import Customer

    # 1. Query control plan
    plan = await get_control_plan(db, plan_id, for_update=True)
    if not plan:
        raise ValueError("控制计划不存在")
    if plan.status != "draft":
        raise ValueError("仅草稿控制计划可以同步客户要求。")

    # 2. Query customer CSR
    result = await db.execute(select(Customer).where(Customer.customer_id.in_(customer_ids)))
    customers = result.scalars().all()

    if scope is not None:
        from app.core.factory_scope import authorize_object
        from app.core.permissions import Module
        plan = await authorize_object(db, scope, ControlPlan, plan_id, Module.PLANNING, lock=True)
        customers = []
        for customer_id in sorted(set(customer_ids)):
            customers.append(await authorize_object(db, scope, Customer, customer_id, Module.CUSTOMER_QUALITY, lock=True))

    # 3. Build CSR map keyed by (source_customer_id, title)
    new_csr_map: dict[tuple, dict] = {}
    for customer in customers:
        if customer.csr_list:
            for item in customer.csr_list:
                key = (str(customer.customer_id), item.get("title", ""))
                new_csr_map[key] = {
                    "title": item.get("title", ""),
                    "description": item.get("description", ""),
                    "source_customer_id": str(customer.customer_id),
                    "synced_at": datetime.now(UTC).isoformat(),
                    "source": "csr",
                }

    # 4. Preserve existing manual items
    existing = plan.customer_requirements or []
    manual_items = [item for item in existing if item.get("source") == "manual"]

    # 5. Merge: csr items replace, manual items preserved
    merged = list(new_csr_map.values()) + manual_items
    plan.customer_requirements = merged

    # AuditLog
    audit = AuditLog(
        table_name="control_plans",
        record_id=plan_id,
        action="SYNC_CSR",
        changed_fields={"customer_ids": [str(cid) for cid in customer_ids], "csr_count": len(new_csr_map)},
        operated_by=user_id,
    )
    db.add(audit)

    await db.commit()
    return plan
