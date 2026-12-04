import uuid
from datetime import UTC, date, datetime

from pydantic import ValidationError
from sqlalchemy import Integer, cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.supplier import SupplierPPAPSubmission
from app.schemas.apqp import ReviewCondition
from app.services import apqp_evidence
from app.services.apqp_participants import active_participant

PHASE_NAMES = {
    1: "策划与定义",
    2: "产品设计与开发",
    3: "过程设计与开发",
    4: "产品与过程确认",
    5: "量产启动与反馈",
}

DELIVERABLE_CHECKS = {
    2: [{"field": "dfmea_id", "label": "DFMEA"}],
    3: [{"field": "pfmea_id", "label": "PFMEA"}, {"field": "control_plan_id", "label": "控制计划"}],
    4: [{"field": "ppap_submission_id", "label": "PPAP"}],
}

PROJECT_LINKS = {
    "dfmea_id": (FMEADocument, "DFMEA"), "pfmea_id": (FMEADocument, "PFMEA"),
    "control_plan_id": (ControlPlan, "控制计划"), "ppap_submission_id": (SupplierPPAPSubmission, "PPAP"),
}


async def _next_project_code(db: AsyncSession) -> str:
    year = datetime.now(UTC).year
    prefix = f"APQP-{year}-"
    last = await db.scalar(select(func.max(cast(func.substr(APQPProject.project_code, len(prefix) + 1), Integer)))
        .where(APQPProject.project_code.op("~")(f"^{prefix}[0-9]+$")))
    seq = (last or 0) + 1
    return f"{prefix}{seq:03d}"


def _append_gate_history(project: APQPProject, action: str, user_id: uuid.UUID, user_name: str, comments: str | None, **evidence):
    entry = {
        "phase": project.current_phase,
        "action": action,
        "user_id": str(user_id),
        "user_name": user_name,
        "comments": comments,
        "timestamp": datetime.now(UTC).isoformat(),
        **evidence,
    }
    if project.gate_history is None:
        project.gate_history = [entry]
    else:
        project.gate_history = project.gate_history + [entry]


def current_review(project: APQPProject) -> dict | None:
    return next((entry for entry in reversed(project.gate_history or [])
                 if entry.get("phase") == project.current_phase and entry.get("action") == "submit"), None)


def review_conditions(project: APQPProject) -> list[dict]:
    now = datetime.now(UTC)
    return [condition | {"status": "overdue"} if condition.get("status") == "open"
            and datetime.fromisoformat(condition["due_at"]) <= now else condition
            for condition in (project.plan_data or {}).get("review_conditions", [])]


def _scope_filters(factory_id, accessible_factory_ids, allowed_product_line_codes):
    filters = []
    if factory_id is not None:
        filters.append(APQPProject.factory_id == factory_id)
    if accessible_factory_ids is not None:
        filters.append(APQPProject.factory_id.in_(accessible_factory_ids))
    if allowed_product_line_codes is not None:
        filters.append(APQPProject.product_line_code.in_(allowed_product_line_codes))
    return filters


