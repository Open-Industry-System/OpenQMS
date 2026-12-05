import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.schemas.scar import (
    SCARClosure, SCARCorrectiveReview, SCARFormalReopening, SCARIssuanceHistory,
    SCARLegacyClosure, SCARReportedCorrectiveReview, SCARTransitionRequest,
)
from app.services import iqc_inventory_service, scar_effectiveness_service, scar_issuance_service, scar_reply_service


def current_review(history: SCARIssuanceHistory, reply_version: int | None) -> SCARCorrectiveReview | None:
    return next((review for review in reversed(history.corrective_reviews) if review.reply_version == reply_version), None)


def active_evidence_reply(history: SCARIssuanceHistory, reply_version: int | None) -> int | None:
    closures = history.closures or history.legacy_closures
    if closures and history.reopenings:
        closed = closures[-1]
        if history.reopenings[-1].closure_version == closed.version and reply_version == closed.reply_version:
            return None
    return reply_version


def _audit(db: AsyncSession, scar: SupplierSCAR, actor: uuid.UUID, action: str, details: dict) -> None:
    db.add(AuditLog(
        table_name=SupplierSCAR.__tablename__, record_id=scar.scar_id, factory_id=scar.factory_id,
        action=action, operated_by=actor, changed_fields=details,
    ))


async def scoped_capa(db: AsyncSession, scar: SupplierSCAR) -> CAPAEightD | None:
    if scar.capa_ref_id is None:
        return None
    capa = await db.scalar(select(CAPAEightD).where(
        CAPAEightD.report_id == scar.capa_ref_id, CAPAEightD.factory_id == scar.factory_id,
        CAPAEightD.product_line_code == scar.product_line_code,
    ))
    return capa if capa and capa.supplier_id in (None, scar.supplier_id) else None


async def _lock_unchanged_iqc(db: AsyncSession, scar: SupplierSCAR, inspection_ids: set[uuid.UUID]) -> None:
    locked = (await db.scalars(
        select(IqcInspection.inspection_id).where(
            IqcInspection.inspection_id.in_(inspection_ids), IqcInspection.factory_id == scar.factory_id,
            IqcInspection.product_line_code == scar.product_line_code, IqcInspection.supplier_id == scar.supplier_id,
        ).order_by(IqcInspection.inspection_id).with_for_update(of=IqcInspection, read=True)
    )).all()
    if set(locked) != inspection_ids or await iqc_inventory_service.has_amended_inspection(db, inspection_ids):
        raise ValueError("关闭所依据的来料检验已更正或不可核查，请重新复核证据")


async def review_corrective_work(
    db: AsyncSession, scar: SupplierSCAR, request: SCARTransitionRequest, reviewer: uuid.UUID,
) -> None:
    history = scar_issuance_service.history_for(scar)
    reply = scar_reply_service.current_reply(scar, request.reply_version)
    facts = request.corrective_review
    if not history.versions or facts is None or reply.provenance != "manual_record":
        raise ValueError("请先登记正式整改回复，再核对根因与已实施措施")
    previous = current_review(history, reply.version)
    if request.expected_corrective_review_version != (previous.version if previous else None):
        raise ValueError("整改证据已更新，请刷新后复核")
    cause_ids = {cause.cause_id for cause in facts.causes}
    if (
        len(cause_ids) != len(facts.causes) or {cause.kind for cause in facts.causes} != {"occurrence", "escape"}
        or {action.cause_id for action in facts.actions} != cause_ids
    ):
        raise ValueError("各发生与流出原因须有独立证据和已完成的对应措施")
    now = datetime.now(UTC)
    issued = history.versions[-1]
    owners = {}
    for action in facts.actions:
        if (
            action.manufacturing_site != issued.scope.manufacturing_site or action.completed_on > now.date()
            or action.completed_on < issued.issued_at.date()
        ):
            raise ValueError("措施的实施日期或制造地点不符")
        if action.document_decision == "approved_update" and not (
            action.document_revision and action.document_approval_reference
        ):
            raise ValueError("需修订的控制文件须提供批准版本及原审批记录")
        if action.owner_id not in owners:
            owner = await scar_reply_service.get_responsible_user(db, scar, action.owner_id)
            owners[owner.user_id] = owner.display_name or owner.username
    user = await db.get(User, reviewer)
    review = SCARCorrectiveReview(
        **facts.model_dump(), version=len(history.corrective_reviews) + 1, reply_version=reply.version,
        reviewed_by=reviewer, reviewed_by_name=user.display_name or user.username,
        reviewed_at=now, owner_names=owners,
    )
    history.corrective_reviews.append(review)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, reviewer, "REVIEW_CORRECTIVE_WORK", review.model_dump(mode="json"))


