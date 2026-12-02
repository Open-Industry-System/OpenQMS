import asyncio
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_tenant_aware_session
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.schemas.control_plan import ControlPlanCreate, ControlPlanItemCreate, ControlPlanUpdate, ImportFromFMEARequest
from app.services.control_plan_measurement_service import (
    MEASUREMENT_LINK_FIELDS,
    check_measurement_links,
    measure_plan_evidence,
)
from app.services.cp_validation.engine import CPValidationEngine
from app.services.cp_validation.rule_engine import rule_r001_control_method, rule_r002_reaction_plan
from app.services.product_line_service import lock_candidate_scopes, validate_product_line
from app.services.version_service import create_cp_version, get_latest_approved_cp_version, restore_control_plan_snapshot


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
    factory_id: uuid.UUID | None = None, allowed_product_lines: list[str] | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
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
    if factory_id:
        query = query.where(ControlPlan.factory_id == factory_id)
        count_query = count_query.where(ControlPlan.factory_id == factory_id)
    if allowed_factory_ids is not None:
        query = query.where(ControlPlan.factory_id.in_(allowed_factory_ids))
        count_query = count_query.where(ControlPlan.factory_id.in_(allowed_factory_ids))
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
) -> ControlPlan:
    """Update control plan fields while the plan is a draft."""
    lock_version = data.lock_version
    confirmed_latest_lock_version = data.confirmed_latest_lock_version

    requested_product_line = data.product_line_code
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
    fresh = result.scalar_one()
    if fresh.status != "draft":
        raise ValueError("仅草稿控制计划可以编辑。")
    if (
        requested_product_line is not None
        and fresh.product_line_code != observed_product_line
    ):
        raise ValueError("product_line_changed_again")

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
                    old.source_fmea_node_id = item_data.source_fmea_node_id
                    old.gauge_id = links["gauge_id"]
                    old.spc_chart_id = links["spc_chart_id"]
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

    await db.commit()
    await db.refresh(cp, ["updated_at", "items"])

    # Trigger background validation only when fields actually changed
    if changed_fields:
        asyncio.create_task(
            _run_validation_background(cp.cp_id, user_id, trigger="auto_on_save")
        )

    return cp


async def delete_control_plan(
    db: AsyncSession, cp: ControlPlan, user_id: uuid.UUID
) -> None:
    """Delete a control plan and log the action."""
    observed_product_line = cp.product_line_code
    await lock_candidate_scopes(
        db, [(cp.factory_id, observed_product_line)]
    )
    fresh = await db.scalar(
        select(ControlPlan)
        .where(ControlPlan.cp_id == cp.cp_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if fresh is None:
        raise ValueError("Control plan not found")
    if (
        fresh.factory_id != cp.factory_id
        or fresh.product_line_code != observed_product_line
    ):
        raise ValueError("product_line_changed_again")
    if await get_latest_approved_cp_version(db, fresh):
        raise ValueError("已发布的控制计划保留历史，不可删除。")

    cp_id = fresh.cp_id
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
    if source is None:
        raise ValueError("请选择本工厂及产品线适用的已批准 PFMEA 版本。")

    graph = source.snapshot
    nodes = {node["id"]: node for node in graph.get("nodes", []) if "id" in node}
    for edge in graph.get("edges", []):
        step = nodes.get(edge.get("source"), {})
        function = nodes.get(edge.get("target"), {})
        if step.get("type") != "ProcessStep" or function.get("type") != "ProcessStepFunction":
            continue
        for feature in function.get("characteristics") or [function]:
            classification = (feature.get("classification") or "").upper()
            if classification not in {"SC", "CC"}:
                continue
            if not any(
                item.step_no == step.get("process_number")
                and item.source_fmea_node_id == step["id"]
                and item.product_characteristic == feature.get("name")
                and (item.special_class or "").upper() == classification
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
            FMEADocument.fmea_type == "PFMEA",
            FMEADocument.factory_id == cp.factory_id,
            FMEADocument.product_line_code == cp.product_line_code,
        )
    )
    if version_id is not None:
        query = query.where(FMEAVersion.version_id == version_id)
    return await db.scalar(query.order_by(FMEAVersion.major_no.desc(), FMEAVersion.minor_no.desc()).limit(1))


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
    await restore_control_plan_snapshot(db, cp, base, revising=True)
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
    db: AsyncSession, cp: ControlPlan, user_id: uuid.UUID
) -> ControlPlan:
    """Approve a reviewed and complete control plan."""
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


