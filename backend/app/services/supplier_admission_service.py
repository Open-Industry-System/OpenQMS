"""Validate and record the evidence behind an authorized supply decision."""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, String, cast, column, exists, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierCertification, SupplierPPAPSubmission, SupplierSCAR
from app.models.user import User
from app.schemas.supplier import (
    SupplierAdmissionRequest,
    SupplierEligibilityQuery,
    SupplierReinstatementRequest,
    SupplierRequiredCertification,
    SupplierSelectionRequest,
    SupplierSupplyScope,
    SupplierSuspensionRequest,
)
from app.services import scar_effectiveness_service, scar_issuance_service
from app.services.iqc_inventory_service import has_amended_inspection


def eligibility_filters(query: SupplierEligibilityQuery) -> list:
    values = query.model_dump(mode="json", exclude_none=True)
    if not values:
        return []
    as_of = values.pop("as_of", None)
    effective = as_of or date.today().isoformat()
    values.pop("usage", None)
    scope = Supplier.admission_data["approval"]["scope"]
    suspension_at = Supplier.admission_data["suspension"]["effective_at"].astext
    pause_not_started = suspension_at > f"{effective}T23:59:59" if as_of else (
        cast(suspension_at, DateTime(timezone=True)) > datetime.now(UTC)
    )
    required = func.jsonb_array_elements(Supplier.admission_data["approval"]["certifications"]).table_valued(
        column("value", JSONB),
    )
    available = exists(select(SupplierCertification.cert_id).where(
        SupplierCertification.supplier_id == Supplier.supplier_id,
        SupplierCertification.factory_id == Supplier.factory_id,
        cast(SupplierCertification.cert_id, String) == required.c.value["id"].astext,
        SupplierCertification.issue_date <= date.fromisoformat(effective),
        SupplierCertification.expiry_date >= date.fromisoformat(effective),
        SupplierCertification.verification_data["verification_status"].astext == "verified",
        SupplierCertification.verification_data["manufacturing_site"].astext == scope["manufacturing_site"].astext,
    ).correlate(Supplier, required))
    return [
        or_(Supplier.status == "approved", (Supplier.status == "suspended") & pause_not_started),
        scope["effective_from"].astext <= effective,
        scope["effective_to"].astext >= effective,
        ~exists(select(1).select_from(required).where(~available).correlate(Supplier)),
        *(scope[key].astext == value for key, value in values.items()),
    ]


def validate_scope(supplier: Supplier, scope: SupplierSupplyScope) -> None:
    if (supplier.factory_id, supplier.product_scope) != (scope.receiving_factory_id, scope.product_line_code):
        raise ValueError("批准范围必须与档案的接收工厂和产品线一致")
    if scope.manufacturing_site != (supplier.manufacturing_site or supplier.address):
        raise ValueError("批准范围必须与档案的制造地点一致")


def record_selection(supplier: Supplier, req: SupplierSelectionRequest, actor: UUID) -> dict:
    validate_scope(supplier, req.approval_scope)
    return req.model_dump(mode="json") | {"reviewed_by": str(actor), "reviewed_at": datetime.now(UTC).isoformat()}


async def _audit_evidence(db: AsyncSession, supplier: Supplier, req: SupplierAdmissionRequest) -> dict | None:
    audit_id = req.audit_plan_id or supplier.audit_plan_id
    if not audit_id and not req.second_party_audit_required:
        return None
    if not audit_id or (supplier.audit_plan_id and audit_id != supplier.audit_plan_id):
        raise ValueError("请选择与当前档案关联的供应商现场审核")
    audit = await db.scalar(select(AuditPlan).where(AuditPlan.audit_id == audit_id).with_for_update())
    scope = req.approval_scope
    if (
        audit is None or audit.status != "completed" or not audit.actual_date
        or audit.audit_category != "supplier"
        or (audit.factory_id, audit.product_line_code) != (supplier.factory_id, supplier.product_scope)
        or not all(value in audit.audit_scope for value in (supplier.name, scope.manufacturing_site, scope.part_no))
    ):
        raise ValueError("现场审核须已完成并覆盖本供应商、实际制造地点和批准物料")
    if await db.scalar(select(AuditFinding.finding_id).where(
        AuditFinding.audit_id == audit_id,
        AuditFinding.finding_type == "major_nc",
        AuditFinding.status != "closed",
    ).limit(1)):
        raise ValueError("现场审核仍有未关闭的严重不符合项")
    return {"id": str(audit_id), "number": audit.plan_no, "scope": audit.audit_scope,
            "completed_on": audit.actual_date.isoformat()}