async def review_reported_corrective_work(db, scar, request, reply, actor):
    causes = request.root_causes if request.root_causes is not None else reply.root_causes
    actions = request.corrective_actions or []
    similar = request.similar_scope_review
    documents = request.document_updates
    history = scar_issuance_service.history_for(scar)
    plan = scar_effectiveness_service.current_plan(scar_effectiveness_service.verification_history(scar), reply.version)
    if not plan or {cause.kind for cause in causes} != {"occurrence", "escape"} or len({cause.cause_id for cause in causes}) != len(causes):
        raise ValueError("须分别确认发生原因、流出原因及验证范围")
    for cause in causes:
        observed = [entry for entry in cause.evidence if entry.kind not in {"fishbone_diagram", "hypothesis"}]
        if cause.confirmation_status != "confirmed" or not observed or any(
            (entry.equipment and entry.equipment not in cause.statement)
            or (entry.lot_no and entry.lot_no != plan.original_lot)
            for entry in observed
        ):
            raise ValueError("根因须有与原设备、原批次一致的已确认实证")
    if not actions or {entry.cause_id for entry in actions} != {cause.cause_id for cause in causes}:
        raise ValueError("每项已确认原因须有已实施的对应纠正措施")
    for entry in actions:
        if not (
            entry.owner_id and entry.completed_on and entry.evidence_reference and entry.manufacturing_site == plan.manufacturing_site
            and (not entry.planned_on or entry.planned_on <= entry.completed_on)
            and entry.completed_on <= min(plan.start_on, datetime.now(UTC).date())
        ):
            raise ValueError("请填写真实实施日期、制造地点、责任人和实施凭证")
        await scar_reply_service.get_responsible_user(db, scar, entry.owner_id)
    if not similar or similar.reviewed_by != actor or not (similar.included or similar.not_applicable):
        raise ValueError("复核人须核对相似产品、过程及适用例外")
    if documents is None or any(item.required and (item.status != "approved" or not item.revision) for item in documents):
        raise ValueError("必改控制文件须完成版本批准并登记")
    review = SCARReportedCorrectiveReview(
        reply_version=reply.version, reviewed_by=actor, reviewed_at=datetime.now(UTC),
        root_causes=causes, corrective_actions=actions, similar_scope_review=similar, document_updates=documents,
    )
    history.reported_corrective_reviews.append(review)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, actor, "REVIEW_REPORTED_CORRECTIVE_WORK", review.model_dump(mode="json"))


