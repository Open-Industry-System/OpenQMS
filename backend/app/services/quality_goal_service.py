import uuid
from datetime import UTC, date, datetime

import re
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Integer, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.product_line import ProductLine
from app.models.quality_goal import QualityGoal
from app.models.user import User
from app.schemas.quality_goal import QualityGoalRevisionRequest


IQC_METRIC = "iqc.first_pass_batches"
CUSTOMER_PPM = "customer_quality.zero_km_ppm"
METRIC_KEYS = {"iqc_first_decision_batch_pass_rate": IQC_METRIC, "zero_km_ppm": CUSTOMER_PPM,
               IQC_METRIC: IQC_METRIC, CUSTOMER_PPM: CUSTOMER_PPM}


async def _generate_doc_no(db: AsyncSession) -> str:
    prefix = f"QG-{datetime.now(UTC).year}-"
    last = await db.scalar(select(func.max(cast(func.substr(QualityGoal.doc_no, len(prefix) + 1), Integer)))
                           .where(QualityGoal.doc_no.op("~")(f"^{prefix}[0-9]+$")))
    return f"{prefix}{(last or 0) + 1:03d}"


async def _validate_hierarchy(db: AsyncSession, parent_id: uuid.UUID | None, level: int,
                              factory_id: uuid.UUID | None, product_line: str | None) -> None:
    if level == 1 and parent_id is not None:
        raise ValueError("company-level goal must not have a parent")
    if level > 1 and parent_id is None:
        raise ValueError(f"level {level} goal must have a parent")
    if level == 1 and product_line is not None:
        raise ValueError("公司级质量目标不能指定单一产品线")
    if level > 1:
        line = await db.get(ProductLine, product_line) if product_line else None
        if not line or line.factory_id != factory_id:
            raise ValueError("质量目标产品线不在当前工厂范围")
    if parent_id is not None:
        parent = await db.get(QualityGoal, parent_id)
        if parent is None:
            raise ValueError("parent goal not found")
        if parent.level != level - 1:
            raise ValueError(f"parent must be level {level - 1}, got level {parent.level}")
        if parent.factory_id != factory_id or (level == 3 and parent.product_line_code != product_line):
            raise ValueError("上级目标不在同一工厂或产品线")


def _record_event(goal: QualityGoal, event: str, actor_id: uuid.UUID, *, version: int | None = None, **details) -> None:
    context = goal.goal_data or {}
    entry = {"event": event, "actor_id": str(actor_id), "occurred_at": datetime.now(UTC).isoformat(),
             "version": goal.version if version is None else version, **details}
    goal.goal_data = context | {"history": [*(context.get("history") or []), entry]}


def _snapshot(goal: QualityGoal) -> dict:
    return {
        "target_value": goal.target_value, "unit": goal.unit, "name": goal.name, "period": goal.period,
        "owner_id": str(goal.owner_id), "definition": goal.definition, "actual_value": goal.actual_value,
        "data_source_formula": goal.data_source_formula,
    }


def _validate_definition(definition: dict, target: str, unit: str) -> None:
    metric = METRIC_KEYS.get(str(definition.get("metric_key", "")))
    for key, label in (("numerator", "分子"), ("denominator", "分母"), ("attribution_rule", "归期")):
        if not isinstance(definition.get(key), str) or not definition[key].strip():
            raise ValueError(f"计算口径缺少{label}")
    if metric == IQC_METRIC and (not all(word in definition["numerator"] for word in ("合格", "批", "判定"))
                                 or not all(word in definition["denominator"] for word in ("批", "判定"))):
        raise ValueError("来料首判按正式判定批次统计，分子和分母须与此口径一致")
    if (metric == IQC_METRIC and unit != "%") or (metric == CUSTOMER_PPM and unit.upper() != "PPM"):
        raise ValueError("单位与计算口径不一致")
    threshold, operator = parse_target(target)
    if threshold is None or threshold < 0 or (unit == "%" and threshold > 100):
        raise ValueError("目标值超出单位允许范围")
    direction = definition.get("direction")
    if direction not in {"at_least", "at_most"} or (operator == "at_most") != (direction == "at_most"):
        raise ValueError("目标值比较方向与计算口径不一致")
    try:
        ZoneInfo(definition["timezone"])
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError("计算口径缺少有效统计时区") from None