async def _ppap_evidence(db: AsyncSession, supplier: Supplier, req: SupplierAdmissionRequest) -> dict | None:
    if not req.ppap_submission_id and not req.ppap_required:
        return None
    ppap = await db.scalar(select(SupplierPPAPSubmission).where(
        SupplierPPAPSubmission.submission_id == req.ppap_submission_id,
    ).with_for_update(read=True))
    scope = req.approval_scope
    if (
        ppap is None or ppap.status != "approved" or ppap.submission_direction != "inbound"
        or not ppap.approved_by or not ppap.approved_at
        or (ppap.supplier_id, ppap.factory_id, ppap.product_line_code)
        != (supplier.supplier_id, supplier.factory_id, supplier.product_scope)
        or (ppap.part_no, ppap.drawing_revision, ppap.customer_name)
        != (scope.part_no, scope.part_revision, scope.customer_name)
        or (ppap.review_data or {}).get("manufacturing_site") != scope.manufacturing_site
    ):
        raise ValueError("PPAP 须为已批准且与当前制造来源、物料版本和客户一致的提交")
    return {"id": str(ppap.submission_id), "number": ppap.ppap_no, "submission_revision": ppap.revision,
            "drawing_revision": ppap.drawing_revision, "approved_by": str(ppap.approved_by),
            "approved_at": ppap.approved_at.isoformat(), "manufacturing_site": scope.manufacturing_site}


async def _certification_evidence(db: AsyncSession, supplier: Supplier, req: SupplierAdmissionRequest) -> list[dict]:
    evidence = []
    effective = max(date.today(), req.approval_scope.effective_from)
    for requirement in req.required_certifications:
        cert = await db.get(SupplierCertification, requirement.cert_id)
        verification = (cert.verification_data or {}) if cert else {}
        if (
            cert is None or (cert.supplier_id, cert.factory_id) != (supplier.supplier_id, supplier.factory_id)
            or not cert.issue_date or not cert.expiry_date or not cert.issue_date <= effective <= cert.expiry_date
            or verification.get("verification_status") != "verified"
            or requirement.manufacturing_site != req.approval_scope.manufacturing_site
            or verification.get("manufacturing_site") != requirement.manufacturing_site
            or not verification.get("activity_scope")
            or (requirement.activity_scope and verification["activity_scope"] != requirement.activity_scope)
            or not cert.file_url
        ):
            raise ValueError("必需证书须已核验、有效并覆盖批准的制造地点与活动")
        evidence.append({
            "id": str(cert.cert_id), "number": cert.cert_no, "type": cert.cert_type, "issuer": cert.issued_by,
            "issued_on": cert.issue_date.isoformat(), "expires_on": cert.expiry_date.isoformat(),
            "file_url": cert.file_url, "verification": verification,
        })
    return evidence


async def record_approval(db: AsyncSession, supplier: Supplier, req: SupplierAdmissionRequest, actor: UUID) -> dict:
    validate_scope(supplier, req.approval_scope)
    scope = req.approval_scope.model_dump(mode="json")
    procurement = supplier.admission_data.get("selection")
    if not procurement and req.supplier_selection:
        procurement = record_selection(
            supplier, SupplierSelectionRequest(approval_scope=req.approval_scope, supplier_selection=req.supplier_selection), actor,
        )
    if supplier.admission_data.get("selection_required") and not procurement:
        raise ValueError("正式准入前须记录采购、质量、交付、产能和持续供货核对结论")
    if procurement and procurement["approval_scope"] != scope:
        raise ValueError("批准范围须与选点和供货可行性审查一致")
    if req.customer_directed and not (req.designation_reference and req.designation_contract_ref):
        raise ValueError("客户指定货源须同时保留书面指定和合同适用依据")
    audit = await _audit_evidence(db, supplier, req)
    ppap = await _ppap_evidence(db, supplier, req)
    if audit is None and not req.audit_exemption_ref:
        raise ValueError("第二方审核不适用时须记录依据")
    if ppap is None and not req.ppap_exemption_ref:
        raise ValueError("PPAP 不适用时须记录依据")
    certifications = await _certification_evidence(db, supplier, req)
    signer = await db.get(User, actor)
    return {
        "approval_no": f"SUP-APR-{uuid4().hex.upper()}",
        "scope": scope,
        "approved_by": str(actor),
        "approver": signer.display_name or signer.username,
        "approved_at": datetime.now(UTC).isoformat(),
        "audit": audit,
        "ppap": ppap,
        "selection": procurement,
        "audit_exemption_ref": req.audit_exemption_ref if not audit else None,
        "ppap_exemption_ref": req.ppap_exemption_ref if not ppap else None,
        "certifications": certifications,
        "customer_directed": req.customer_directed,
        "designation_reference": req.designation_reference,
        "designation_contract_ref": req.designation_contract_ref,
    }