async def import_from_fmea(
    db: AsyncSession, cp_id: uuid.UUID, req: ImportFromFMEARequest, user_id: uuid.UUID
) -> list[ControlPlanItem]:
    """Import PFMEA process step topology into control plan items.

    Traverses the PFMEA graph to map:
      ProcessStep                  → step_no, process_name
      ProcessWorkElement           → equipment
      ProcessStepFunction          → product_characteristic, specification_tolerance, special_class
      ProcessWorkElementFunction   → process_characteristic
    """
    # Validate control plan exists and is editable
    cp = await get_control_plan(db, cp_id, for_update=True)
    if cp is None:
        raise ValueError("Control plan not found.")
    if cp.status != "draft":
        raise ValueError("仅草稿控制计划可以导入。")

    # Validate FMEA exists and is PFMEA
    fmea = await db.get(FMEADocument, req.fmea_id)
    if fmea is None:
        raise ValueError("FMEA document not found.")
    source = await get_approved_pfmea_version(db, cp, req.fmea_id)
    if source is None:
        raise ValueError("请选择本工厂及产品线适用的已批准 PFMEA 版本。")

    graph = source.snapshot
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])

    # Filter ProcessStep nodes
    step_nodes = [n for n in nodes if n.get("type") == "ProcessStep"]

    # If step_nos provided, further filter
    if req.step_nos is not None:
        step_nodes = [
            n for n in step_nodes if n.get("process_number") in req.step_nos
        ]

    # Build edge maps: source -> [targets], target -> [sources]
    edge_map: dict[str, list[str]] = {}
    for e in edges:
        src = e.get("source")
        tgt = e.get("target")
        if src is not None:
            edge_map.setdefault(src, []).append(tgt)

    node_map = {n.get("id"): n for n in nodes if n.get("id") is not None}

    def _children(parent_id: str, node_type: str) -> list[dict]:
        """Find direct children of given type via edges."""
        return [
            node_map[t]
            for t in edge_map.get(parent_id, [])
            if node_map.get(t, {}).get("type") == node_type
        ]

    created_items: list[ControlPlanItem] = []
    sort_idx = 0

    if not step_nodes:
        raise ValueError("未找到指定的 PFMEA 工序。")
    for step in step_nodes:
        step_id = step.get("id")
        step_no = step.get("process_number") or ""
        process_name = step.get("name") or ""

        # Structural: process work elements (4M) → equipment
        work_elements = _children(step_id, "ProcessWorkElement")

        # Functional: product characteristic functions
        step_functions = _children(step_id, "ProcessStepFunction")
        if not (step_functions or work_elements):
            raise ValueError(f"PFMEA 工序 {step_no} 没有可导入的特性。")

        # For each work element, find its process characteristic functions
        we_func_map: dict[str, list[dict]] = {}
        for we in work_elements:
            we_funcs = _children(we.get("id"), "ProcessWorkElementFunction")
            if we_funcs:
                we_func_map[we.get("id")] = we_funcs

        # Build CP items by pairing product + process characteristics
        if step_functions:
            for sf in step_functions:
                sf_id = sf.get("id")
                # Find WEFs linked to this step function via FUNCTION_MAPPED_TO
                mapped_wef_ids = set(edge_map.get(sf_id, []))

                # Match WEFs against work elements
                matched_we = None
                matched_wf = None
                for we in work_elements:
                    for wf in we_func_map.get(we.get("id"), []):
                        if wf.get("id") in mapped_wef_ids or matched_wf is None:
                            matched_we = we
                            matched_wf = wf
                            if wf.get("id") in mapped_wef_ids:
                                break
                    if matched_wf and matched_wf.get("id") in mapped_wef_ids:
                        break

                item = ControlPlanItem(
                    item_id=uuid.uuid4(),
                    cp_id=cp_id,
                    factory_id=cp.factory_id,
                    step_no=step_no,
                    process_name=process_name,
                    equipment=matched_we.get("name") if matched_we else None,
                    product_characteristic=sf.get("name") or "",
                    specification_tolerance=sf.get("specification") or "",
                    special_class=sf.get("classification") or "",
                    process_characteristic=matched_wf.get("name") if matched_wf else None,
                    source_fmea_node_id=step_id,
                    sort_order=sort_idx,
                )
                db.add(item)
                created_items.append(item)
                sort_idx += 1
        else:
            # No step functions — create items from work element functions
            for we in work_elements:
                we_funcs = we_func_map.get(we.get("id"), [])
                if we_funcs:
                    for wf in we_funcs:
                        item = ControlPlanItem(
                            item_id=uuid.uuid4(),
                            cp_id=cp_id,
                            factory_id=cp.factory_id,
                            step_no=step_no,
                            process_name=process_name,
                            equipment=we.get("name") or "",
                            process_characteristic=wf.get("name") or "",
                            source_fmea_node_id=step_id,
                            sort_order=sort_idx,
                        )
                        db.add(item)
                        created_items.append(item)
                        sort_idx += 1
                else:
                    item = ControlPlanItem(
                        item_id=uuid.uuid4(),
                        cp_id=cp_id,
                        factory_id=cp.factory_id,
                        step_no=step_no,
                        process_name=process_name,
                        equipment=we.get("name") or "",
                        source_fmea_node_id=step_id,
                        sort_order=sort_idx,
                    )
                    db.add(item)
                    created_items.append(item)
                    sort_idx += 1
    # Link control plan to FMEA
    cp.fmea_ref_id = req.fmea_id
    cp.source_fmea_version_id = source.version_id
    cp.updated_by = user_id

    await create_audit_log(
        db,
        user_id=user_id,
        action="IMPORT_FMEA",
        target_type="control_plans",
        target_id=cp_id,
        detail={
            "fmea_id": str(req.fmea_id),
            "source_fmea_version_id": str(source.version_id),
            "fmea_document_no": fmea.document_no,
            "items_created": len(created_items),
        },
    )

    await db.commit()
    for item in created_items:
        await db.refresh(item)
    return created_items