def parse_target(value: str | None) -> tuple[Decimal | None, str]:
    if not value:
        return None, "at_least"
    match = re.fullmatch(r"\s*(≤|<=|≥|>=)?\s*(-?\d+(?:\.\d+)?)\s*(%|ppm)?\s*", value, re.IGNORECASE)
    if not match:
        return None, "at_least"
    try:
        return Decimal(match[2]), "at_most" if match[1] in {"≤", "<="} else "at_least"
    except InvalidOperation:
        return None, "at_least"


async def list_quality_goals(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    level: int | None = None,
    product_line_code: str | None = None,
    status: str | None = None,
    period: str | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_lines: list[str] | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    visible_statuses: tuple[str, ...] | None = None,
) -> tuple[list[QualityGoal], int]:
    query = select(QualityGoal)
    count_query = select(func.count()).select_from(QualityGoal)

    if level is not None:
        query = query.where(QualityGoal.level == level)
        count_query = count_query.where(QualityGoal.level == level)
    if product_line_code:
        query = query.where(QualityGoal.product_line_code == product_line_code)
        count_query = count_query.where(QualityGoal.product_line_code == product_line_code)
    if status:
        query = query.where(QualityGoal.status == status)
        count_query = count_query.where(QualityGoal.status == status)
    if period:
        query = query.where(QualityGoal.period == period)
        count_query = count_query.where(QualityGoal.period == period)
    conditions = _goal_visibility_conditions(factory_id, allowed_factory_ids, allowed_product_lines, visible_statuses,
                                             include_company=level == 1)
    query = query.where(*conditions)
    count_query = count_query.where(*conditions)

    query = query.order_by(QualityGoal.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = result.scalars().all()

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    return list(items), total


async def get_quality_goal(db: AsyncSession, goal_id: uuid.UUID) -> QualityGoal | None:
    return await db.get(QualityGoal, goal_id)


async def lock_goal(db: AsyncSession, goal: QualityGoal) -> QualityGoal:
    current = await db.get(QualityGoal, goal.goal_id, with_for_update=True, populate_existing=True)
    if current is None:
        raise ValueError("质量目标已删除")
    return current


async def create_quality_goal(
    db: AsyncSession,
    parent_id: uuid.UUID | None,
    level: int,
    product_line: str | None,
    name: str,
    target_value: str,
    unit: str,
    period: str,
    owner_id: uuid.UUID,
    description: str | None,
    user_id: uuid.UUID,
    factory_id: uuid.UUID | None = None,
    definition: dict | None = None,
    process_code: str | None = None,
) -> QualityGoal:
    await _validate_hierarchy(db, parent_id, level, factory_id, product_line)
    owner = await db.get(User, owner_id)
    if not owner or not owner.is_active:
        raise ValueError("质量目标责任人须为启用账号")
    metadata = {key: value for key, value in {"definition": definition, "process_code": process_code}.items() if value is not None}

    goal = QualityGoal(
        goal_id=uuid.uuid4(),
        parent_id=parent_id,
        level=level,
        product_line_code=product_line,
        name=name,
        target_value=target_value,
        unit=unit,
        period=period,
        owner_id=owner_id,
        description=description,
        status="draft",
        factory_id=factory_id,
        goal_data=metadata or None,
        data_source_formula=METRIC_KEYS.get(str((definition or {}).get("metric_key", ""))),
    )
    for attempt in range(4):
        goal.doc_no = await _generate_doc_no(db)
        try:
            async with db.begin_nested():
                db.add(goal)
                await db.flush()
            break
        except IntegrityError as exc:
            if "doc_no" not in str(exc.orig) or attempt == 3:
                raise ValueError("质量目标无法保存") from exc

    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="CREATE",
        changed_fields={
            "doc_no": goal.doc_no,
            "name": name,
            "level": level,
            "target_value": target_value,
            "status": "draft",
        },
        operated_by=user_id,
        factory_id=factory_id,
    )
    db.add(audit_log)

    await db.commit()
    await db.refresh(goal)
    return goal