async def sign_closeout(
    db: AsyncSession, scar: SupplierSCAR, request: SCARTransitionRequest, actor: uuid.UUID,
) -> SCARClosure:
    history = scar_issuance_service.history_for(scar)
    reply = scar_reply_service.current_reply(scar, request.reply_version)
    verification = scar_effectiveness_service.verification_history(scar)
    review = current_review(history, reply.version)
    run = scar_effectiveness_service.current_effectiveness(verification, reply.version)
    plan = scar_effectiveness_service.current_plan(verification, reply.version)
    now = datetime.now(UTC)
    if not (
        run and run.result == "passed" and plan and run.plan_version == plan.version == request.verification_plan_version
    ):
        raise ValueError("关闭须引用当前回复和现行批准计划的通过结果")
    if not review or not request.monitoring_plan:
        raise ValueError("关闭须核对已实施措施、文件决定、相似范围及后续监视")
    if history.content_revisions and not any(
        item.version == history.content_revisions[-1].version and item.state in {"sent", "received", "manual_handover"}
        for item in history.deliveries
    ):
        raise ValueError("须确认最新更正版本的送达记录")
    if not run.batches or max(action.completed_on for action in review.actions) > min(batch.inspected_on for batch in run.batches):
        raise ValueError("关闭所用验证必须基于措施实施后的来料")
    if not scar_issuance_service.containment_complete(history, now):
        raise ValueError("关闭须先核对原批次遏制证据")
    stages = scar_issuance_service.milestones(history, now)
    if len(stages) != len(scar_issuance_service.STAGES) or any(stage.received_at is None for stage in stages):
        raise ValueError("关闭须先登记全部阶段的实际收件")
    issued = history.versions[-1]
    if (
        plan.manufacturing_site != issued.scope.manufacturing_site or plan.part_revision != issued.scope.part_revision
        or plan.part_no != issued.scope.part_no or plan.original_lot not in issued.scope.lot_numbers
        or any(batch.lot_no in issued.scope.lot_numbers for batch in run.batches)
        or run.verified_at > now or scar_issuance_service.verification_receipt(scar, reply.version) is None
    ):
        raise ValueError("验证结果的制造范围、收件版本或实际时间与本轮关闭不一致")
    latest_per_lot = {record.lot_no: record for record in history.containment_records}
    containment_records = [latest_per_lot[lot] for lot in issued.scope.lot_numbers]
    inspection_ids = {record.source_inspection_id for record in containment_records}
    inspection_ids.update(batch.inspection_id for batch in run.batches)
    inspection_ids.add(plan.original_inspection_id)
    await _lock_unchanged_iqc(db, scar, inspection_ids)
    capa = await scoped_capa(db, scar)
    user = await db.get(User, actor)
    closure = SCARClosure(
        version=len(history.closures) + 1, issued_version=issued.version, reply_version=reply.version,
        verification_plan_version=plan.version, corrective_review_version=review.version,
        containment_versions=[record.version for record in containment_records],
        signed_by=actor, signed_by_name=user.display_name or user.username, signed_at=now,
        resolution_summary=request.resolution_summary, monitoring_plan=request.monitoring_plan,
        capa_id=capa.report_id if capa else None, capa_no=capa.document_no if capa else None,
    )
    history.closures.append(closure)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, actor, "SIGN_FORMAL_CLOSEOUT", closure.model_dump(mode="json"))
    return closure


async def sign_legacy_iqc_closeout(db, scar, request, actor):
    history = scar_issuance_service.history_for(scar)
    reply = scar_reply_service.current_reply(scar, request.reply_version)
    evidence = scar_effectiveness_service.verification_history(scar)
    plan = scar_effectiveness_service.current_plan(evidence, reply.version)
    result = scar_effectiveness_service.current_effectiveness(evidence, reply.version)
    reviewed = next((entry for entry in reversed(history.reported_corrective_reviews) if entry.reply_version == reply.version), None)
    if not (
        reviewed and plan and result and result.result == "passed" and result.batches
        and plan.version == result.plan_version == request.verification_plan_version and request.monitoring_plan
    ):
        raise ValueError("来料整改关闭须采用已核对的整改、有效验证结果和后续监视安排")
    await _lock_unchanged_iqc(db, scar, {plan.original_inspection_id, *(batch.inspection_id for batch in result.batches)})
    now = datetime.now(UTC)
    closure = SCARLegacyClosure(
        version=len(history.legacy_closures) + 1, closed_date=now.date(), resolution_summary=request.resolution_summary,
        signed_by=actor, signed_at=now, reply_version=reply.version, verification_plan_version=plan.version,
        monitoring_plan=request.monitoring_plan, provenance="reviewer_confirmed",
    )
    history.legacy_closures.append(closure)
    scar.issuance_history = history.model_dump(mode="json")
    _audit(db, scar, actor, "SIGN_LEGACY_IQC_CLOSEOUT", closure.model_dump(mode="json"))
    return closure


def reopen_formal_closeout(
    db: AsyncSession, scar: SupplierSCAR, request: SCARTransitionRequest, actor: uuid.UUID,
) -> None:
    history = scar_issuance_service.history_for(scar)
    if not history.closures and not history.legacy_closures and scar.closed_date and scar.resolution_summary:
        history.legacy_closures.append(SCARLegacyClosure(
            version=1, closed_date=scar.closed_date, resolution_summary=scar.resolution_summary, provenance="legacy_record",
        ))
    closures = history.closures or history.legacy_closures
    if not closures or closures[-1].version != request.prior_closure_version or not request.reason:
        raise ValueError("重开须引用当前正式关闭版本并提供原因")
    reopened = SCARFormalReopening(
        closure_version=request.prior_closure_version, reason=request.reason, reopened_by=actor,
        reopened_at=datetime.now(UTC),
    )
    history.reopenings.append(reopened)
    scar.issuance_history = history.model_dump(mode="json")
    scar.closed_date = None
    scar.resolution_summary = None
    _audit(db, scar, actor, "REOPEN_FORMAL_CLOSEOUT", reopened.model_dump(mode="json"))