async def list_projects(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    project_status: str | None = None,
    current_phase: int | None = None,
    factory_id: uuid.UUID | None = None,
    *, accessible_factory_ids: list | None = None, allowed_product_line_codes: list | None = None,
) -> tuple[list[APQPProject], int]:
    query = select(APQPProject).options(
        selectinload(APQPProject.creator),
        selectinload(APQPProject.gate_approver),
        selectinload(APQPProject.dfmea),
        selectinload(APQPProject.pfmea),
        selectinload(APQPProject.control_plan),
        selectinload(APQPProject.ppap_submission),
    )
    count_query = select(func.count()).select_from(APQPProject)

    if project_status:
        query = query.where(APQPProject.project_status == project_status)
        count_query = count_query.where(APQPProject.project_status == project_status)
    if current_phase is not None:
        query = query.where(APQPProject.current_phase == current_phase)
        count_query = count_query.where(APQPProject.current_phase == current_phase)
    filters = _scope_filters(factory_id, accessible_factory_ids, allowed_product_line_codes)
    query, count_query = query.where(*filters), count_query.where(*filters)

    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(APQPProject.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = list(result.scalars().all())
    return items, total


async def get_project(db: AsyncSession, project_id: uuid.UUID, *, for_update: bool = False) -> APQPProject | None:
    statement = (
        select(APQPProject)
        .options(
            selectinload(APQPProject.creator),
            selectinload(APQPProject.gate_approver),
            selectinload(APQPProject.dfmea),
            selectinload(APQPProject.pfmea),
            selectinload(APQPProject.control_plan),
            selectinload(APQPProject.ppap_submission),
        )
        .where(APQPProject.project_id == project_id)
    )
    if for_update:
        statement = statement.with_for_update(of=APQPProject).execution_options(populate_existing=True)
    return await db.scalar(statement)


async def _validate_links(db: AsyncSession, product_line: str, factory_id: uuid.UUID, values: dict) -> None:
    for key, (model, label) in PROJECT_LINKS.items():
        if not values.get(key):
            continue
        source = await db.get(model, values[key])
        if not source:
            raise ValueError(f"{label} 记录不存在")
        if source.factory_id != factory_id:
            raise ValueError(f"关联的 {label} 工厂不一致")
        if source.product_line_code != product_line:
            raise ValueError(f"关联的 {label} 产品线不一致")


def plan_response_data(project: APQPProject) -> dict:
    data = project.plan_data or {}
    return {key: value for key, value in data.items() if key not in {"phase_evidence", "review_conditions"}} | {
        "stage_evidence": data.get("phase_evidence", {}).get(str(project.current_phase)),
        "review_conditions": review_conditions(project),
    }


async def _updated_plan_data(db: AsyncSession, current: dict | None, changes: dict, phase: int,
                            factory_id: uuid.UUID, product_line_code: str) -> dict | None:
    if not changes:
        return current
    updated = dict(current or {})
    owner = changes.get("project_owner_id")
    if owner:
        if not await active_participant(db, uuid.UUID(owner), factory_id, product_line_code):
            raise ValueError("项目负责人须为当前工厂和产品线的启用账号")
    if "stage_evidence" in changes:
        updated["phase_evidence"] = (updated.get("phase_evidence") or {}) | {str(phase): changes["stage_evidence"]}
    if "gate_zero" in changes and changes["gate_zero"] != updated.get("gate_zero"):
        gate = changes["gate_zero"] or {}
        if gate.get("status") not in (None, "pending", "not_applicable"):
            raise ValueError("Gate 0 正式决定须由授权评审操作登记")
        if any(field in gate for field in ("approved_by", "approved_at")):
            raise ValueError("Gate 0 草稿不能写入批准人或批准时间")
    if "change_review" in changes and changes["change_review"]:
        change = changes["change_review"]
        if any(not change.get(field) for field in ("reason", "date", "customer", "part_no", "factory_id", "process")):
            raise ValueError("变更须记录原因、时间、客户、零件、工厂及工序")
        if change.get("factory_id") != str(factory_id):
            raise ValueError("变更复评工厂不一致")
        changes = changes | {"change_review": change | {"status": "pending_review"}}
    return updated | {key: value for key, value in changes.items() if key != "stage_evidence"}


async def create_project(
    db: AsyncSession,
    *,
    project_name: str,
    product_name: str,
    product_line_code: str,
    user_id: uuid.UUID,
    customer_name: str | None = None,
    description: str | None = None,
    target_sop_date: date | None = None,
    team_members: list | None = None,
    dfmea_id: uuid.UUID | None = None,
    pfmea_id: uuid.UUID | None = None,
    control_plan_id: uuid.UUID | None = None,
    ppap_submission_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    plan_data: dict | None = None,
) -> APQPProject:
    line = await db.get(ProductLine, product_line_code)
    if not line or not line.is_active or (factory_id and line.factory_id != factory_id):
        raise ValueError("项目须使用本工厂启用的产品线")
    factory_id = line.factory_id
    links = {"dfmea_id": dfmea_id, "pfmea_id": pfmea_id, "control_plan_id": control_plan_id,
             "ppap_submission_id": ppap_submission_id}
    await _validate_links(db, product_line_code, factory_id, links)
    plan_data = await _updated_plan_data(db, None, plan_data or {}, 1, factory_id, product_line_code)

    for attempt in range(3):
        project_code = await _next_project_code(db)
        project = APQPProject(
            project_code=project_code,
            project_name=project_name,
            product_name=product_name,
            product_line_code=product_line_code,
            customer_name=customer_name,
            description=description,
            target_sop_date=target_sop_date,
            team_members=team_members,
            dfmea_id=dfmea_id,
            pfmea_id=pfmea_id,
            control_plan_id=control_plan_id,
            ppap_submission_id=ppap_submission_id,
            created_by=user_id,
            factory_id=factory_id,
            plan_data=plan_data,
        )
        try:
            async with db.begin_nested():
                db.add(project)
                await db.flush()
            break
        except IntegrityError as e:
            if "uq_apqp_projects_project_code" not in str(e.orig) and "project_code" not in str(e.orig):
                raise
            if attempt == 2:
                raise ValueError("项目编号生成冲突，请重试")
            continue

    db.add(AuditLog(
        table_name="apqp_projects",
        record_id=project.project_id,
        action="CREATE",
        changed_fields={"project_code": project.project_code, "project_name": project_name, "product_name": product_name},
        operated_by=user_id,
        factory_id=factory_id,
    ))
    await db.commit()
    return await get_project(db, project.project_id)


async def update_project(
    db: AsyncSession,
    project: APQPProject,
    *,
    user_id: uuid.UUID,
    plan_data: dict | None = None,
    **kwargs,
) -> APQPProject:
    project = await get_project(db, project.project_id, for_update=True)
    if not project or project.project_status != "active":
        raise ValueError("只能编辑进行中的项目")
    if "product_line_code" in kwargs and kwargs["product_line_code"] != project.product_line_code:
        raise ValueError("项目产品线不能通过编辑修改")
    await _validate_links(db, project.product_line_code, project.factory_id, kwargs)
    if project.phase_status == "pending_approval" and (kwargs or plan_data):
        raise ValueError("送审版本已冻结，请先退回再更新证据")
    sources = ("dfmea_id", "pfmea_id", "control_plan_id", "ppap_submission_id")
    if any(kwargs.get(field, getattr(project, field)) != getattr(project, field)
           and getattr(project, f"phase_{stage}_completed_at") for field, stage in zip(sources, (2, 3, 3, 4), strict=True)):
        if not (plan_data or {}).get("change_review"):
            raise ValueError("已批准的来源变更须登记影响范围并重新评审")
        # Preserve the effective association until the scoped change is reviewed.
        plan_data["change_review"] = plan_data["change_review"] | {"proposed_sources": {
            field: str(kwargs[field]) if kwargs[field] else None for field in sources if field in kwargs
        }}
        kwargs = {field: value for field, value in kwargs.items() if field not in sources}

    changed = {}
    updated_data = await _updated_plan_data(
        db, project.plan_data, plan_data or {}, project.current_phase, project.factory_id, project.product_line_code,
    )
    if updated_data != project.plan_data:
        changed["plan_data"] = {"before": project.plan_data, "after": updated_data}
        project.plan_data = updated_data
    field_map = {
        "project_name": "project_name",
        "product_name": "product_name",
        "product_line_code": "product_line_code",
        "customer_name": "customer_name",
        "description": "description",
        "target_sop_date": "target_sop_date",
        "team_members": "team_members",
        "dfmea_id": "dfmea_id",
        "pfmea_id": "pfmea_id",
        "control_plan_id": "control_plan_id",
        "ppap_submission_id": "ppap_submission_id",
    }
    for key, attr in field_map.items():
        if key in kwargs and getattr(project, attr) != kwargs[key]:
            val = kwargs[key]
            setattr(project, attr, val)
            if attr in ("target_sop_date", "dfmea_id", "pfmea_id", "control_plan_id", "ppap_submission_id") or attr == "team_members":
                changed[key] = str(val) if val is not None else None
            else:
                changed[key] = val

    if changed:
        db.add(AuditLog(
            table_name="apqp_projects",
            record_id=project.project_id,
            action="UPDATE",
            changed_fields=changed,
            operated_by=user_id,
            factory_id=project.factory_id,
        ))
    await db.commit()
    return await get_project(db, project.project_id)


async def get_stats(db: AsyncSession, factory_id: uuid.UUID | None = None, *,
                    accessible_factory_ids: list | None = None, allowed_product_line_codes: list | None = None) -> dict:
    today = date.today()

    base_filter = _scope_filters(factory_id, accessible_factory_ids, allowed_product_line_codes)

    total = (await db.execute(select(func.count()).select_from(APQPProject).where(*base_filter))).scalar() or 0
    active = (await db.execute(select(func.count()).where(APQPProject.project_status == "active", *base_filter))).scalar() or 0
    pending = (await db.execute(
        select(func.count()).where(
            APQPProject.phase_status == "pending_approval",
            APQPProject.project_status == "active",
            *base_filter,
        )
    )).scalar() or 0
    completed = (await db.execute(select(func.count()).where(APQPProject.project_status == "completed", *base_filter))).scalar() or 0
    cancelled = (await db.execute(select(func.count()).where(APQPProject.project_status == "cancelled", *base_filter))).scalar() or 0
    overdue = (await db.execute(
        select(func.count()).where(
            APQPProject.target_sop_date < today,
            APQPProject.project_status == "active",
            *base_filter,
        )
    )).scalar() or 0

    phase_rows = (await db.execute(
        select(APQPProject.current_phase, func.count())
        .where(APQPProject.project_status == "active", *base_filter)
        .group_by(APQPProject.current_phase)
    )).all()
    phase_dist = {row[0]: row[1] for row in phase_rows}

    return {
        "total_projects": total,
        "active_count": active,
        "pending_approval_count": pending,
        "completed_count": completed,
        "cancelled_count": cancelled,
        "overdue_count": overdue,
        "phase_distribution": phase_dist,
    }


async def transition_project(
    db: AsyncSession,
    project: APQPProject,
    action: str,
    user_id: uuid.UUID,
    user_name: str,
    comments: str | None = None,
    *, review_token: str | None = None, decision: str | None = None, conditions: list[dict] | None = None,
    condition_id: uuid.UUID | None = None, planning_admin: bool = False,
) -> APQPProject:
    project = await get_project(db, project.project_id, for_update=True)
    if not project or project.project_status != "active":
        raise ValueError("项目不在进行中，无法操作")
    comments = (comments or "").strip() or None
    if action in {"approve_gate", "reject_gate", "approve_gate_zero", "resolve_condition"} and not planning_admin:
        assigned = {str(member["user_id"]) for member in project.team_members or []
                    if member.get("user_id") and member.get("role") in {"quality_approver", "质量负责人", "阶段评审负责人"}}
        if assigned and str(user_id) not in assigned:
            raise PermissionError("当前账号不是项目指定的评审人")
    review = current_review(project)
    if review_token is not None and (not review or review_token.strip('"') != (review.get("review_id") or review.get("timestamp"))):
        raise ValueError("送审版本已变更，请刷新当前评审")
    if action in {"reject_gate", "cancel", "resolve_condition", "approve_gate_zero"} and not comments:
        raise ValueError("请填写本次操作的理由和依据")
    if decision is not None and action != "approve_gate":
        raise ValueError("带条件决定须通过指定阶段评审操作提交")

    if action == "submit_gate":
        if project.phase_status != "in_progress":
            raise ValueError("当前阶段不在进行中")
        frozen = await apqp_evidence.verify_stage(db, project)
        project.phase_status = "pending_approval"
        checklist = (project.plan_data or {}).get("checklist") or {}
        _append_gate_history(project, "submit", user_id, user_name, comments, review_id=str(uuid.uuid4()),
                             checklist_version=checklist.get("version"), **frozen)

    elif action == "approve_gate":
        if project.phase_status != "pending_approval":
            raise ValueError("当前阶段未提交审批")
        if decision == "conditional":
            await _record_conditions(db, project, conditions, user_id, user_name, comments)
        else:
            for check in DELIVERABLE_CHECKS.get(project.current_phase, ()) if not apqp_evidence.uses_structured_workflow(project) else ():
                if not getattr(project, check["field"]):
                    raise ValueError(f"阶段 {project.current_phase} 须关联 {check['label']} 后方可审批通过")
            if any(condition["phase"] == project.current_phase and condition["status"] != "closed"
                   for condition in review_conditions(project)):
                raise ValueError("本阶段仍有未复核关闭的条件，不能正式批准")
            if ((project.plan_data or {}).get("change_review") or {}).get("status") == "pending_review":
                raise ValueError("项目来源变更仍待范围复评")
            current = await apqp_evidence.verify_stage(db, project)
            if review and any(current[key] != review.get(key) for key in ("evidence_versions", "stage_evidence") if key in review):
                raise ValueError("送审后证据发生变化，请退回重新送审复核")
            _approve_gate(project, user_id, user_name, comments, review, current)

    elif action == "reject_gate":
        if project.phase_status != "pending_approval":
            raise ValueError("当前阶段未提交审批")
        project.phase_status = "in_progress"
        project.gate_comments = comments
        _append_gate_history(project, "reject", user_id, user_name, comments, **_review_evidence(review))

    elif action == "cancel":
        project.project_status = "cancelled"
        _append_gate_history(project, "cancel", user_id, user_name, comments)

    elif action == "approve_gate_zero":
        context = project.plan_data or {}
        gate = context.get("gate_zero") or {}
        if project.current_phase != 1 or project.phase_status != "in_progress" or not context.get("gate_zero_required"):
            raise ValueError("当前项目无需或已经结束 Gate 0 立项前评审")
        apqp_evidence.require_evidence(gate | {"site": context.get("manufacturing_site")}, {
            "concept": "产品概念", "resources": "项目资源", "site": "制造地点", "capacity": "初步产能", "risk_review": "供应风险评审",
        })
        project.plan_data = context | {"gate_zero": gate | {
            "status": "approved", "approved_by": str(user_id), "approved_at": datetime.now(UTC).isoformat(), "decision_reason": comments,
        }}
        _append_gate_history(project, "approve_gate_zero", user_id, user_name, comments)

    elif action == "resolve_condition":
        context = project.plan_data or {}
        conditions = list(context.get("review_conditions") or [])
        condition = next((value for value in conditions if value["condition_id"] == str(condition_id)), None)
        if condition is None or condition["phase"] != project.current_phase or condition["status"] == "closed":
            raise ValueError("未找到本阶段待处理条件")
        resolved = condition | {"status": "closed", "resolved_at": datetime.now(UTC).isoformat(),
                                "resolved_by": str(user_id), "resolution_evidence": comments}
        project.plan_data = context | {"review_conditions": [resolved if value is condition else value for value in conditions]}
        _append_gate_history(project, "resolve_condition", user_id, user_name, comments, condition_id=str(condition_id))

    else:
        raise ValueError(f"无效动作: {action}")

    db.add(AuditLog(
        table_name="apqp_projects",
        record_id=project.project_id,
        action="TRANSITION",
        changed_fields={"action": "record_conditional" if decision == "conditional" else action, "comments": comments},
        operated_by=user_id,
        factory_id=project.factory_id,
    ))
    await db.commit()
    return await get_project(db, project.project_id)


def _review_evidence(review: dict | None) -> dict:
    return {key: review[key] for key in ("review_id", "checklist_version", "stage_evidence", "evidence_versions", "references")
            if review and key in review}


async def _record_conditions(db: AsyncSession, project: APQPProject, inputs: list[dict] | None,
                             user_id: uuid.UUID, user_name: str, comments: str | None):
    if not inputs:
        raise ValueError("请填写限于准备工作的范围、责任人、完成期限和复核证据")
    now = datetime.now(UTC)
    entries = []
    for raw in inputs:
        try:
            condition = ReviewCondition.model_validate(raw)
        except ValidationError as exc:
            raise ValueError("带条件评审须填写工作范围、责任人、期限与复核证据") from exc
        if condition.blocking or condition.due_at <= now:
            raise ValueError("安全、法规、客户批准等阻断项或逾期条件不能带条件放行")
        owner = await active_participant(db, condition.owner_id, project.factory_id, project.product_line_code)
        if not owner:
            raise ValueError("条件责任人须属于本工厂和产品线")
        entries.append(condition.model_dump(mode="json") | {
            "condition_id": str(uuid.uuid4()), "phase": project.current_phase, "recorded_by": str(user_id), "recorded_at": now.isoformat(),
            "owner_name": owner.display_name or owner.username,
        })
    data = project.plan_data or {}
    project.plan_data = data | {"review_conditions": [*(data.get("review_conditions") or []), *entries]}
    _append_gate_history(project, "conditional", user_id, user_name, comments, conditions=entries, **_review_evidence(current_review(project)))


def _approve_gate(project: APQPProject, user_id: uuid.UUID, user_name: str, comments: str | None,
                  review: dict | None, current: dict) -> None:
    now = datetime.now(UTC)
    project.gate_approved_by = user_id
    project.gate_approved_at = now
    project.gate_comments = comments
    setattr(project, f"phase_{project.current_phase}_completed_at", now)
    context = _review_evidence(review) | current
    if project.current_phase == 5 and context["stage_evidence"].get("safe_launch_exit"):
        context["stage_evidence"] = context["stage_evidence"] | {"safe_launch_exit":
            context["stage_evidence"]["safe_launch_exit"] | {"approved_by": str(user_id)}}
    _append_gate_history(project, "approve", user_id, user_name, comments, **context)
    if project.current_phase < 5:
        project.current_phase += 1
        project.phase_status = "in_progress"
    else:
        project.project_status = "completed"
        project.phase_status = "completed"