async def update_quality_goal(
    db: AsyncSession,
    goal: QualityGoal,
    name: str | None,
    target_value: str | None,
    actual_value: str | None,
    unit: str | None,
    period: str | None,
    owner_id: uuid.UUID | None,
    description: str | None,
    user_id: uuid.UUID,
    *,
    settings: dict | None = None,
) -> QualityGoal:
    goal = await lock_goal(db, goal)
    if goal.status != "draft":
        raise ValueError("only draft goals can be edited")
    if actual_value is not None and goal.status != "active":
        raise ValueError("actual_value can only be updated on active goals")

    changed = {}
    settings = settings or {}
    if "parent_id" in settings:
        parent_id = settings["parent_id"]
        await _validate_hierarchy(db, parent_id, goal.level, goal.factory_id, goal.product_line_code)
        if parent_id != goal.parent_id:
            changed["parent_id"] = {"before": str(goal.parent_id) if goal.parent_id else None,
                                    "after": str(parent_id) if parent_id else None}
            goal.parent_id = parent_id
    if "definition" in settings or "process_code" in settings:
        metadata = {key: value for key, value in settings.items() if key in {"definition", "process_code"}}
        goal.goal_data = (goal.goal_data or {}) | metadata
        changed.update(metadata)
        if goal.definition:
            goal.data_source_formula = METRIC_KEYS.get(str(goal.definition.get("metric_key", "")))
    if name is not None and name != goal.name:
        changed["name"] = {"before": goal.name, "after": name}
        goal.name = name
    if target_value is not None and target_value != goal.target_value:
        changed["target_value"] = {"before": goal.target_value, "after": target_value}
        goal.target_value = target_value
    if actual_value is not None and actual_value != goal.actual_value:
        changed["actual_value"] = {"before": goal.actual_value, "after": actual_value}
        goal.actual_value = actual_value
    if unit is not None and unit != goal.unit:
        changed["unit"] = {"before": goal.unit, "after": unit}
        goal.unit = unit
    if period is not None and period != goal.period:
        changed["period"] = {"before": goal.period, "after": period}
        goal.period = period
    if owner_id is not None and owner_id != goal.owner_id:
        changed["owner_id"] = {"before": str(goal.owner_id), "after": str(owner_id)}
        goal.owner_id = owner_id
    if description is not None and description != goal.description:
        changed["description"] = {"before": goal.description, "after": description}
        goal.description = description

    if not changed:
        return goal

    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="UPDATE",
        changed_fields=changed,
        operated_by=user_id,
        factory_id=goal.factory_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to update quality goal: {e}")
    await db.refresh(goal)
    return goal


async def delete_quality_goal(db: AsyncSession, goal: QualityGoal, user_id: uuid.UUID) -> None:
    goal = await lock_goal(db, goal)
    if goal.status != "draft":
        raise ValueError("only draft goals can be deleted")

    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="DELETE",
        changed_fields={
            "doc_no": goal.doc_no,
            "name": goal.name,
            "status": goal.status,
        },
        operated_by=user_id,
    )
    db.add(audit_log)
    try:
        await db.delete(goal)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError("cannot delete goal with child goals")


