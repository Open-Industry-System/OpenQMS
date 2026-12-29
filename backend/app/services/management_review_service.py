import uuid
from datetime import UTC, date, datetime, time

from sqlalchemy import and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.audit import AuditLog
from app.models.audit_plan import AuditPlan
from app.models.management_review import ManagementReview, ReviewOutput
from app.models.management_review_report import ReviewReport
from app.models.user import User
from app.services import internal_audit_service, quality_goal_results, quality_goal_service
from app.services import management_review_input_service as inputs
from app.services import management_review_workflow as workflow
from app.state_machines.eightd_state import capa_open_clause


def _parse_integrity_error(error: IntegrityError, operation: str) -> str:
    """将数据库完整性错误转换为中文友好提示"""
    msg = str(error.orig) if hasattr(error, "orig") else str(error)

    if "doc_no" in msg and "unique" in msg.lower():
        return "该年份下的评审编号已存在，请刷新后重试"
    if "chair_person_id" in msg and "foreign key" in msg.lower():
        return "主持人不存在或已被删除"
    if "product_line_code" in msg and "foreign key" in msg.lower():
        return "产品线不存在或已被删除"
    if "responsible_id" in msg and "foreign key" in msg.lower():
        return "责任人不存在或已被删除"
    if "verified_by" in msg and "foreign key" in msg.lower():
        return "验证人不存在或已被删除"
    if "review_id" in msg and "foreign key" in msg.lower():
        return "关联的评审记录不存在"

    return f"{operation}失败，数据冲突或约束违规"


async def _generate_doc_no(db: AsyncSession) -> str:
    year = datetime.now().year
    prefix = f"MR-{year}"
    result = await db.execute(
        select(func.count()).where(ManagementReview.doc_no.like(f"{prefix}-%"))
    )
    count = result.scalar() or 0
    return f"{prefix}-{count + 1:03d}"


async def _audit(
    db: AsyncSession,
    action: str,
    record_id: uuid.UUID,
    user_id: uuid.UUID,
    changed_fields: dict,
    *,
    table_name: str = "management_reviews",
) -> None:
    db.add(AuditLog(
        table_name=table_name,
        record_id=record_id,
        action=action,
        changed_fields=inputs.clean_json(changed_fields),
        operated_by=user_id,
    ))