def record_suspension(supplier: Supplier, req: SupplierSuspensionRequest, actor: UUID, reason: str) -> dict:
    validate_scope(supplier, req.supply_scope)
    scope = req.supply_scope.model_dump(mode="json")
    if supplier.approval_scope and scope != supplier.approval_scope:
        raise ValueError("暂停范围须对应当前正式批准单")
    return req.model_dump(mode="json") | {
        "reason": reason, "decided_by": str(actor), "decided_at": datetime.now(UTC).isoformat(),
    }


async def record_reinstatement(db: AsyncSession, supplier: Supplier, req: SupplierReinstatementRequest, actor: UUID) -> dict:
    if not supplier.approval:
        raise ValueError("恢复前须有可核对的原供货批准范围")
    scope = SupplierSupplyScope.model_validate(supplier.approval_scope)
    if not scope.effective_from <= date.today() <= scope.effective_to:
        raise ValueError("原供货批准范围已不在有效期内")
    await _certification_evidence(db, supplier, SupplierAdmissionRequest(
        approval_scope=scope,
        required_certifications=[
            SupplierRequiredCertification(
                cert_id=row["id"], manufacturing_site=scope.manufacturing_site,
                activity_scope=row["verification"].get("activity_scope"),
            ) for row in supplier.approval.get("certifications", [])
        ],
    ))
    if await db.scalar(select(SupplierSCAR.scar_id).where(
        SupplierSCAR.supplier_id == supplier.supplier_id, SupplierSCAR.factory_id == supplier.factory_id,
        SupplierSCAR.product_line_code == supplier.product_scope,
        SupplierSCAR.status.not_in(("closed", "cancelled")),
    ).limit(1)):
        raise ValueError("仍有同范围的供应商整改待关闭")
    scar = await db.scalar(select(SupplierSCAR).where(
        SupplierSCAR.scar_id == req.scar_id, SupplierSCAR.supplier_id == supplier.supplier_id,
        SupplierSCAR.factory_id == supplier.factory_id, SupplierSCAR.product_line_code == supplier.product_scope,
    ).with_for_update(read=True))
    if not scar or scar.status != "closed" or not scar.closed_date:
        raise ValueError("恢复前须提供同范围已正式验证关闭的供应商整改单")
    history = scar_issuance_service.history_for(scar)
    closure = history.closures[-1] if history.closures else None
    issue = next((row for row in history.versions if closure and row.version == closure.issued_version), None)
    result = scar_effectiveness_service.current_effectiveness(
        scar_effectiveness_service.verification_history(scar), closure.reply_version if closure else None,
    )
    if not (issue and result and result.result == "passed" and result.plan_version == closure.verification_plan_version):
        raise ValueError("整改单缺少正式发单、验证通过或关闭签核的依据")
    if any(getattr(issue.scope, key) != supplier.approval_scope[key] for key in ("part_no", "part_revision", "manufacturing_site")):
        raise ValueError("整改的制造地点、物料和版本须与当前批准范围一致")
    batch_ids = {batch.inspection_id for batch in result.batches}
    if batch_ids:
        locked = set(await db.scalars(select(IqcInspection.inspection_id).where(
            IqcInspection.inspection_id.in_(batch_ids),
            IqcInspection.supplier_id == supplier.supplier_id,
            IqcInspection.factory_id == supplier.factory_id,
            IqcInspection.product_line_code == supplier.product_scope,
        ).order_by(IqcInspection.inspection_id).with_for_update(read=True)))
        if locked != batch_ids or await has_amended_inspection(db, batch_ids):
            raise ValueError("整改验证引用的来料批次已失效或更正，需要重新验证")
    return req.model_dump(mode="json") | {"scar_no": scar.scar_no, "restored_by": str(actor),
                                        "restored_at": datetime.now(UTC).isoformat(),
                                        "closure_version": closure.version}