async def check_stale_items(
    db: AsyncSession, cp_id: uuid.UUID
) -> list[dict]:
    """Check for stale control plan items by comparing against linked FMEA graph.

    Compares process_name, step_no, and all functional/structural fields
    (product_characteristic, process_characteristic, specification_tolerance,
    special_class, equipment) derived from graph topology.
    """
    cp_result = await db.execute(
        select(ControlPlan).where(ControlPlan.cp_id == cp_id)
    )
    cp = cp_result.scalar_one_or_none()
    if cp is None:
        raise ValueError("Control plan not found.")

    if cp.fmea_ref_id is None:
        return []

    fmea_result = await db.execute(
        select(FMEADocument).where(FMEADocument.fmea_id == cp.fmea_ref_id)
    )
    fmea = fmea_result.scalar_one_or_none()
    if fmea is None:
        return []

    graph = fmea.graph_data or {"nodes": [], "edges": []}
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    node_map = {n.get("id"): n for n in nodes if n.get("id") is not None}

    edge_map: dict[str, list[str]] = {}
    for e in edges:
        src = e.get("source")
        if src is not None:
            edge_map.setdefault(src, []).append(e.get("target"))

    items_result = await db.execute(
        select(ControlPlanItem).where(ControlPlanItem.cp_id == cp_id)
    )
    items = list(items_result.scalars().all())

    def _children(parent_id: str, node_type: str) -> list[dict]:
        return [
            node_map[t]
            for t in edge_map.get(parent_id, [])
            if node_map.get(t, {}).get("type") == node_type
        ]

    stale_items: list[dict] = []

    for item in items:
        if not item.source_fmea_node_id:
            continue

        node = node_map.get(item.source_fmea_node_id)
        if node is None:
            stale_items.append({
                "item_id": str(item.item_id),
                "step_no": item.step_no,
                "status": "deleted",
                "diff_fields": ["node_missing"],
            })
            continue

        diff_fields: list[str] = []

        # Check structural fields
        if (node.get("name") or "") != (item.process_name or ""):
            diff_fields.append("process_name")
        if (node.get("process_number") or "") != (item.step_no or ""):
            diff_fields.append("step_no")

        # Check derived product characteristic fields from ProcessStepFunction
        step_funcs = _children(item.source_fmea_node_id, "ProcessStepFunction")
        if step_funcs:
            # Match by product_characteristic name
            for sf in step_funcs:
                if sf.get("name") == item.product_characteristic:
                    if (sf.get("specification") or "") != (item.specification_tolerance or ""):
                        diff_fields.append("specification_tolerance")
                    if (sf.get("classification") or "") != (item.special_class or ""):
                        diff_fields.append("special_class")
                    break

        # Check equipment from ProcessWorkElement
        work_elements = _children(item.source_fmea_node_id, "ProcessWorkElement")
        if item.equipment and work_elements:
            if not any(we.get("name") == item.equipment for we in work_elements):
                diff_fields.append("equipment")

        # Check process characteristic from ProcessWorkElementFunction
        for we in work_elements:
            we_funcs = _children(we.get("id"), "ProcessWorkElementFunction")
            if item.process_characteristic and we_funcs:
                if not any(wf.get("name") == item.process_characteristic for wf in we_funcs):
                    diff_fields.append("process_characteristic")
                    break

        if diff_fields:
            stale_items.append({
                "item_id": str(item.item_id),
                "step_no": item.step_no,
                "status": "modified",
                "diff_fields": diff_fields,
            })

    return stale_items


async def apply_cp_sync_pending(db: AsyncSession, outbox, user_id: uuid.UUID) -> int:
    """Idempotently mark linked CPs sync_pending + audit each flip.

    Only flips CPs currently sync_pending=False; already-pending CPs are skipped
    (no duplicate audit), giving idempotency per (outbox_id, cp_id). Does NOT
    commit — the worker commits atomically with the outbox status."""
    from app.models.audit import AuditLog
    result = await db.execute(
        select(ControlPlan).where(
            ControlPlan.fmea_ref_id == outbox.fmea_id,
            ControlPlan.sync_pending == False,  # noqa: E712
        )
    )
    cps = list(result.scalars().all())
    for cp in cps:
        cp.sync_pending = True
        db.add(AuditLog(
            table_name="control_plans",
            record_id=cp.cp_id,
            action="UPDATE",
            changed_fields={
                "sync_pending": "false->true",
                "trigger_fmea_version_id": str(outbox.fmea_version_id),
            },
            operated_by=user_id,
        ))
    return len(cps)


# ─── CSR Sync ───

async def sync_csr_to_control_plan(
    db: AsyncSession,
    plan_id: uuid.UUID,
    customer_ids: list[uuid.UUID],
    user_id: uuid.UUID,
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