async def submit_for_approval(db: AsyncSession, goal: QualityGoal, user_id: uuid.UUID) -> QualityGoal:
    goal = await lock_goal(db, goal)
    if goal.status != "draft":
        raise ValueError("only draft goals can be submitted for approval")

    if goal.definition is not None:
        _validate_definition(goal.definition, goal.target_value, goal.unit)
    events = (goal.goal_data or {}).get("history", [])
    # A legacy pending goal can be withdrawn or rejected without a recorded submit event.
    version = 1 + max(
        (entry["version"] for entry in events if entry["event"] in {"submitted", "withdrawn", "rejected"}),
        default=0,
    )
    goal.goal_data = (goal.goal_data or {}) | {"version": version}
    _record_event(goal, "submitted", user_id, snapshot=_snapshot(goal))
    goal.status = "pending"
    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="TRANSITION",
        changed_fields={"status": {"before": "draft", "after": "pending"}},
        operated_by=user_id,
        factory_id=goal.factory_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(goal)
    return goal


async def _lock_submission(
    db: AsyncSession, goal: QualityGoal, expected_version: int | None,
) -> QualityGoal:
    goal = await lock_goal(db, goal)
    if goal.status != "pending":
        raise ValueError("目标已不在待审批状态，请刷新")
    if expected_version is not None and expected_version != goal.version:
        raise ValueError("送审版本已更新，请刷新后再操作")
    return goal


async def withdraw_submission(
    db: AsyncSession, goal: QualityGoal, user_id: uuid.UUID, expected_version: int | None = None,
) -> QualityGoal:
    goal = await _lock_submission(db, goal, expected_version)
    if user_id != goal.owner_id:
        raise PermissionError("只有当前目标负责人可以撤回")

    goal.status = "draft"
    _record_event(goal, "withdrawn", user_id)
    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="TRANSITION",
        changed_fields={"status": {"before": "pending", "after": "draft"}},
        operated_by=user_id,
        factory_id=goal.factory_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(goal)
    return goal


async def approve_goal(db: AsyncSession, goal: QualityGoal, approver_id: uuid.UUID,
                       expected_version: int | None = None) -> QualityGoal:
    goal = await _lock_submission(db, goal, expected_version)

    now = datetime.now(UTC)
    goal.status = "active"
    goal.approved_by = approver_id
    goal.approved_at = now
    _record_event(goal, "approved", approver_id, snapshot=_snapshot(goal), effective_from=now.date().isoformat())
    _record_event(goal, "goal_approved", approver_id, recipient_id=str(goal.owner_id), link=f"/quality-goals?goal={goal.goal_id}")
    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="TRANSITION",
        changed_fields={
            "status": {"before": "pending", "after": "active"},
            "approved_by": str(approver_id),
            "approved_at": now.isoformat(),
            "version": goal.version,
        },
        operated_by=approver_id,
        factory_id=goal.factory_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(goal)
    return goal


async def reject_goal(
    db: AsyncSession, goal: QualityGoal, reject_reason: str, approver_id: uuid.UUID,
    expected_version: int | None = None,
) -> QualityGoal:
    goal = await _lock_submission(db, goal, expected_version)
    if not reject_reason or not reject_reason.strip():
        raise ValueError("reject reason is required")

    goal.status = "draft"
    goal.reject_reason = reject_reason
    _record_event(goal, "rejected", approver_id, reason=reject_reason)
    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="TRANSITION",
        changed_fields={
            "status": {"before": "pending", "after": "draft"},
            "reject_reason": reject_reason,
        },
        operated_by=approver_id,
        factory_id=goal.factory_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(goal)
    return goal


async def archive_goal(db: AsyncSession, goal: QualityGoal, user_id: uuid.UUID) -> QualityGoal:
    goal = await lock_goal(db, goal)
    if goal.status != "active":
        raise ValueError("only active goals can be archived")

    goal.status = "archived"
    _record_event(goal, "archived", user_id)
    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="TRANSITION",
        changed_fields={"status": {"before": "active", "after": "archived"}},
        operated_by=user_id,
        factory_id=goal.factory_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(goal)
    return goal


