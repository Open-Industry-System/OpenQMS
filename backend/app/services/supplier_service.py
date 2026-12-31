import asyncio
import uuid
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import Integer, cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import RequestScope
from app.core.factory_scope import authorize_object
from app.core.permissions import Module
from app.models.audit import AuditLog
from app.models.audit_plan import AuditPlan
from app.models.factory import Factory
from app.models.supplier import Supplier, SupplierCertification, SupplierEvaluation, SupplierSCAR
from app.models.supplier_shared_profile import SupplierSharedProfile
from app.schemas.supplier import (
    SupplierAdmissionRequest, SupplierEligibilityQuery, SupplierEvaluationCreate, SupplierEvaluationDecision,
    SupplierReinstatementRequest, SupplierSelectionRequest, SupplierSuspensionRequest,
)
from app.services import supplier_admission_service


def supplier_scope_filters(
    factory_id: uuid.UUID | None = None,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_line_codes: list[str] | None = None,
) -> list:
    filters = []
    if factory_id is not None:
        filters.append(Supplier.factory_id == factory_id)
    if allowed_factory_ids is not None:
        filters.append(Supplier.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        filters.append(Supplier.product_scope.in_(allowed_product_line_codes))
    return filters


def effective_supplier_evaluation():
    return func.coalesce(SupplierEvaluation.review_data["status"].astext, "legacy").in_(("legacy", "approved"))


# ─── Numbering generator ───

async def _lock_factory_for_creation(db: AsyncSession, factory_id: uuid.UUID) -> None:
    await db.scalar(select(Factory.id).where(Factory.id == factory_id).with_for_update(key_share=True))


async def _generate_supplier_no(db: AsyncSession, year: int, factory_id: uuid.UUID) -> str:
    prefix = f"SUP-{year}-"
    number = await db.scalar(select(func.max(cast(func.substr(Supplier.supplier_no, len(prefix) + 1), Integer))).where(
        Supplier.factory_id == factory_id, Supplier.supplier_no.op("~")(f"^{prefix}[0-9]+$"),
    ))
    return f"{prefix}{(number or 0) + 1:03d}"


# ─── Scoring formula ───

def _calculate_evaluation(
    quality_score: float,
    delivery_score: float,
    service_score: float,
    capa_count: int,
    finding_count: int,
    premium_freight_count: int = 0,
    customer_disruption_count: int = 0,
) -> tuple[float, float, float, float, float, float, str]:
    base = quality_score * 0.35 + delivery_score * 0.30 + service_score * 0.15
    capa_penalty = min(capa_count * 2, 10)
    finding_penalty = min(finding_count * 3, 10)
    premium_freight_penalty = min(premium_freight_count * 5, 10)
    customer_disruption_penalty = min(customer_disruption_count * 5, 10)
    total_score = max(0.0, base - capa_penalty - finding_penalty - premium_freight_penalty - customer_disruption_penalty)

    if total_score >= 72:
        grade = "A"
    elif total_score >= 60:
        grade = "B"
    elif total_score >= 48:
        grade = "C"
    else:
        grade = "D"

    return base, capa_penalty, finding_penalty, premium_freight_penalty, customer_disruption_penalty, total_score, grade


# ─── State machine ───

VALID_TRANSITIONS = {
    "pending_review": {"approve": "audit_required", "reject": "rejected"},
    "audit_required": {"confirm_approved": "approved", "reject": "rejected"},
    "approved": {"suspend": "suspended"},
    "suspended": {"reinstate": "approved"},
    "rejected": {},
}


def _transition_status(current: str, action: str) -> str:
    transitions = VALID_TRANSITIONS.get(current, {})
    if action not in transitions:
        raise ValueError(
            f"invalid action '{action}' for supplier in status '{current}'"
        )
    return transitions[action]


def evaluation_rule_version(evaluation: SupplierEvaluation | None) -> str | None:
    if evaluation is None:
        return None
    version = (evaluation.review_data or {}).get("rule_version")
    if version:
        return version
    *_, total, grade = _calculate_evaluation(
        evaluation.quality_score, evaluation.delivery_score, evaluation.service_score,
        evaluation.capa_count, evaluation.finding_count, evaluation.premium_freight_count,
        evaluation.customer_disruption_count,
    )
    if grade == evaluation.grade and abs(total - evaluation.total_score) < 0.005:
        return "SUP-V1"
    return None


# ─── Supplier CRUD ───

async def list_suppliers(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    grade: str | None = None,
    search: str | None = None,
    allowed_product_line_codes: list[str] | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    eligibility: SupplierEligibilityQuery | None = None,
) -> tuple[list[Supplier], int]:
    scope = supplier_scope_filters(factory_id, allowed_factory_ids, allowed_product_line_codes)
    supply_filters = supplier_admission_service.eligibility_filters(eligibility) if eligibility else []
    scope.extend(supply_filters)
    query = select(Supplier).where(*scope)
    count_query = select(func.count()).select_from(Supplier).where(*scope)

    if status and not (status == "approved" and supply_filters):
        query = query.where(Supplier.status == status)
        count_query = count_query.where(Supplier.status == status)
    if search:
        pattern = f"%{search}%"
        search_filter = Supplier.name.like(pattern) | Supplier.short_name.like(pattern) | Supplier.supplier_no.like(pattern)
        query = query.where(search_filter)
        count_query = count_query.where(search_filter)
    if grade:
        # Filter by latest evaluation grade — join subquery for latest eval per supplier
        subq = (
            select(SupplierEvaluation.supplier_id, SupplierEvaluation.grade)
            .where(effective_supplier_evaluation())
            .distinct(SupplierEvaluation.supplier_id)
            .order_by(SupplierEvaluation.supplier_id, SupplierEvaluation.created_at.desc())
            .subquery()
        )
        query = query.join(subq, Supplier.supplier_id == subq.c.supplier_id).where(
            subq.c.grade == grade
        )
        count_query = count_query.join(subq, Supplier.supplier_id == subq.c.supplier_id).where(
            subq.c.grade == grade
        )

    query = query.order_by(Supplier.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = result.scalars().all()

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    return list(items), total


async def export_suppliers_excel(
    db: AsyncSession,
    status: str | None = None,
    grade: str | None = None,
    search: str | None = None,
    allowed_product_line_codes: list[str] | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    eligibility: SupplierEligibilityQuery | None = None,
) -> bytes:
    from app.services.excel_jobs import write_workbook
    from app.utils.excel import MAX_EXPORT_ROWS
    items, _ = await list_suppliers(
        db, page=1, page_size=MAX_EXPORT_ROWS, status=status, grade=grade, search=search,
        allowed_product_line_codes=allowed_product_line_codes, factory_id=factory_id,
        allowed_factory_ids=allowed_factory_ids,
        eligibility=eligibility,
    )
    factory_names = dict((await db.execute(select(Factory.id, Factory.name).where(
        Factory.id.in_({item.factory_id for item in items}),
    ))).all())
    headers = [
        "供应商编号", "名称", "简称", "联系人", "电话", "邮箱", "地址", "供货范围", "状态", "创建时间",
        "制造地点", "收货工厂", "产品线", "物料", "物料版本", "生效日期", "有效期至", "批准单号", "审批人", "适用客户",
    ]
    rows = [headers]
    for index, s in enumerate(items):
        if index and index % 128 == 0:
            await asyncio.sleep(0)
        scope, approval = s.approval_scope or {}, s.approval or {}
        display_status = {"approved": "已批准" if approval else "历史档案",
                          "suspended": "已暂停", "rejected": "已驳回",
                          "pending_review": "待审核", "audit_required": "待准入"}.get(s.status, s.status)
        rows.append([
            s.supplier_no, s.name, s.short_name,
            s.contact_name or "", s.contact_phone or "", s.contact_email or "",
            s.address or "", s.product_scope or "",
            display_status, s.created_at.strftime("%Y-%m-%d %H:%M") if s.created_at else "",
            scope.get("manufacturing_site", s.manufacturing_site), factory_names.get(s.factory_id), s.product_scope,
            scope.get("part_no"), scope.get("part_revision"), scope.get("effective_from"), scope.get("effective_to"),
            approval.get("approval_no"), approval.get("approver"), scope.get("customer_name"),
        ])
    return await write_workbook({"供应商": rows})


async def bulk_import_suppliers(
    db: AsyncSession,
    rows: list[dict],
    user_id: uuid.UUID,
    *,
    factory_id: uuid.UUID,
) -> "ImportResult":  # noqa: F821
    from app.utils.excel import MAX_IMPORT_ROWS, ImportResult
    from app.utils.excel import ImportError as ExcelImportError

    if len(rows) > MAX_IMPORT_ROWS:
        return ImportResult(0, [ExcelImportError(0, "", f"导入行数超过上限 {MAX_IMPORT_ROWS}")])

    if not rows:
        return ImportResult(0, [ExcelImportError(0, "", "没有可导入的数据行")])

    def identity(name: str, address: str | None) -> tuple[str, str]:
        return (" ".join(name.split()).casefold(), " ".join((address or "").split()).casefold())

    await _lock_factory_for_creation(db, factory_id)
    existing = await db.execute(select(Supplier.name, Supplier.address).where(Supplier.factory_id == factory_id))
    known = {identity(name, address) for name, address in existing}
    errors = []
    count = 0
    year = datetime.now().year
    for row in rows:
        row_no = row["_row"]
        name = str(row.get("name") or "").strip()
        short = str(row.get("short_name") or "").strip()
        address = row.get("address")
        if not name or not short:
            errors.append(ExcelImportError(row_no, "name" if not name else "short_name", "名称和简称均为必填项"))
            continue
        key = identity(name, address)
        if key in known:
            errors.append(ExcelImportError(row_no, "name", "同名主体和制造地点已登记，请核对原档案"))
            continue
        supplier_no = await _generate_supplier_no(db, year, factory_id)
        supplier = Supplier(
            supplier_no=supplier_no, name=name, short_name=short, factory_id=factory_id,
            contact_name=row.get("contact_name"), contact_phone=row.get("contact_phone"),
            contact_email=row.get("contact_email"), address=address,
            product_scope=row.get("product_scope"), status="pending_review", created_by=user_id,
        )
        try:
            async with db.begin_nested():
                db.add(supplier)
                await db.flush()
                db.add(AuditLog(
                    table_name="suppliers", record_id=supplier.supplier_id, action="CREATE",
                    changed_fields={"supplier_no": supplier_no, "name": name, "import_row": row_no},
                    operated_by=user_id, factory_id=factory_id,
                ))
        except IntegrityError:
            errors.append(ExcelImportError(row_no, "", "档案写入冲突，请核对数据"))
            continue
        known.add(key)
        count += 1
    await db.commit()
    return ImportResult(count, errors)


async def get_supplier(db: AsyncSession, supplier_id: uuid.UUID, *, for_update: bool = False) -> Supplier | None:
    if for_update:
        query = select(Supplier).where(Supplier.supplier_id == supplier_id)
        return await db.scalar(query.with_for_update(of=Supplier).execution_options(populate_existing=True))
    return await db.get(Supplier, supplier_id)


async def create_supplier(
    db: AsyncSession,
    name: str,
    short_name: str,
    contact_name: str | None,
    contact_phone: str | None,
    contact_email: str | None,
    address: str | None,
    product_scope: str | None,
    user_id: uuid.UUID,
    *,
    factory_id: uuid.UUID,
    unified_credit_code: str | None = None,
    external_supplier_code: str | None = None,
    manufacturing_site: str | None = None,
) -> Supplier:
    year = datetime.now().year
    await _lock_factory_for_creation(db, factory_id)
    supplier_no = await _generate_supplier_no(db, year, factory_id)
    shared_id = None
    credit_code = unified_credit_code.strip().upper() if unified_credit_code else None
    if credit_code:
        shared_id = await db.scalar(insert(SupplierSharedProfile).values(
            unified_credit_code=credit_code, name=name,
        ).on_conflict_do_nothing(index_elements=[SupplierSharedProfile.unified_credit_code]).returning(SupplierSharedProfile.id))
        if shared_id is None:
            shared_id = await db.scalar(select(SupplierSharedProfile.id).where(SupplierSharedProfile.unified_credit_code == credit_code))

    supplier = Supplier(
        supplier_no=supplier_no,
        factory_id=factory_id,
        shared_profile_id=shared_id,
        name=name,
        short_name=short_name,
        contact_name=contact_name,
        contact_phone=contact_phone,
        contact_email=contact_email,
        address=address,
        manufacturing_site=(manufacturing_site or "").strip() or None,
        external_supplier_code=(external_supplier_code or "").strip() or None,
        product_scope=product_scope,
        status="pending_review",
        created_by=user_id,
    )
    db.add(supplier)
    await db.flush()

    audit_log = AuditLog(
        table_name="suppliers",
        record_id=supplier.supplier_id,
        action="CREATE",
        changed_fields={
            "supplier_no": supplier_no,
            "name": name,
            "short_name": short_name,
            "contact_name": contact_name,
            "contact_phone": contact_phone,
            "contact_email": contact_email,
            "address": address,
            "manufacturing_site": supplier.manufacturing_site,
            "external_supplier_code": supplier.external_supplier_code,
            "shared_profile_id": str(shared_id) if shared_id else None,
            "product_scope": product_scope,
            "status": "pending_review",
        },
        operated_by=user_id,
        factory_id=factory_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to create supplier: {e}")
    await db.refresh(supplier)
    return supplier


async def require_supplier_plan(
    db: AsyncSession, scope: RequestScope, supplier: Supplier, plan_id: uuid.UUID, line: str | None,
) -> None:
    # Keep the plan's scope stable until the supplier update commits.
    plan = await authorize_object(db, scope, AuditPlan, plan_id, Module.AUDIT, lock=True)
    if (plan.audit_category != "supplier" or plan.factory_id != supplier.factory_id
            or not line or plan.product_line_code != line):
        raise HTTPException(404, "对象不存在")


async def update_supplier(
    db: AsyncSession,
    supplier: Supplier,
    name: str | None,
    short_name: str | None,
    contact_name: str | None,
    contact_phone: str | None,
    contact_email: str | None,
    address: str | None,
    product_scope: str | None,
    audit_plan_id: uuid.UUID | None,
    scope: RequestScope,
    *,
    clear_audit_plan: bool = False,
    manufacturing_site: str | None = None,
    change_reason: str | None = None,
) -> Supplier:
    changed = {}
    user_id = scope.user.user_id
    # For an approved supplier a requested line is only a pending change.
    # Moving a draft must not silently carry an incompatible plan to its new line.
    line = supplier.product_scope
    if product_scope is not None and supplier.status not in {"approved", "suspended"}:
        line = product_scope
    if audit_plan_id is not None:
        await require_supplier_plan(db, scope, supplier, audit_plan_id, line)
    elif not clear_audit_plan and supplier.audit_plan_id and line != supplier.product_scope:
        await require_supplier_plan(db, scope, supplier, supplier.audit_plan_id, line)

    protected = {
        key: {"before": getattr(supplier, key), "after": value}
        for key, value in {"address": address, "product_scope": product_scope,
                           "manufacturing_site": manufacturing_site}.items()
        if value is not None and value != getattr(supplier, key)
    }
    if protected and supplier.status in {"approved", "suspended"}:
        if not change_reason:
            raise ValueError("请填写供货范围变更原因")
        pending = {
            "fields": protected, "reason": change_reason, "requested_by": str(user_id),
            "requested_at": datetime.now(UTC).isoformat(), "status": "pending_review",
        }
        if not any(item["fields"] == protected and item["reason"] == change_reason for item in supplier.pending_changes):
            supplier.admission_data = (supplier.admission_data or {}) | {
                "pending_changes": [*supplier.pending_changes, pending],
            }
            changed["pending_change"] = pending
        address = product_scope = manufacturing_site = None
    if manufacturing_site is not None and manufacturing_site != supplier.manufacturing_site:
        changed["manufacturing_site"] = {"before": supplier.manufacturing_site, "after": manufacturing_site}
        supplier.manufacturing_site = manufacturing_site
    if name is not None and name != supplier.name:
        changed["name"] = {"before": supplier.name, "after": name}
        supplier.name = name
    if short_name is not None and short_name != supplier.short_name:
        changed["short_name"] = {"before": supplier.short_name, "after": short_name}
        supplier.short_name = short_name
    if contact_name is not None and contact_name != supplier.contact_name:
        changed["contact_name"] = {"before": supplier.contact_name, "after": contact_name}
        supplier.contact_name = contact_name
    if contact_phone is not None and contact_phone != supplier.contact_phone:
        changed["contact_phone"] = {"before": supplier.contact_phone, "after": contact_phone}
        supplier.contact_phone = contact_phone
    if contact_email is not None and contact_email != supplier.contact_email:
        changed["contact_email"] = {"before": supplier.contact_email, "after": contact_email}
        supplier.contact_email = contact_email
    if address is not None and address != supplier.address:
        changed["address"] = {"before": supplier.address, "after": address}
        supplier.address = address
    if product_scope is not None and product_scope != supplier.product_scope:
        changed["product_scope"] = {"before": supplier.product_scope, "after": product_scope}
        supplier.product_scope = product_scope
    if (audit_plan_id is not None or clear_audit_plan) and audit_plan_id != supplier.audit_plan_id:
        changed["audit_plan_id"] = {
            "before": str(supplier.audit_plan_id) if supplier.audit_plan_id else None,
            "after": str(audit_plan_id) if audit_plan_id else None,
        }
        supplier.audit_plan_id = audit_plan_id

    if not changed:
        return supplier

    audit_log = AuditLog(
        table_name="suppliers",
        record_id=supplier.supplier_id,
        action="UPDATE",
        changed_fields=changed,
        operated_by=user_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to update supplier: {e}")
    await db.refresh(supplier)
    return supplier


async def delete_supplier(
    db: AsyncSession,
    supplier: Supplier,
    user_id: uuid.UUID,
) -> None:
    audit_log = AuditLog(
        table_name="suppliers",
        record_id=supplier.supplier_id,
        action="DELETE",
        changed_fields={"supplier_no": supplier.supplier_no, "name": supplier.name},
        operated_by=user_id,
    )
    db.add(audit_log)
    await db.delete(supplier)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to delete supplier: {e}")


# ─── State transitions ───

async def transition_supplier(
    db: AsyncSession,
    supplier: Supplier,
    action: str,
    user_id: uuid.UUID,
    reason: str | None = None,
    *,
    expected_updated_at: datetime | None = None,
    evidence: SupplierSelectionRequest | SupplierAdmissionRequest | SupplierSuspensionRequest | SupplierReinstatementRequest | None = None,
) -> Supplier:
    if expected_updated_at is not None and supplier.updated_at != expected_updated_at:
        raise ValueError("供应商档案已更新，请刷新后重新审批")
    if action in ("reject", "suspend") and not (reason or "").strip():
        raise ValueError("请填写审批或暂停原因")
    new_status = _transition_status(supplier.status, action)
    old_status = supplier.status

    evidence_update = {}
    if action == "approve":
        evidence_update["selection_required"] = True
        if isinstance(evidence, SupplierSelectionRequest):
            evidence_update["selection"] = supplier_admission_service.record_selection(supplier, evidence, user_id)
    if action == "confirm_approved":
        if not isinstance(evidence, SupplierAdmissionRequest):
            raise ValueError("正式准入须提交批准范围和审核依据")
        evidence_update["approval"] = await supplier_admission_service.record_approval(db, supplier, evidence, user_id)
        if evidence_update["approval"]["audit"]:
            supplier.audit_plan_id = uuid.UUID(evidence_update["approval"]["audit"]["id"])
    if action == "suspend":
        if isinstance(evidence, SupplierSuspensionRequest):
            evidence_update["suspension"] = supplier_admission_service.record_suspension(
                supplier, evidence, user_id, reason or "",
            )
        elif supplier.approval:
            raise ValueError("正式暂停须提交暂停范围、生效时间和在途处置")
    if action == "reinstate":
        if not isinstance(evidence, SupplierReinstatementRequest):
            raise ValueError("恢复供货须提供已关闭的供应商整改单和后续监视安排")
        evidence_update["reinstatement"] = await supplier_admission_service.record_reinstatement(
            db, supplier, evidence, user_id,
        )
    if evidence_update:
        supplier.admission_data = (supplier.admission_data or {}) | evidence_update

    supplier.status = new_status

    if action in ("reject", "suspend"):
        supplier.reject_reason = reason or ""
    else:
        supplier.reject_reason = None

    audit_log = AuditLog(
        table_name="suppliers",
        record_id=supplier.supplier_id,
        action="TRANSITION",
        changed_fields={
            "action": action,
            "status": {"before": old_status, "after": new_status},
            "reason": reason,
            **evidence_update,
        },
        operated_by=user_id,
        factory_id=supplier.factory_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to transition supplier: {e}")
    await db.refresh(supplier)
    return supplier


# ─── Certification CRUD ───

async def list_certifications(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    *,
    factory_id: uuid.UUID,
) -> list[SupplierCertification]:
    result = await db.execute(
        select(SupplierCertification)
        .where(SupplierCertification.supplier_id == supplier_id, SupplierCertification.factory_id == factory_id)
        .order_by(SupplierCertification.created_at.desc())
    )
    return list(result.scalars().all())


async def get_certification(
    db: AsyncSession,
    cert_id: uuid.UUID,
) -> SupplierCertification | None:
    return await db.get(SupplierCertification, cert_id)


async def create_certification(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    cert_type: str,
    cert_no: str,
    issued_by: str | None,
    issue_date: date | None,
    expiry_date: date | None,
    user_id: uuid.UUID,
    *,
    factory_id: uuid.UUID,
    file_url: str | None = None,
    verification: dict | None = None,
) -> SupplierCertification:
    if issue_date and expiry_date and expiry_date < issue_date:
        raise ValueError("证书到期日不能早于签发日")
    cert = SupplierCertification(
        supplier_id=supplier_id,
        factory_id=factory_id,
        cert_type=cert_type,
        cert_no=cert_no,
        issued_by=issued_by,
        issue_date=issue_date,
        expiry_date=expiry_date,
        file_url=file_url,
        verification_data=_certificate_verification({}, verification or {}, user_id),
    )
    db.add(cert)
    await db.flush()

    audit_log = AuditLog(
        table_name="supplier_certifications",
        record_id=cert.cert_id,
        action="CREATE",
        changed_fields={
            "supplier_id": str(supplier_id),
            "cert_type": cert_type,
            "cert_no": cert_no,
            "issued_by": issued_by,
            "issue_date": issue_date.isoformat() if issue_date else None,
            "expiry_date": expiry_date.isoformat() if expiry_date else None,
            "file_url": file_url,
            "verification": cert.verification_data,
        },
        operated_by=user_id,
        factory_id=factory_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to create certification: {e}")
    await db.refresh(cert)
    return cert


async def update_certification(
    db: AsyncSession,
    cert: SupplierCertification,
    cert_type: str | None,
    cert_no: str | None,
    issued_by: str | None,
    issue_date: date | None,
    expiry_date: date | None,
    user_id: uuid.UUID,
    *,
    file_url: str | None = None,
    verification: dict | None = None,
    renewal_of: uuid.UUID | None = None,
) -> SupplierCertification:
    next_issue = issue_date if issue_date is not None else cert.issue_date
    next_expiry = expiry_date if expiry_date is not None else cert.expiry_date
    if next_issue and next_expiry and next_expiry < next_issue:
        raise ValueError("证书到期日不能早于签发日")
    if renewal_of:
        if renewal_of != cert.cert_id or not cert_no or cert_no == cert.cert_no or not (issue_date and expiry_date and file_url):
            raise ValueError("续证须提交新编号、签发日、到期日及新证书附件")
        return await create_certification(
            db, cert.supplier_id, cert_type or cert.cert_type, cert_no, issued_by or cert.issued_by,
            issue_date, expiry_date, user_id, factory_id=cert.factory_id,
            file_url=file_url, verification=(verification or {}) | {"renewal_of": str(renewal_of)},
        )
    current_verification = cert.verification_data or {}
    identity_fields = (
        (cert_no, cert.cert_no), (cert_type, cert.cert_type), (issued_by, cert.issued_by),
        (issue_date, cert.issue_date), (expiry_date, cert.expiry_date), (file_url, cert.file_url),
        *((value, current_verification.get(key)) for key, value in (verification or {}).items()
          if key in {"manufacturing_site", "activity_scope"}),
    )
    if current_verification.get("verification_status") == "verified" and any(
        new is not None and new != old for new, old in identity_fields
    ):
        raise ValueError("保留已核验证书原件，请使用续证新增证书")
    changed = {}

    if cert_type is not None and cert_type != cert.cert_type:
        changed["cert_type"] = {"before": cert.cert_type, "after": cert_type}
        cert.cert_type = cert_type
    if cert_no is not None and cert_no != cert.cert_no:
        changed["cert_no"] = {"before": cert.cert_no, "after": cert_no}
        cert.cert_no = cert_no
    if issued_by is not None and issued_by != cert.issued_by:
        changed["issued_by"] = {"before": cert.issued_by, "after": issued_by}
        cert.issued_by = issued_by
    if issue_date is not None and issue_date != cert.issue_date:
        changed["issue_date"] = {
            "before": cert.issue_date.isoformat() if cert.issue_date else None,
            "after": issue_date.isoformat(),
        }
        cert.issue_date = issue_date
    if expiry_date is not None and expiry_date != cert.expiry_date:
        changed["expiry_date"] = {
            "before": cert.expiry_date.isoformat() if cert.expiry_date else None,
            "after": expiry_date.isoformat(),
        }
        cert.expiry_date = expiry_date
    if file_url is not None and file_url != cert.file_url:
        changed["file_url"] = {"before": cert.file_url, "after": file_url}
        cert.file_url = file_url
    if verification:
        next_verification = _certificate_verification(current_verification, verification, user_id)
        if next_verification != current_verification:
            changed["verification"] = {"before": current_verification, "after": next_verification}
            cert.verification_data = next_verification

    if not changed:
        return cert

    audit_log = AuditLog(
        table_name="supplier_certifications",
        record_id=cert.cert_id,
        action="UPDATE",
        changed_fields=changed,
        operated_by=user_id,
    )
    db.add(audit_log)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to update certification: {e}")
    await db.refresh(cert)
    return cert


def _certificate_verification(current: dict, update: dict, user_id: uuid.UUID) -> dict:
    if all(current.get(key) == value for key, value in update.items()):
        return current
    result = current | update
    if update.get("verification_status") in {"verified", "revoked"}:
        result.update(verification_by=str(user_id), verification_at=datetime.now(UTC).isoformat())
    return result


async def delete_certification(
    db: AsyncSession,
    cert: SupplierCertification,
    user_id: uuid.UUID,
) -> None:
    if (cert.verification_data or {}).get("verification_status") in {"verified", "revoked"}:
        raise ValueError("已核验或撤销的证书须保留供历史追溯")
    audit_log = AuditLog(
        table_name="supplier_certifications",
        record_id=cert.cert_id,
        action="DELETE",
        changed_fields={"cert_type": cert.cert_type, "cert_no": cert.cert_no},
        operated_by=user_id,
    )
    db.add(audit_log)
    await db.delete(cert)

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise ValueError(f"failed to delete certification: {e}")


# ─── Evaluation CRUD ───

async def list_evaluations(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    *,
    factory_id: uuid.UUID,
) -> list[SupplierEvaluation]:
    result = await db.execute(
        select(SupplierEvaluation)
        .where(SupplierEvaluation.supplier_id == supplier_id, SupplierEvaluation.factory_id == factory_id)
        .order_by(SupplierEvaluation.created_at.desc())
    )
    return list(result.scalars().all())


async def get_evaluation(
    db: AsyncSession,
    eval_id: uuid.UUID,
) -> SupplierEvaluation | None:
    return await db.get(SupplierEvaluation, eval_id)


async def _penalty_evidence(db: AsyncSession, supplier: Supplier, request: SupplierEvaluationCreate) -> list[dict]:
    from app.models.iqc_inspection import IqcInspection

    sources = {"iqc": IqcInspection, "scar": SupplierSCAR}
    scope = (supplier.supplier_id, supplier.factory_id, supplier.product_scope)
    accounted_ids = set()
    accounted_sources = set()
    totals = {"customer_disruption": 0, "premium_freight": 0}
    decisions = []
    for event in request.penalty_events or []:
        source = await db.get(sources[event.source_type], event.source_id)
        if (
            source is None or (source.supplier_id, source.factory_id, source.product_line_code) != scope
            or source.status == "draft"
        ):
            raise ValueError("扣分事件须引用同范围的已登记检验或供应商整改")
        source_key = (event.source_type, event.source_id)
        if isinstance(source, SupplierSCAR) and source.source_type == "iqc" and source.source_id:
            source_key = ("iqc", source.source_id)
        identity = (event.kind, event.event_id)
        evidence_key = (event.kind, *source_key)
        if identity in accounted_ids or evidence_key in accounted_sources:
            continue
        assigned = 0
        if event.status == "confirmed":
            if event.kind != "premium_freight" or request.premium_freight_enabled:
                assigned = min(5, 10 - totals[event.kind])
                totals[event.kind] += assigned
            accounted_ids.add(identity)
            accounted_sources.add(evidence_key)
        decisions.append(event.model_dump(mode="json") | {"deduction": assigned})
    return decisions


async def create_evaluation(
    db: AsyncSession,
    supplier: Supplier,
    request: SupplierEvaluationCreate,
    user_id: uuid.UUID,
) -> SupplierEvaluation:
    from app.models.iqc_inspection import IqcInspection

    if request.eval_type == "event":
        source_model = {"iqc": IqcInspection, "scar": SupplierSCAR}.get(request.source_type)
        if source_model is None or request.source_id is None:
            raise ValueError("事件评价须关联原来料异常或 SCAR")
        source = await db.get(source_model, request.source_id)
        if source is None or (
            source.supplier_id, source.factory_id, source.product_line_code,
        ) != (supplier.supplier_id, supplier.factory_id, supplier.product_scope):
            raise ValueError("事件来源与供应商、接收工厂或产品线不一致")
        if isinstance(source, IqcInspection) and (
            source.status not in {"judged", "closed", "completed"} or source.inspection_result not in {"reject", "rejected", "concession"}
        ):
            raise ValueError("来料事件须引用有正式异常结论的检验")
        if isinstance(source, SupplierSCAR) and source.status == "draft":
            raise ValueError("事件评价须引用正式发出的 SCAR")
    elif request.source_type or request.source_id:
        raise ValueError("异常来源应登记为事件评价")

    payload = request.model_dump(mode="json", exclude={"idempotency_key", "approved"})
    query = select(SupplierEvaluation).where(
        SupplierEvaluation.supplier_id == supplier.supplier_id, SupplierEvaluation.factory_id == supplier.factory_id,
    )
    if request.idempotency_key:
        previous = await db.scalar(query.where(SupplierEvaluation.review_data["request_key"].astext == request.idempotency_key))
        if previous:
            saved = previous.review_data.get("request", {})
            if previous.evaluated_by != user_id or (
                {"premium_freight_enabled": True, "penalty_events": None, "next_action": None} | saved
            ) != payload:
                raise ValueError("评价请求编号已用于其他内容")
            return previous
    if request.eval_type == "event":
        query = query.where(
            SupplierEvaluation.eval_type == "event",
            SupplierEvaluation.review_data["source_type"].astext == request.source_type,
            SupplierEvaluation.review_data["source_id"].astext == str(request.source_id),
        )
    else:
        query = query.where(
            SupplierEvaluation.eval_type == request.eval_type,
            SupplierEvaluation.eval_period == request.eval_period,
        )
    duplicate = await db.scalar(query.where(SupplierEvaluation.review_data["status"].astext.in_(("draft", "pending_review"))).limit(1))
    if duplicate:
        raise ValueError("同一期或同一事件已有在办评价")

    counts = {name: getattr(request, name) or 0 for name in (
        "capa_count", "finding_count", "premium_freight_count", "customer_disruption_count",
    )}
    penalty_details = await _penalty_evidence(db, supplier, request)
    if request.penalty_events is not None:
        for kind in ("customer_disruption", "premium_freight"):
            counts[f"{kind}_count"] = len({
                row["event_id"] for row in penalty_details
                if row["kind"] == kind and row["status"] == "confirmed"
            })
    if not request.premium_freight_enabled:
        counts["premium_freight_count"] = 0
    _, capa_penalty, finding_penalty, freight_penalty, disruption_penalty, total_score, grade = _calculate_evaluation(
        request.quality_score, request.delivery_score, request.service_score, **counts,
    )
    now = datetime.now(UTC)
    submitted = request.status == "pending_review"
    evaluation = SupplierEvaluation(
        supplier_id=supplier.supplier_id,
        factory_id=supplier.factory_id,
        eval_period=request.eval_period,
        eval_type=request.eval_type,
        quality_score=request.quality_score,
        delivery_score=request.delivery_score,
        service_score=request.service_score,
        **counts,
        capa_penalty=capa_penalty,
        finding_penalty=finding_penalty,
        premium_freight_penalty=freight_penalty,
        customer_disruption_penalty=disruption_penalty,
        total_score=total_score,
        grade=grade,
        notes=request.notes,
        evaluated_by=user_id,
        review_data={
            "status": request.status, "rule_version": request.rule_version, "version": 1,
            "source_type": request.source_type, "source_id": str(request.source_id) if request.source_id else None,
            "request_key": request.idempotency_key, "request": payload,
            "next_action": request.next_action,
            "penalty_events": payload["penalty_events"], "penalty_details": penalty_details,
            "review_history": [{"action": "submit", "actor_id": str(user_id), "decided_at": now.isoformat()}] if submitted else [],
        },
    )
    db.add(evaluation)
    await db.flush()

    db.add(AuditLog(
        table_name="supplier_evaluations",
        record_id=evaluation.eval_id,
        action="SUBMIT" if submitted else "CREATE",
        changed_fields={
            "supplier_id": str(supplier.supplier_id),
            "input": payload,
            "capa_penalty": capa_penalty,
            "finding_penalty": finding_penalty,
            "premium_freight_penalty": freight_penalty,
            "customer_disruption_penalty": disruption_penalty,
            "total_score": total_score,
            "grade": grade,
        },
        operated_by=user_id,
        factory_id=supplier.factory_id,
    ))
    await db.commit()
    await db.refresh(evaluation)
    return evaluation


async def decide_evaluation(
    db: AsyncSession, evaluation: SupplierEvaluation, request: SupplierEvaluationDecision, actor: uuid.UUID,
) -> SupplierEvaluation:
    review = evaluation.review_data
    from_status, to_status = {
        "submit": ("draft", "pending_review"), "approve": ("pending_review", "approved"),
        "return": ("pending_review", "returned"),
    }[request.action]
    if not review or review["version"] != request.version or review["status"] != from_status:
        raise ValueError("评价状态或版本已更新，请刷新后操作")
    reason = (request.reason or "").strip() or None
    if request.action == "return" and reason is None:
        raise ValueError("请填写退回原因")
    version = request.version + 1
    decision = {
        "action": request.action, "actor_id": str(actor), "decided_at": datetime.now(UTC).isoformat(), "reason": reason,
    }
    evaluation.review_data = {
        **review, "status": to_status, "version": version, "review_history": [*review["review_history"], decision],
    }
    db.add(AuditLog(
        table_name="supplier_evaluations", record_id=evaluation.eval_id, factory_id=evaluation.factory_id,
        action=f"EVALUATION_{request.action.upper()}", operated_by=actor, changed_fields={
            **decision, "version": version, "status": to_status,
        },
    ))
    await db.commit()
    await db.refresh(evaluation)
    return evaluation


# ─── Stats ───

async def get_supplier_stats(
    db: AsyncSession, factory_id: uuid.UUID | None = None, allowed_product_line_codes: list[str] | None = None,
    allowed_factory_ids: list[uuid.UUID] | None = None,
) -> dict:
    from sqlalchemy import case

    scope = supplier_scope_filters(factory_id, allowed_factory_ids, allowed_product_line_codes)
    base_query = select(
        func.count().label("total_count"),
        func.count(case((Supplier.status == "pending_review", 1))).label("pending_review_count"),
        func.count(case((Supplier.status == "approved", 1))).label("approved_count"),
    ).select_from(Supplier).where(*scope)
    result = await db.execute(base_query)
    row = result.one()

    today = date.today()
    cert_query = select(func.count()).select_from(SupplierCertification).join(Supplier, (
        (SupplierCertification.supplier_id == Supplier.supplier_id)
        & (SupplierCertification.factory_id == Supplier.factory_id)
    )).where(
        SupplierCertification.expiry_date >= today,
        SupplierCertification.expiry_date <= today + timedelta(days=30),
        *scope,
    )
    expiry_result = await db.execute(cert_query)
    cert_expiry_30d_count = expiry_result.scalar() or 0

    return {
        "total_count": row.total_count,
        "pending_review_count": row.pending_review_count,
        "approved_count": row.approved_count,
        "cert_expiry_30d_count": cert_expiry_30d_count,
    }


# ─── Expiry alerts ───

async def get_expiry_alerts(
    db: AsyncSession, days: int = 90, factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None, allowed_factory_ids: list[uuid.UUID] | None = None,
) -> list[dict]:
    today = date.today()
    cutoff = today + timedelta(days=days)

    query = (
        select(
            SupplierCertification.cert_id,
            SupplierCertification.supplier_id,
            Supplier.name.label("supplier_name"),
            Supplier.short_name.label("supplier_short_name"),
            SupplierCertification.cert_type,
            SupplierCertification.cert_no,
            SupplierCertification.expiry_date,
        )
        .join(Supplier, (SupplierCertification.supplier_id == Supplier.supplier_id)
              & (SupplierCertification.factory_id == Supplier.factory_id))
        .where(
            SupplierCertification.expiry_date >= today,
            SupplierCertification.expiry_date <= cutoff,
            *supplier_scope_filters(factory_id, allowed_factory_ids, allowed_product_line_codes),
        )
        .order_by(SupplierCertification.expiry_date.asc())
    )
    result = await db.execute(query)

    rows = result.all()
    alerts = []
    for row in rows:
        days_remaining = (row.expiry_date - today).days
        alerts.append({
            "cert_id": row.cert_id,
            "supplier_id": row.supplier_id,
            "supplier_name": row.supplier_name,
            "supplier_short_name": row.supplier_short_name,
            "cert_type": row.cert_type,
            "cert_no": row.cert_no,
            "expiry_date": row.expiry_date,
            "days_remaining": days_remaining,
        })

    return alerts


async def get_supplier_related(
    db: AsyncSession, supplier: Supplier, *, allowed_product_line_codes: list[str] | None = None,
) -> dict:
    from app.models.customer_quality import CustomerComplaint
    from app.models.iqc_inspection import IqcInspection
    from app.models.supplier import SupplierSCAR

    async def related(model, *filters):
        query = select(model).where(
            model.supplier_id == supplier.supplier_id, model.factory_id == supplier.factory_id, *filters,
        )
        if allowed_product_line_codes is not None:
            query = query.where(model.product_line_code.in_(allowed_product_line_codes))
        return (await db.scalars(query)).all()

    complaints = await related(CustomerComplaint)
    iqc_rejects = await related(IqcInspection, IqcInspection.inspection_result.in_(("reject", "rejected")))
    scars = await related(SupplierSCAR)

    return {
        "complaints": [
            {"id": str(c.complaint_id), "no": c.complaint_no, "status": c.status}
            for c in complaints
        ],
        "iqc_rejects": [
            {"id": str(i.inspection_id), "no": i.inspection_no, "result": i.inspection_result}
            for i in iqc_rejects
        ],
        "scars": [
            {"id": str(s.scar_id), "no": s.scar_no, "status": s.status}
            for s in scars
        ],
    }