async def list_reviews(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    product_line_code: str | None = None,
    allowed_product_line_codes: list[str] | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    shared_only: bool = False,
) -> tuple[list[ManagementReview], int]:
    query = select(ManagementReview).options(undefer("*"))
    whole_factory = ManagementReview.product_line_code.is_(None)
    saved_lines = func.coalesce(
        ManagementReview.workflow_data["product_line_codes"],
        ManagementReview.data_package["scope"]["product_line_codes"],
    )

    if status:
        query = query.where(ManagementReview.status == status)
    if shared_only:
        conditions = (ManagementReview.status == "closed", ManagementReview.report_status == "final")
        query = query.where(*conditions)
    if product_line_code:
        selected = or_(ManagementReview.product_line_code == product_line_code,
                       and_(whole_factory, saved_lines.op("@>")(cast([product_line_code], JSONB))))
        query = query.where(selected)
    if allowed_product_line_codes is not None:
        # PostgreSQL treats [] as contained in every array. It proves no access.
        query = query.where(or_(
            ManagementReview.product_line_code.in_(allowed_product_line_codes),
            and_(whole_factory, func.jsonb_typeof(saved_lines) == "array",
                 saved_lines != cast([], JSONB),
                 saved_lines.op("<@")(cast(allowed_product_line_codes, JSONB))),
        ))
    if factory_id is not None:
        query = query.where(ManagementReview.factory_id == factory_id)
    if allowed_factory_ids is not None:
        query = query.where(ManagementReview.factory_id.in_(allowed_factory_ids))

    count_q = query.with_only_columns(func.count(), maintain_column_froms=True)
    query = query.order_by(ManagementReview.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = result.scalars().all()
    total = (await db.execute(count_q)).scalar() or 0
    return list(items), total


async def get_review(db: AsyncSession, review_id: uuid.UUID) -> ManagementReview | None:
    return await db.scalar(select(ManagementReview).where(
        ManagementReview.review_id == review_id,
    ).options(undefer("*")))


async def lock_review(db: AsyncSession, review: ManagementReview) -> ManagementReview:
    return await db.scalar(select(ManagementReview).where(
        ManagementReview.review_id == review.review_id,
    ).options(undefer("*")).with_for_update().execution_options(populate_existing=True))


async def create_review(
    db: AsyncSession,
    *,
    title: str,
    review_date,
    product_line_code: str | None,
    location: str | None,
    chair_person_id: uuid.UUID,
    participants: list[dict] | None,
    user_id: uuid.UUID,
    factory_id: uuid.UUID | None = None,
    workflow_data: dict | None = None,
) -> ManagementReview:
    inputs.period_values(review_date, workflow_data or {})
    line_codes = [product_line_code] if product_line_code else (workflow_data or {}).get("product_line_codes")
    if not line_codes:
        raise ValueError("管理评审须至少包含一条产品线")
    await inputs.verify_people(db, factory_id, line_codes, chair_person_id, participants)
    doc_no = await _generate_doc_no(db)
    review = ManagementReview(
        review_id=uuid.uuid4(),
        doc_no=doc_no,
        title=title,
        review_date=review_date,
        product_line_code=product_line_code,
        location=location,
        chair_person_id=chair_person_id,
        participants=participants,
        status="draft",
        created_by=user_id,
        factory_id=factory_id,
        workflow_data=inputs.clean_json(workflow_data),
    )
    db.add(review)
    await _audit(db, "CREATE", review.review_id, user_id, {
        "doc_no": doc_no, "title": title, "status": "draft",
    })
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(_parse_integrity_error(e, "创建评审"))
    return await get_review(db, review.review_id)


async def update_review(
    db: AsyncSession,
    review: ManagementReview,
    *,
    user_id: uuid.UUID,
    **fields,
) -> ManagementReview:
    await lock_review(db, review)
    if review.status == "in_review":
        if set(fields) - {"meeting_minutes", "manual_inputs", "attachments"}:
            raise ValueError("评审开始后仅可补充纪要及材料")
    elif review.status not in ("draft", "data_collected"):
        raise ValueError("已关闭评审须通过正式修订")
    if review.report_status == "final":
        raise ValueError("已签发评审须通过正式修订")

    changed = {}
    editable = [
        "title", "review_date", "actual_date", "product_line_code",
        "location", "chair_person_id", "participants",
        "meeting_minutes", "manual_inputs", "attachments",
    ]
    old_workflow = dict(review.workflow_data or {})
    if "product_line_codes" in fields and not fields["product_line_codes"]:
        raise ValueError("不能清空管理评审的产品线范围")
    line_codes = fields.get("product_line_codes") or inputs.saved_scope(review)
    new_line = fields.get("product_line_code") or review.product_line_code
    if new_line:
        line_codes = [new_line]
    await inputs.verify_people(db, review.factory_id, line_codes, fields.get("chair_person_id"), fields.get("participants"))
    timing = {key: fields[key] for key in ("period_start", "period_end", "as_of", "product_line_codes") if key in fields}
    inputs.period_values(fields.get("review_date") or review.review_date, old_workflow | timing)
    for key, value in timing.items():
        recorded = inputs.clean_json(value)
        prior = old_workflow.get(key)
        if prior != recorded:
            changed[key] = {"before": prior, "after": recorded}
            old_workflow[key] = recorded
    review.workflow_data = old_workflow
    if fields.get("manual_inputs"):
        fields["manual_inputs"] = inputs.apply_manual_update(review, fields["manual_inputs"], user_id)
    for f in editable:
        val = fields.get(f)
        if val is None:
            continue
        old = getattr(review, f)
        if val != old:
            changed[f] = {"before": old, "after": val}
            setattr(review, f, val)

    if not changed:
        return review

    review.updated_by = user_id
    await _audit(db, "UPDATE", review.review_id, user_id, changed)
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(_parse_integrity_error(e, "更新评审"))
    return await get_review(db, review.review_id)


async def delete_review(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
) -> None:
    if review.status != "draft":
        raise ValueError("only draft reviews can be deleted")
    await _audit(db, "DELETE", review.review_id, user_id, {
        "doc_no": review.doc_no, "title": review.title,
    })
    try:
        await db.delete(review)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError("cannot delete review")


async def collect_data(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
    *, period_from: date | None = None, as_of: date | datetime | None = None, period: str | None = None,
    period_end: date | None = None, reason: str | None = None, allowed_codes: list[str] | None = None,
) -> ManagementReview:
    await lock_review(db, review)
    if review.status != "draft":
        raise ValueError("only draft reviews can collect data")
    if not review.title or not review.review_date or not review.chair_person_id:
        raise ValueError("title, review_date, and chair_person_id are required")

    package = await _aggregate_data_package(
        db, review, period_from=period_from, as_of=as_of, period=period, period_end=period_end,
        allowed_codes=allowed_codes,
    )
    inputs.retain_snapshot(review, package)
    review.status = "data_collected"
    review.updated_by = user_id
    await _audit(db, "TRANSITION", review.review_id, user_id, {
        "status": {"before": "draft", "after": "data_collected"},
        "snapshot_id": package["snapshot_id"], "reason": reason,
    })
    await db.commit()
    return await get_review(db, review.review_id)


async def refresh_data(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
    *, period_from: date | None = None, as_of: date | datetime | None = None, period: str | None = None,
    period_end: date | None = None, reason: str | None = None, allowed_codes: list[str] | None = None,
) -> ManagementReview:
    await lock_review(db, review)
    if review.status not in {"data_collected", "in_review"} or review.report_status == "final":
        raise ValueError("仅可刷新准备中或未签发的评审材料")
    if review.status == "in_review" and not (reason or "").strip():
        raise ValueError("会议开始后补充材料须保留原因")

    old = review.data_package or {}
    previous = old.get("internal_audits", {})
    if not period_end and old.get("period_end"):
        period_end = date.fromisoformat(old["period_end"])
    if not period_from and previous.get("period_from"):
        period_from = date.fromisoformat(previous["period_from"])
    if not as_of and old.get("as_of"):
        as_of = datetime.fromisoformat(old["as_of"])
    elif not as_of and previous.get("as_of"):
        as_of = date.fromisoformat(previous["as_of"])
    if not period:
        period = ((review.data_package or {}).get("quality_goals") or {}).get("period")
    package = await _aggregate_data_package(
        db, review, period_from=period_from, as_of=as_of, period=period, period_end=period_end,
        allowed_codes=allowed_codes,
    )
    inputs.retain_snapshot(review, package)
    review.updated_by = user_id
    await _audit(db, "UPDATE", review.review_id, user_id, {"snapshot_id": package["snapshot_id"], "reason": reason})
    await db.commit()
    return await get_review(db, review.review_id)


async def back_to_draft(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
) -> ManagementReview:
    await lock_review(db, review)
    if review.status != "data_collected" or review.report_status == "final":
        raise ValueError("can only go back to draft from data_collected")
    review.status = "draft"
    review.updated_by = user_id
    await _audit(db, "TRANSITION", review.review_id, user_id, {
        "status": {"before": "data_collected", "after": "draft"},
    })
    await db.commit()
    return await get_review(db, review.review_id)


async def start_review(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
    *, snapshot_id: str | None = None, participants: list[dict] | None = None,
) -> ManagementReview:
    await lock_review(db, review)
    if review.status != "data_collected":
        raise ValueError("can only start review from data_collected")
    if review.chair_person_id != user_id:
        raise PermissionError("仅指定主持人可开始评审")
    package = review.data_package or {}
    if not package or (snapshot_id is not None and snapshot_id != package.get("snapshot_id")):
        raise ValueError("开始评审前须确认已准备的材料快照")
    if participants is not None:
        await inputs.verify_people(db, review.factory_id, await inputs.actual_scope(db, review), None, participants)
        review.participants = participants
    review.status = "in_review"
    review.actual_date = datetime.now(UTC).date()
    review.workflow_data = dict(review.workflow_data or {}) | {"meeting_snapshot_id": package.get("snapshot_id")}
    review.updated_by = user_id
    await _audit(db, "TRANSITION", review.review_id, user_id, {
        "status": {"before": "data_collected", "after": "in_review"},
        "snapshot_id": package.get("snapshot_id"), "participants": review.participants, "actual_date": review.actual_date,
    })
    await db.commit()
    return await get_review(db, review.review_id)


async def close_review(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
    *, report_version: int | None = None,
) -> ManagementReview:
    await lock_review(db, review)
    if review.chair_person_id != user_id:
        raise PermissionError("仅指定主持人可关闭已签发评审")
    state = review.workflow_data or {}
    if review.status == "closed" and report_version is not None and state.get("closed_report_version") == report_version:
        return review
    if review.status != "in_review":
        raise ValueError("can only close from in_review")
    current_report = await db.scalar(select(ReviewReport).where(
        ReviewReport.review_id == review.review_id, ReviewReport.finalized_at.is_not(None),
    ).order_by(ReviewReport.version_no.desc()).limit(1))
    if review.report_status != "final" or not current_report or (
        report_version is not None and current_report.version_no != report_version
    ):
        raise ValueError("关闭评审须确定当前正式签发的报告版本")
    await db.refresh(current_report, ["snapshot"])
    package = review.data_package or {}
    if current_report.snapshot and current_report.snapshot.get("data_package", {}).get("snapshot_id") != package.get("snapshot_id"):
        raise ValueError("材料已更新，须重新签发后关闭")
    workflow.check_critical_inputs(package, state)
    if not (current_report.content.get("meeting_minutes") or review.meeting_minutes or "").strip():
        raise ValueError("须记录主持人确认的正式评审纪要")
    workflow.check_formal_actions(await list_outputs(db, review.review_id), current_report.content)

    review.status = "closed"
    review.updated_by = user_id
    review.workflow_data = state | {
        "closed_report_version": current_report.version_no, "closed_by": str(user_id),
        "closed_at": datetime.now(UTC).isoformat(),
    }
    await _audit(db, "TRANSITION", review.review_id, user_id, {
        "status": {"before": "in_review", "after": "closed"},
        "report_version": current_report.version_no,
    })
    await db.commit()
    return await get_review(db, review.review_id)


async def reopen_review(
    db: AsyncSession, review: ManagementReview, user_id: uuid.UUID,
    *, reason: str | None = None, base_version: int | None = None,
) -> ManagementReview:
    await lock_review(db, review)
    if review.status != "closed":
        raise ValueError("can only reopen from closed")
    if review.chair_person_id != user_id:
        raise PermissionError("仅指定主持人可重开评审")
    if not (reason or "").strip():
        raise ValueError("重开评审须记录原因")
    latest = await db.scalar(select(func.max(ReviewReport.version_no)).where(ReviewReport.review_id == review.review_id))
    if base_version is not None and base_version != latest:
        raise ValueError("只能从当前正式版本重开评审")
    review.status = "in_review"
    review.report_status = "draft"
    review.updated_by = user_id
    await _audit(db, "TRANSITION", review.review_id, user_id, {
        "status": {"before": "closed", "after": "in_review"},
        "reason": reason, "base_version": latest,
    })
    await db.commit()
    return await get_review(db, review.review_id)


async def _aggregate_data_package(
    db: AsyncSession, review: ManagementReview, *, period_from: date | None = None,
    as_of: date | datetime | None = None, period: str | None = None,
    period_end: date | None = None, allowed_codes: list[str] | None = None,
) -> dict:
    from app.models.capa import CAPAEightD
    from app.models.fmea import FMEADocument
    from app.models.quality_goal import QualityGoal
    from app.models.spc import InspectionCharacteristic, SPCAlarm
    from app.models.supplier import Supplier, SupplierEvaluation

    now = datetime.now(UTC)
    product_line_code = review.product_line_code
    workflow = review.workflow_data or {}
    saved_start, saved_end, saved_cutoff = inputs.period_values(review.review_date, workflow)
    period_from = period_from or saved_start
    as_of = as_of or saved_cutoff or review.review_date
    cutoff = as_of if isinstance(as_of, datetime) else datetime.combine(as_of, time.max, UTC)
    period_end = period_end or saved_end or cutoff.date()
    inputs.period_values(review.review_date, {"period_start": period_from, "period_end": period_end, "as_of": cutoff})
    line_codes = await inputs.actual_scope(db, review, allowed_codes)
    if not line_codes:
        raise ValueError("须先明确管理评审的产品线范围")
    pkg = {
        "generated_at": now.isoformat(),
        "product_line_code": product_line_code,
        "scope": {"factory_id": str(review.factory_id), "product_line_codes": line_codes},
        "period_start": period_from.isoformat() if period_from else None, "period_end": period_end.isoformat(),
        "as_of": cutoff.isoformat(), "snapshot_id": str(uuid.uuid4()),
    }

    # 1. Quality goals
    qg_base = select(QualityGoal).where(QualityGoal.status == "active", QualityGoal.factory_id == review.factory_id)
    qg_base = qg_base.where(QualityGoal.product_line_code.in_(line_codes))
    active_goals = (await db.scalars(qg_base.order_by(QualityGoal.doc_no))).all()
    achieved, behind, items = 0, 0, []
    for goal in active_goals:
        if period:
            current = next((record for record in reversed(quality_goal_results.stored_results(goal, period))
                            if record.get("confirmed") and datetime.fromisoformat(record["as_of"]) <= cutoff), None)
            if current:
                follow_up = quality_goal_results.follow_up_for(goal, period)
                items.append({
                    "record_id": str(goal.goal_id), "source_ref": goal.doc_no,
                    "goal_id": str(goal.goal_id), "result_id": current["result_id"], "goal_version": current["target_version"],
                    "target_value": current["target_value"], "actual_value": current["actual_value"], "status": current["status"],
                    "source_ids": [row["record_id"] for row in current["sources"]],
                    "follow_up_status": follow_up["status"] if follow_up else None,
                })
                achieved += current["status"] == "achieved"
                behind += current["status"] == "not_achieved"
        else:
            threshold, operation = quality_goal_service.parse_target(goal.target_value)
            actual, _ = quality_goal_service.parse_target(goal.actual_value)
            status = "unavailable"
            if threshold is None or actual is None:
                behind += 1
            elif (actual <= threshold if operation == "at_most" else actual >= threshold):
                achieved += 1
                status = "achieved"
            else:
                behind += 1
                status = "not_achieved"
            items.append({
                "record_id": str(goal.goal_id), "source_ref": goal.doc_no, "actual_value": str(actual) if actual is not None else None,
                "target_value": str(threshold) if threshold is not None else None, "status": status, "unit": goal.unit,
            })
    total_goals = len(active_goals)
    pkg["quality_goals"] = {
        "total": total_goals,
        "achieved": achieved,
        "on_track": total_goals - achieved - behind,
        "behind": behind,
        "items": items,
    }
    if period:
        pkg["quality_goals"] |= {"period": period, "as_of": cutoff.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                                  "snapshot_id": str(uuid.uuid4()), "items": items}

    # 2. Internal audits
    audit_cutoff = min(cutoff.date(), period_end)
    audit = await internal_audit_service.evidence_snapshot(
        db, [AuditPlan.factory_id == review.factory_id, AuditPlan.product_line_code.in_(line_codes)],
        audit_cutoff, period_from,
    )
    pkg["internal_audits"] = await inputs.audit_input(db, review, line_codes, audit_cutoff, period_from, audit)

    # 3. CAPA stats
    capa_base = select(func.count()).select_from(CAPAEightD).where(
        CAPAEightD.factory_id == review.factory_id, CAPAEightD.product_line_code.in_(line_codes),
        CAPAEightD.created_at <= cutoff,
    )
    total_capa = (await db.execute(capa_base)).scalar() or 0
    open_capa = (await db.execute(
        capa_base.where(capa_open_clause(CAPAEightD.status))
    )).scalar() or 0
    closed_capa = total_capa - open_capa
    pkg["capa_stats"] = {
        "total": total_capa,
        "open": open_capa,
        "closed": closed_capa,
    }

    # 4. FMEA risks
    fmea_scope = (FMEADocument.factory_id == review.factory_id, FMEADocument.product_line_code.in_(line_codes),
                  FMEADocument.created_at <= cutoff)
    fmea_base = select(func.count()).select_from(FMEADocument).where(*fmea_scope)
    total_fmea = (await db.execute(fmea_base)).scalar() or 0

    fmea_docs_q = select(FMEADocument.fmea_id, FMEADocument.status, FMEADocument.graph_data).where(*fmea_scope)
    fmea_docs = (await db.execute(fmea_docs_q)).all()

    status_dist: dict[str, int] = {}
    high_ap = 0
    for _, status, gd in fmea_docs:
        status_dist[status] = status_dist.get(status, 0) + 1
        if gd and isinstance(gd, dict):
            for node in gd.get("nodes", []):
                if node.get("ap") == "H":
                    high_ap += 1
    pkg["fmea_risks"] = {
        "total_documents": total_fmea,
        "high_ap_count": high_ap,
        "status_distribution": status_dist,
    }

    # 5. SPC capability
    spc_scope = (InspectionCharacteristic.factory_id == review.factory_id,
                 InspectionCharacteristic.product_line.in_(line_codes))
    ic_base = select(func.count()).select_from(InspectionCharacteristic).where(*spc_scope)
    total_charts = (await db.execute(ic_base)).scalar() or 0

    alarm_base = select(func.count()).select_from(SPCAlarm).join(
        InspectionCharacteristic, SPCAlarm.ic_id == InspectionCharacteristic.ic_id
    ).where(*spc_scope, SPCAlarm.triggered_at <= cutoff)
    total_alarms = (await db.execute(alarm_base)).scalar() or 0
    pkg["spc_capability"] = {
        "total_control_charts": total_charts,
        "out_of_control_events": total_alarms,
    }

    # 6. Supplier performance
    total_sup = (await db.execute(
        select(func.count()).select_from(Supplier).where(Supplier.factory_id == review.factory_id, Supplier.created_at <= cutoff)
    )).scalar() or 0
    eval_scope = (SupplierEvaluation.factory_id == review.factory_id, SupplierEvaluation.created_at <= cutoff)
    eval_base = select(SupplierEvaluation.grade, func.count()).where(*eval_scope).group_by(SupplierEvaluation.grade)
    eval_rows = (await db.execute(eval_base)).all()
    grade_dist = {row[0]: row[1] for row in eval_rows}
    avg_del = (await db.execute(
        select(func.avg(SupplierEvaluation.delivery_score)).where(*eval_scope)
    )).scalar()
    pkg["supplier_performance"] = {
        "total_suppliers": total_sup,
        "rating_distribution": grade_dist,
        "avg_delivery_score": round(float(avg_del), 1) if avg_del else None,
    }

    pkg["inputs"] = await inputs.derive_inputs(db, review, pkg, line_codes, period_from, period_end, cutoff)
    pkg["ready_to_finalize"] = not any(row.get("required_for_conclusion") and row.get("state") in {
        "pending", "unavailable", "partial",
    } for row in pkg["inputs"].values())
    return pkg


async def list_outputs(
    db: AsyncSession, review_id: uuid.UUID,
) -> list[ReviewOutput]:
    result = await db.execute(
        select(ReviewOutput)
        .where(ReviewOutput.review_id == review_id)
        .order_by(ReviewOutput.created_at)
    )
    return list(result.scalars().all())


async def create_output(
    db: AsyncSession,
    review_id: uuid.UUID,
    *,
    category: str,
    description: str,
    responsible_id: uuid.UUID | None,
    due_date=None,
    user_id: uuid.UUID,
    source_ids: list[str] | None = None,
    priority: str | None = None,
    verification_method: str | None = None,
) -> ReviewOutput:
    review = await get_review(db, review_id)
    if review is None:
        raise ValueError("review not found")
    await lock_review(db, review)
    if review.status != "in_review" or review.report_status == "final":
        raise ValueError("can only add outputs in in_review status")
    if responsible_id:
        await inputs.check_person(db, review.factory_id, await inputs.actual_scope(db, review), responsible_id)

    output = ReviewOutput(
        output_id=uuid.uuid4(),
        review_id=review_id,
        category=category,
        description=description,
        responsible_id=responsible_id,
        due_date=due_date,
        factory_id=review.factory_id,
        workflow_data={"source_ids": source_ids or [], "priority": priority, "verification_method": verification_method},
    )
    db.add(output)
    await _audit(db, "CREATE", output.output_id, user_id, {
        "review_id": str(review_id),
        "category": category,
        "description": description[:100],
        "source_ids": source_ids or [], "verification_method": verification_method,
    }, table_name="review_outputs")
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(_parse_integrity_error(e, "创建措施"))
    await db.refresh(output)
    return output


async def update_output(
    db: AsyncSession,
    output: ReviewOutput,
    *,
    user_id: uuid.UUID,
    **fields,
) -> ReviewOutput:
    review = await get_review(db, output.review_id)
    await lock_review(db, review)
    await db.refresh(output, with_for_update=True)
    actor = await db.get(User, user_id)
    level = await get_user_permission(actor, Module.MANAGEMENT_REVIEW, db)
    reason = fields.pop("reason", None)
    evidence = fields.pop("implementation_evidence", None)
    if review.status == "closed" and set(fields) - {"status", "completion_notes", "due_date", "responsible_id"}:
        raise ValueError("评审关闭后只能修改行动进度或登记延期与改派")
    if output.status == "verified":
        raise ValueError("已验证行动须保留正式结果")
    assignment = {
        key: value for key, value in fields.items()
        if key in {"due_date", "responsible_id"} and value is not None and value != getattr(output, key)
    }
    if assignment and not (reason or "").strip():
        raise ValueError("延期或改派须说明原因")
    if assignment and level < PermissionLevel.APPROVE:
        raise PermissionError("延期或改派需要管理评审审批权限")
    if assignment.get("responsible_id"):
        await inputs.check_person(db, review.factory_id, await inputs.actual_scope(db, review), assignment["responsible_id"])

    # Validate status transitions: pending → in_progress → completed → verified
    new_status = fields.get("status")
    if output.responsible_id != user_id and level < PermissionLevel.APPROVE and (
        new_status or evidence or "completion_notes" in fields
    ):
        raise PermissionError("仅行动责任人和审批人员可以提交行动进度")
    if new_status == "verified":
        raise ValueError("行动只能通过独立效果验证关闭")
    if new_status is not None and new_status != output.status:
        valid_transitions = {
            "pending": "in_progress",
            "in_progress": "completed",
        }
        expected = valid_transitions.get(output.status)
        if expected is None or new_status != expected:
            raise ValueError(f"invalid status transition: {output.status} → {new_status}")
        if new_status == "completed" and (
            not (fields.get("completion_notes") or "").strip() or not evidence or not all(ref.strip() for ref in evidence)
        ):
            raise ValueError("完成行动须记录实施情况及原始凭据")

    changed = {}
    for f, val in fields.items():
        if val is None:
            continue
        old = getattr(output, f)
        if val != old:
            changed[f] = {"before": old, "after": val}
            setattr(output, f, val)
    if evidence:
        data = dict(output.workflow_data or {})
        changed["implementation_evidence"] = {"before": data.get("implementation_evidence"), "after": evidence}
        data["implementation_evidence"] = evidence
        if new_status == "completed":
            data["implemented_at"] = datetime.now(UTC).isoformat()
        output.workflow_data = data
    if assignment:
        changed["reason"] = reason

    if not changed:
        return output

    await _audit(db, "UPDATE", output.output_id, user_id, changed, table_name="review_outputs")
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(_parse_integrity_error(e, "更新措施"))
    await db.refresh(output)
    return output


async def delete_output(
    db: AsyncSession, output: ReviewOutput, user_id: uuid.UUID,
) -> None:
    review = await get_review(db, output.review_id)
    if review:
        await lock_review(db, review)
    if review and (review.status not in ("in_review", "data_collected") or review.report_status == "final"):
        raise ValueError("can only delete outputs in data_collected or in_review status")
    await _audit(db, "DELETE", output.output_id, user_id, {
        "review_id": str(output.review_id),
        "category": output.category,
    }, table_name="review_outputs")
    try:
        await db.delete(output)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError("cannot delete output")


async def verify_output(
    db: AsyncSession,
    output: ReviewOutput,
    *,
    verification_notes: str,
    user_id: uuid.UUID,
    outcome: str = "passed",
    evidence: list[dict] | None = None,
) -> ReviewOutput:
    review = await get_review(db, output.review_id)
    await lock_review(db, review)
    await db.refresh(output, with_for_update=True)
    if output.status != "completed":
        raise ValueError("only completed outputs can be verified")
    if not verification_notes.strip():
        raise ValueError("verification_notes is required")
    if output.responsible_id == user_id:
        raise PermissionError("行动责任人不能独立确认自己的整改")
    data = dict(output.workflow_data or {})
    implemented_at = data.get("implemented_at")
    implemented = datetime.fromisoformat(implemented_at).date() if implemented_at else review.actual_date or review.review_date
    if not workflow.verification_records_valid(evidence, implemented):
        raise ValueError("须提供实施之后的实际量测记录、期间以及结果")

    verified = outcome == "passed"
    output.status = "verified" if verified else "in_progress"
    output.verified_by = user_id if verified else None
    output.verified_at = datetime.now(UTC).date() if verified else None
    output.verification_notes = verification_notes
    attempt = {
        "outcome": outcome, "records": evidence, "notes": verification_notes,
        "verifier_id": str(user_id), "recorded_at": datetime.now(UTC).isoformat(),
    }
    output.workflow_data = data | {"verification_history": [*data.get("verification_history", []), attempt]}

    await _audit(db, "TRANSITION", output.output_id, user_id, {
        "status": {"before": "completed", "after": output.status},
        "verified_by": str(user_id),
        "verification": attempt,
    }, table_name="review_outputs")
    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(_parse_integrity_error(e, "效果验证"))
    await db.refresh(output)
    return output