async def update_actual_value(
    db: AsyncSession, goal: QualityGoal, actual_value: str, user_id: uuid.UUID
) -> QualityGoal:
    goal = await lock_goal(db, goal)
    if goal.status != "active":
        raise ValueError("only active goals can have actual value updated")
    if goal.data_source_formula or goal.definition:
        raise ValueError("已定义统计口径的实绩须通过周期证据计算或复核更正")

    changed = {
        "actual_value": {"before": goal.actual_value, "after": actual_value}
    }
    goal.actual_value = actual_value

    audit_log = AuditLog(
        table_name="quality_goals",
        record_id=goal.goal_id,
        action="UPDATE",
        changed_fields=changed,
        operated_by=user_id,
    )
    db.add(audit_log)
    await db.commit()
    await db.refresh(goal)
    return goal


def goal_versions(goal: QualityGoal) -> list[dict]:
    versions = (goal.goal_data or {}).get("versions")
    if versions is not None:
        return versions
    effective_from = None
    if goal.definition and isinstance(goal.definition.get("year"), int):
        effective_from = date(goal.definition["year"], 1, 1).isoformat()
    return [_snapshot(goal) | {
        "version": goal.version, "status": goal.status, "effective_from": effective_from,
        "effective_to": None, "historic_actual_value": goal.actual_value,
        "approved_by": str(goal.approved_by) if goal.approved_by else None,
        "approved_at": goal.approved_at.isoformat() if goal.approved_at else None,
    }]


def definition_at(goal: QualityGoal, period_start: date) -> dict:
    versions = [entry for entry in goal_versions(goal) if entry["status"] in {"active", "archived"}
                and (not entry["effective_from"] or entry["effective_from"] <= period_start.isoformat())
                and (not entry["effective_to"] or entry["effective_to"] >= period_start.isoformat())]
    if not versions:
        raise ValueError("此期间没有已批准的目标版本")
    return max(versions, key=lambda entry: entry["version"])


async def propose_revision(
    db: AsyncSession, goal: QualityGoal, request: QualityGoalRevisionRequest, actor_id: uuid.UUID,
) -> dict:
    goal = await lock_goal(db, goal)
    versions = goal_versions(goal)
    if goal.status != "active" or goal.version != request.base_version:
        raise ValueError("须从当前批准的质量目标版本发起变更")
    if any(entry["status"] in {"draft", "pending"} for entry in versions):
        raise ValueError("此目标已有待处理的变更版本")
    if not request.change_reason.strip():
        raise ValueError("须填写变更原因")
    if request.effective_to and request.effective_to < request.effective_from:
        raise ValueError("变更有效日期无效")
    _validate_definition(request.definition, request.target_value, goal.unit)
    current = max(versions, key=lambda entry: entry["version"])
    effective_from = request.effective_from.isoformat()
    if current["effective_from"] and effective_from <= current["effective_from"]:
        raise ValueError("变更不能与已批准版本的统计期间重叠")
    revision = _snapshot(goal) | request.model_dump(mode="json") | {
        "version": current["version"] + 1, "status": "draft", "historic_actual_value": None,
        "data_source_formula": METRIC_KEYS.get(str(request.definition.get("metric_key", ""))),
    }
    goal.goal_data = (goal.goal_data or {}) | {"versions": [*versions, revision]}
    _record_event(goal, "revision_created", actor_id, version=revision["version"], snapshot=revision)
    db.add(AuditLog(table_name="quality_goals", record_id=goal.goal_id, action="UPDATE",
                    changed_fields={"revision_created": revision["version"]}, operated_by=actor_id, factory_id=goal.factory_id))
    await db.commit()
    return revision


