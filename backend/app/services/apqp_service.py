import uuid
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.models.product_line import ProductLine
from app.models.supplier import SupplierPPAPSubmission

PHASE_NAMES = {
    1: "Plan and define program",
    2: "Product design and development",
    3: "Process design and development",
    4: "Product and process validation",
    5: "Launch, assessment and corrective action",
}

DELIVERABLE_CHECKS = {
    2: [{"field": "dfmea_id", "label": "DFMEA"}],
    3: [{"field": "pfmea_id", "label": "PFMEA"}, {"field": "control_plan_id", "label": "Control plan"}],
    4: [{"field": "ppap_submission_id", "label": "PPAP"}],
}


async def _next_project_code(db: AsyncSession) -> str:
    year = datetime.now(UTC).year
    prefix = f"APQP-{year}-"
    result = await db.execute(
        select(APQPProject.project_code)
        .where(APQPProject.project_code.like(f"{prefix}%"))
        .order_by(APQPProject.project_code.desc())
        .limit(1)
    )
    last = result.scalar_one_or_none()
    seq = int(last.split("-")[-1]) + 1 if last else 1
    return f"{prefix}{seq:03d}"


def _append_gate_history(project: APQPProject, action: str, user_id: uuid.UUID, user_name: str, comments: str | None):
    entry = {
        "phase": project.current_phase,
        "action": action,
        "user_id": str(user_id),
        "user_name": user_name,
        "comments": comments,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    if project.gate_history is None:
        project.gate_history = [entry]
    else:
        project.gate_history = project.gate_history + [entry]


async def list_projects(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    project_status: str | None = None,
    current_phase: int | None = None,
    factory_id: uuid.UUID | None = None,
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
    if factory_id is not None:
        query = query.where(APQPProject.factory_id == factory_id)
        count_query = count_query.where(APQPProject.factory_id == factory_id)

    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(APQPProject.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = list(result.scalars().all())
    return items, total


async def get_project(db: AsyncSession, project_id: uuid.UUID) -> APQPProject | None:
    result = await db.execute(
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
    return result.scalar_one_or_none()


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
) -> APQPProject:
    # Validate linked IDs if provided
    if product_line_code:
        if not await db.get(ProductLine, product_line_code):
            raise ValueError("Product line record does not exist")
    if dfmea_id:
        if not await db.get(FMEADocument, dfmea_id):
            raise ValueError("DFMEA record does not exist")
    if pfmea_id:
        if not await db.get(FMEADocument, pfmea_id):
            raise ValueError("PFMEA record does not exist")
    if control_plan_id:
        if not await db.get(ControlPlan, control_plan_id):
            raise ValueError("Control plan record does not exist")
    if ppap_submission_id:
        if not await db.get(SupplierPPAPSubmission, ppap_submission_id):
            raise ValueError("PPAP submission does not exist")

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
        )
        db.add(project)
        try:
            await db.flush()
            break
        except IntegrityError as e:
            if "uq_apqp_projects_project_code" not in str(e.orig) and "project_code" not in str(e.orig):
                raise
            await db.rollback()
            if attempt == 2:
                raise ValueError("Project number generation conflict, please retry")
            continue

    db.add(AuditLog(
        table_name="apqp_projects",
        record_id=project.project_id,
        action="CREATE",
        changed_fields={"project_code": project.project_code, "project_name": project_name, "product_name": product_name},
        operated_by=user_id,
    ))
    await db.commit()
    return await get_project(db, project.project_id)


async def update_project(
    db: AsyncSession,
    project: APQPProject,
    *,
    user_id: uuid.UUID,
    **kwargs,
) -> APQPProject:
    # Validate linked IDs if being updated
    fk_fields = {
        "product_line_code": (ProductLine, "Product line"),
        "dfmea_id": (FMEADocument, "DFMEA"),
        "pfmea_id": (FMEADocument, "PFMEA"),
        "control_plan_id": (ControlPlan, "Control plan"),
        "ppap_submission_id": (SupplierPPAPSubmission, "PPAP"),
    }
    for key, (model, label) in fk_fields.items():
        val = kwargs.get(key)
        if val is not None and not await db.get(model, val):
            raise ValueError(f"{label} record does not exist")

    changed = {}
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
        if key in kwargs:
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
        ))
    await db.commit()
    return await get_project(db, project.project_id)


async def get_stats(db: AsyncSession, factory_id: uuid.UUID | None = None) -> dict:
    today = date.today()

    base_filter = []
    if factory_id is not None:
        base_filter.append(APQPProject.factory_id == factory_id)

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
) -> APQPProject:
    if project.project_status != "active":
        raise ValueError("Project is not in progress; operation not possible")

    if action == "submit_gate":
        if project.phase_status != "in_progress":
            raise ValueError("Current phase is not in progress")
        project.phase_status = "pending_approval"
        _append_gate_history(project, "submit", user_id, user_name, comments)

    elif action == "approve_gate":
        if project.phase_status != "pending_approval":
            raise ValueError("Current phase has not been submitted for approval")
        checks = DELIVERABLE_CHECKS.get(project.current_phase, [])
        for check in checks:
            if not getattr(project, check["field"]):
                raise ValueError(f"Phase {project.current_phase} can only be approved after linking {check['label']}")
        now = datetime.now(UTC)
        project.gate_approved_by = user_id
        project.gate_approved_at = now
        project.gate_comments = comments
        setattr(project, f"phase_{project.current_phase}_completed_at", now)
        _append_gate_history(project, "approve", user_id, user_name, comments)
        if project.current_phase < 5:
            project.current_phase += 1
            project.phase_status = "in_progress"
        else:
            project.project_status = "completed"
            project.phase_status = "completed"

    elif action == "reject_gate":
        if project.phase_status != "pending_approval":
            raise ValueError("Current phase has not been submitted for approval")
        project.phase_status = "in_progress"
        project.gate_comments = comments
        _append_gate_history(project, "reject", user_id, user_name, comments)

    elif action == "cancel":
        project.project_status = "cancelled"

    else:
        raise ValueError(f"Invalid action: {action}")

    db.add(AuditLog(
        table_name="apqp_projects",
        record_id=project.project_id,
        action="TRANSITION",
        changed_fields={"action": action, "comments": comments},
        operated_by=user_id,
    ))
    await db.commit()
    return await get_project(db, project.project_id)
