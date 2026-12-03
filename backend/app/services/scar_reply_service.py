import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.factory_scope import (
    get_user_factory_ids,
    get_user_product_line_codes,
    resolve_factory_scope,
    resolve_product_line_scope,
)
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.schemas.scar import SCARReplyEvidenceRef, SCARReplyFeedback, SCARReplyVersion, SCARTransitionRequest


def reply_history(scar: SupplierSCAR) -> list[SCARReplyVersion]:
    if scar.reply_versions:
        return [SCARReplyVersion.model_validate(version) for version in scar.reply_versions]
    if scar.supplier_response:
        return [SCARReplyVersion(version=1, content=scar.supplier_response, provenance="historical_text")]
    return []


def current_reply(scar: SupplierSCAR, expected_version: int | None) -> SCARReplyVersion:
    history = reply_history(scar)
    if not history:
        raise ValueError("没有可复核的供应商回复")
    if expected_version != history[-1].version:
        raise ValueError("供应商回复版本已变更，请刷新后复核当前版本")
    return history[-1]


async def record_reply(
    db: AsyncSession,
    scar: SupplierSCAR,
    request: SCARTransitionRequest,
    recorded_by: uuid.UUID,
) -> SCARReplyVersion:
    content = request.supplier_response or ""
    if not content.strip():
        raise ValueError("供应商回复为必填项")

    history = reply_history(scar)
    if request.source_message_id and any(
        entry.source_message_id == request.source_message_id and entry.channel == request.channel
        for entry in history
    ):
        raise ValueError("该来源的供应商回复已登记")
    previous = history[-1].version if history else None
    version = (previous or 0) + 1
    if request.reply_version not in (None, version) or request.replaces_reply_version != previous:
        raise ValueError("提交基于过期的供应商回复版本，请刷新后重试")

    now = datetime.now(UTC)
    source_fields = (
        request.manufacturing_site, request.supplier_responder, request.received_at,
        request.channel, request.source_message_id, request.evidence_refs,
    )
    has_source = any(source_fields)
    if has_source and not all(source_fields):
        raise ValueError("请完整填写回复人、制造地点、收件时间、渠道、来源编号和原件引用")
    if request.received_at is not None and request.received_at > now:
        raise ValueError("回复收件时间不能晚于当前时间")
    for ref in request.evidence_refs:
        if isinstance(ref, SCARReplyEvidenceRef):
            await _check_attachment_scope(db, scar, ref)

    recorder = await db.get(User, recorded_by)
    revision = SCARReplyVersion(
        version=version, content=content, provenance="manual_record" if has_source else "recorded_text",
        replaces_reply_version=previous,
        recorded_by=recorded_by, recorded_by_name=(recorder.display_name or recorder.username) if recorder else None,
        recorded_at=now, manufacturing_site=request.manufacturing_site,
        supplier_responder=request.supplier_responder, received_at=request.received_at, channel=request.channel,
        source_message_id=request.source_message_id, evidence_refs=request.evidence_refs,
        root_causes=request.root_causes or [],
    )
    scar.reply_versions = [entry.model_dump(mode="json") for entry in [*history, revision]]
    scar.supplier_response = content
    return revision


async def _check_attachment_scope(db: AsyncSession, scar: SupplierSCAR, ref: SCARReplyEvidenceRef) -> None:
    if scar.source_type != "iqc" or ref.source_inspection_id != scar.source_id:
        raise ValueError("附件引用必须对应原来料检验单和批次")
    inspection = await db.get(IqcInspection, ref.source_inspection_id)
    if inspection is None or (
        inspection.supplier_id, inspection.factory_id, inspection.product_line_code, inspection.lot_no,
    ) != (scar.supplier_id, scar.factory_id, scar.product_line_code, ref.lot_no):
        raise ValueError("附件引用必须对应原来料检验单和批次")


async def return_reply(
    db: AsyncSession,
    scar: SupplierSCAR,
    request: SCARTransitionRequest,
    reviewed_by: uuid.UUID,
) -> SCARReplyVersion:
    revision = current_reply(scar, request.reply_version)
    if not (request.reason and request.resubmission_due_at and request.responsible_user_id):
        raise ValueError("退回须填写缺项、补交时间和负责人")
    responsible = await get_responsible_user(db, scar, request.responsible_user_id)
    revision.review_feedback = SCARReplyFeedback(
        reason=request.reason, resubmission_due_at=request.resubmission_due_at,
        responsible_user_id=responsible.user_id, responsible_user_name=responsible.display_name or responsible.username,
        reviewed_by=reviewed_by, reviewed_at=datetime.now(UTC),
    )
    scar.reply_versions = [entry.model_dump(mode="json") for entry in [*reply_history(scar)[:-1], revision]]
    return revision


async def get_responsible_user(db: AsyncSession, scar: SupplierSCAR, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    unavailable = "负责人须为本工厂、本产品线内可办理 SCAR 的启用账号"
    if not user or not user.is_active or await get_user_permission(user, Module.SCAR, db) < PermissionLevel.CREATE:
        raise ValueError(unavailable)

    has_group_admin = await get_user_permission(user, Module.GROUP, db) >= PermissionLevel.ADMIN
    factory = resolve_factory_scope(user, await get_user_factory_ids(user, db), has_group_admin)
    if factory.accessible_factory_ids is not None and scar.factory_id not in factory.accessible_factory_ids:
        raise ValueError(unavailable)
    lines = await get_user_product_line_codes(user, db, [scar.factory_id])
    product_line = resolve_product_line_scope(user, lines, factory)
    if product_line.mode != "ALL" and scar.product_line_code not in (product_line.codes or []):
        raise ValueError(unavailable)
    return user