async def decide_revision(
    db: AsyncSession, goal: QualityGoal, version: int, action: str, actor_id: uuid.UUID,
) -> dict:
    goal = await lock_goal(db, goal)
    versions = goal_versions(goal)
    revision = next((entry for entry in versions if entry["version"] == version), None)
    expected_status = "draft" if action == "submit" else "pending"
    if goal.status != "active" or not revision or revision["status"] != expected_status or revision.get("base_version") != goal.version:
        raise ValueError("该目标变更版本当前无法执行此操作")
    status = "pending" if action == "submit" else "active"
    updated = revision | {"status": status}
    if action == "approve":
        updated |= {"approved_by": str(actor_id), "approved_at": datetime.now(UTC).isoformat()}
        goal.target_value = updated["target_value"]
        goal.data_source_formula = updated["data_source_formula"]
        goal.goal_data = (goal.goal_data or {}) | {"definition": updated["definition"], "version": updated["version"]}
        if goal.level < 3:
            children = await db.scalars(select(QualityGoal).where(
                QualityGoal.factory_id == goal.factory_id, QualityGoal.parent_id == goal.goal_id,
                QualityGoal.status == "active",
            ).order_by(QualityGoal.goal_id).with_for_update())
            for child in children:
                _record_event(child, "parent_review_required", actor_id, source_goal_id=str(goal.goal_id), source_version=version)
    goal.goal_data = (goal.goal_data or {}) | {"versions": [updated if entry is revision else entry for entry in versions]}
    _record_event(goal, "revision_submitted" if action == "submit" else "revision_approved",
                  actor_id, version=version, snapshot=updated, effective_from=updated["effective_from"])
    db.add(AuditLog(table_name="quality_goals", record_id=goal.goal_id, action="TRANSITION",
                    changed_fields={"revision": version, "decision": action}, operated_by=actor_id, factory_id=goal.factory_id))
    await db.commit()
    return updated


def _goal_visibility_conditions(factory_id, allowed_factory_ids, allowed_product_lines, visible_statuses, *, include_company=False):
    conditions = []
    if factory_id is not None:
        conditions.append(QualityGoal.factory_id == factory_id)
    if allowed_factory_ids is not None:
        conditions.append(QualityGoal.factory_id.in_(allowed_factory_ids))
    if allowed_product_lines is not None:
        line_filter = QualityGoal.product_line_code.in_(allowed_product_lines)
        conditions.append(or_(line_filter, QualityGoal.level == 1) if allowed_product_lines and include_company else line_filter)
    if visible_statuses is not None:
        conditions.append(QualityGoal.status.in_(visible_statuses))
    return conditions


async def get_quality_goal_stats(
    db: AsyncSession,
    factory_id: uuid.UUID | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_lines: list[str] | None = None,
    visible_statuses: tuple[str, ...] | None = None,
) -> dict:
    conditions = _goal_visibility_conditions(factory_id, allowed_factory_ids, allowed_product_lines, visible_statuses)
    count_query = select(func.count()).select_from(QualityGoal).where(*conditions)
    total = await db.scalar(count_query) or 0
    pending = await db.scalar(count_query.where(QualityGoal.status == "pending")) or 0

    active_goals = (
        await db.scalars(select(QualityGoal).where(QualityGoal.status == "active", *conditions))
    ).all()
    active = len(active_goals)

    achieved = 0
    for g in active_goals:
        if not g.actual_value:
            continue
        tv = g.target_value.strip()
        av = g.actual_value.strip()
        try:
            if tv.startswith("≤") or tv.startswith("<="):
                threshold = float(tv.lstrip("≤<=").replace("%", ""))
                actual = float(av.replace("%", ""))
                if actual <= threshold:
                    achieved += 1
            elif tv.startswith("≥") or tv.startswith(">="):
                threshold = float(tv.lstrip("≥>=").replace("%", ""))
                actual = float(av.replace("%", ""))
                if actual >= threshold:
                    achieved += 1
            else:
                threshold = float(tv.replace("%", ""))
                actual = float(av.replace("%", ""))
                if actual <= threshold:
                    achieved += 1
        except (ValueError, TypeError):
            continue

    return {"total": total, "active": active, "pending": pending, "achieved": achieved}
