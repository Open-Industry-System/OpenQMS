import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.core.deps import RequestScope
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.erp import ERPConnection, ERPPurchaseOrder, ERPSupplier
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.iqc_material import IqcMaterial
from app.models.supplier import Supplier, SupplierSCAR
from app.schemas.iqc import MAX_INSPECTION_ITEMS, MAX_INSPECTION_READINGS, MAX_ITEM_READINGS, IqcJudgmentDocument, IqcJudgmentMeasurementEvidence, IqcReinspectionRequest
from app.services import capa_service, iqc_follow_up_service, iqc_measurement_service, scar_issuance_service, scar_service
from app.services.aql_engine import calculate_aql_plan
from app.services.capa_d4_material import authorize_root
from app.services.capa_legacy_capture import authorize_bound_sources
from app.services.report_budget import ReportBudget, too_large
from app.services.iqc_template_service import template_for_inspection
from app.services.embedding_outbox import enqueue_embedding
from app.services.iqc_inventory_service import has_amended_inspection, has_inventory_history


async def _trigger_risk_eval(supplier_id, product_line_code):
    """Trigger incremental risk evaluation in an independent session."""
    import asyncio

    from app.database import get_tenant_aware_session
    from app.services.supplier_risk.service import evaluate_supplier_risk

    await asyncio.sleep(0.5)  # brief delay to let caller transaction settle
    try:
        async with get_tenant_aware_session() as db:
            await evaluate_supplier_risk(db, supplier_id, product_line_code)
    except Exception:
        logging.getLogger(__name__).exception("Incremental risk eval failed for supplier %s", supplier_id)


# ─── Numbering ───

async def _generate_inspection_no(db: AsyncSession) -> str:
    today = datetime.now(UTC).strftime("%y%m%d")
    prefix = f"IQC-{today}"
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtext(prefix))))
    result = await db.execute(
        select(func.max(cast(func.split_part(IqcInspection.inspection_no, "-", 3), Integer)))
        .where(IqcInspection.inspection_no.op("~")(f"^{prefix}-[0-9]+$"))
    )
    number = (result.scalar() or 0) + 1
    return f"{prefix}-{number:03d}"


# ─── State machine ───

VALID_TRANSITIONS: dict[str, dict[str, str]] = {
    "pending": {"start": "inspecting"},
    "inspecting": {"judge": "judged"},
    "judged": {"close": "closed", "request_reinspect": "pending"},
}


def _transition(current: str, action: str) -> str:
    transitions = VALID_TRANSITIONS.get(current, {})
    if action not in transitions:
        raise ValueError(f"invalid action '{action}' for status '{current}'")
    return transitions[action]


# ─── Inspection CRUD ───

FACTORY_ZONE = ZoneInfo("Asia/Shanghai")


def formal_abnormal_receipt_conditions() -> tuple:
    return (
        IqcInspection.status.in_(["judged", "closed"]),
        IqcInspection.inspection_result.in_(["rejected", "concession"]),
        IqcInspection.parent_inspection_id.is_(None),
    )


def judgment_window_conditions(date_from: date | None, date_to: date | None, as_of: datetime | None) -> list:
    result = [IqcInspection.judged_at.is_not(None)]
    if date_from:
        result.append(IqcInspection.judged_at >= datetime.combine(date_from, time.min, FACTORY_ZONE))
    if date_to and date_to < date.max:
        result.append(IqcInspection.judged_at < datetime.combine(date_to + timedelta(days=1), time.min, FACTORY_ZONE))
    if as_of is not None:
        result.append(IqcInspection.judged_at <= as_of)
    return result


async def list_inspections(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    inspection_result: str | None = None,
    supplier_id: uuid.UUID | None = None,
    material_id: uuid.UUID | None = None,
    keyword: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    product_line_code: str | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
    date_basis: str = "inspection_date",
    metric: str | None = None,
    as_of: datetime | None = None,
) -> tuple[list[IqcInspection], int]:
    query = select(IqcInspection).options(
        selectinload(IqcInspection.items).selectinload(IqcInspectionItem.measurements)
    )
    count_q = select(func.count(IqcInspection.inspection_id))

    if status:
        query = query.where(IqcInspection.status == status)
        count_q = count_q.where(IqcInspection.status == status)
    if inspection_result:
        query = query.where(IqcInspection.inspection_result == inspection_result)
        count_q = count_q.where(IqcInspection.inspection_result == inspection_result)
    if supplier_id:
        query = query.where(IqcInspection.supplier_id == supplier_id)
        count_q = count_q.where(IqcInspection.supplier_id == supplier_id)
    if material_id:
        query = query.where(IqcInspection.material_id == material_id)
        count_q = count_q.where(IqcInspection.material_id == material_id)
    if keyword:
        filt = or_(
            IqcInspection.inspection_no.ilike(f"%{keyword}%"),
            IqcInspection.part_no.ilike(f"%{keyword}%"),
            IqcInspection.lot_no.ilike(f"%{keyword}%"),
        )
        query = query.where(filt)
        count_q = count_q.where(filt)
    date_filters = []
    if date_basis == "judged_at" or metric == "abnormal_iqc":
        date_filters.extend(judgment_window_conditions(date_from, date_to, as_of))
    else:
        if date_from:
            date_filters.append(IqcInspection.inspection_date >= date_from)
        if date_to:
            date_filters.append(IqcInspection.inspection_date <= date_to)
    if metric == "abnormal_iqc":
        date_filters.extend(formal_abnormal_receipt_conditions())
    query = query.where(*date_filters)
    count_q = count_q.where(*date_filters)
    if product_line_code:
        query = query.where(IqcInspection.product_line_code == product_line_code)
        count_q = count_q.where(IqcInspection.product_line_code == product_line_code)
    if factory_id:
        query = query.where(IqcInspection.factory_id == factory_id)
        count_q = count_q.where(IqcInspection.factory_id == factory_id)
    if allowed_factory_ids is not None:
        query = query.where(IqcInspection.factory_id.in_(allowed_factory_ids))
        count_q = count_q.where(IqcInspection.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        query = query.where(IqcInspection.product_line_code.in_(allowed_product_line_codes))
        count_q = count_q.where(IqcInspection.product_line_code.in_(allowed_product_line_codes))

    total = (await db.execute(count_q)).scalar() or 0
    items = (await db.execute(
        query.order_by(IqcInspection.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return list(items), total


async def inspection_header(db, inspection_id, *, lock=False):
    # Both relationships default to selectin. Do not hydrate the evidence
    # before authorization and budget admission.
    query = select(IqcInspection).where(IqcInspection.inspection_id == inspection_id).options(
        lazyload(IqcInspection.items)
    ).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(read=True)
    return await db.scalar(query)


async def reserve_evidence(db, inspection_id, budget):
    item_ids = select(IqcInspectionItem.item_id).where(IqcInspectionItem.inspection_id == inspection_id)
    await budget.reserve(db, select(IqcInspectionItem).where(
        IqcInspectionItem.inspection_id == inspection_id,
    ), cap=MAX_INSPECTION_ITEMS)
    await budget.reserve(db, select(IqcItemMeasurement).where(
        IqcItemMeasurement.item_id.in_(item_ids),
    ), cap=MAX_INSPECTION_READINGS)


async def get_inspection(
    db: AsyncSession, inspection_id: uuid.UUID, *, for_update: bool = False
) -> IqcInspection | None:
    query = (
        select(IqcInspection)
        .options(selectinload(IqcInspection.items).selectinload(IqcInspectionItem.measurements))
        .where(IqcInspection.inspection_id == inspection_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        query = query.with_for_update()
    result = await db.execute(query)
    return result.scalar_one_or_none()


def _receipt_issues(source: dict, lot_no: str | None, revision: str | None) -> list[str]:
    approved = source["approved_supply_scope"]
    day = source["received_on"]
    issues = []
    if not approved.get("reference"):
        return ["缺少有效供货范围依据"]
    if not source.get("supplier_site") or source["supplier_site"] != approved.get("manufacturing_site"):
        issues.append("供应商制造点与批准供货范围不一致")
    if not revision or revision != approved.get("part_revision"):
        issues.append("物料版本与批准供货范围不一致")
    try:
        in_period = (
            date.fromisoformat(approved["effective_from"]) <= date.fromisoformat(day)
            <= date.fromisoformat(approved["effective_to"])
        )
    except (ValueError, KeyError, TypeError):
        in_period = False
    if not in_period:
        issues.append("收货日期超出批准供货范围")
    if not lot_no or (source["purchase_lot_no"] and lot_no != source["purchase_lot_no"]):
        issues.append("待核实制造批号")
    return issues


async def _record_receipt_source(
    db: AsyncSession, *, purchase_id: uuid.UUID, po_number: str, po_line: str,
    receipt_no: str, receipt_line: str, supplier_site: str | None, supplier: Supplier,
    factory_id: uuid.UUID, product_line_code: str | None, part_no: str | None, part_revision: str | None,
    lot_no: str | None, lot_qty: int | None, user_id: uuid.UUID | None,
    idempotency_key: str | None,
) -> tuple[dict, IqcInspection | None]:
    purchase = await db.get(ERPPurchaseOrder, purchase_id, with_for_update=True)
    if (
        purchase is None or purchase.factory_id != factory_id or not product_line_code
        or purchase.product_line_code != product_line_code or purchase.po_number != po_number
        or purchase.line_number != po_line or not part_no or purchase.material_code != part_no
    ):
        raise ValueError("ERP 采购行与来料的工厂、产品线或物料不一致")
    mapped_supplier = await db.scalar(
        select(ERPSupplier.erp_supplier_id)
        .join(ERPConnection, ERPConnection.connection_id == ERPSupplier.connection_id)
        .where(
            ERPConnection.is_active.is_(True), ERPConnection.factory_id == factory_id,
            ERPConnection.product_line_code == product_line_code,
            ERPSupplier.connection_id == purchase.connection_id, ERPSupplier.supplier_code == purchase.supplier_code,
            ERPSupplier.openqms_supplier_id == supplier.supplier_id, ERPSupplier.link_status == "linked",
            ERPSupplier.factory_id == factory_id, ERPSupplier.product_line_code == product_line_code,
        ),
    )
    if mapped_supplier is None or not lot_qty or lot_qty < 1:
        raise ValueError("收货供应商映射或收货数量无效")

    approved = (purchase.erp_raw_data or {}).get("approved_supply_scope")
    if not isinstance(approved, dict) or (
        approved.get("factory_id") != str(factory_id)
        or approved.get("product_line_code") != product_line_code
    ):
        approved = {}
    if not approved:
        supplier_scope = supplier.approval_scope or {}
        approval_no = (supplier.approval or {}).get("approval_no")
        if (
            supplier.status == "approved" and approval_no
            and supplier_scope.get("receiving_factory_id") == str(factory_id)
            and supplier_scope.get("product_line_code") == product_line_code
            and supplier_scope.get("part_no") == part_no
        ):
            approved = supplier_scope | {"reference": approval_no}
    received_on = purchase.actual_delivery_date
    original = {"supplier_site": supplier_site, "part_revision": part_revision, "lot_no": lot_no, "lot_qty": lot_qty}
    source = {
        "erp_purchase_order_id": str(purchase_id), "purchase_order_no": po_number, "purchase_order_line": po_line,
        "receipt_no": receipt_no, "receipt_line": receipt_line, "supplier_site": supplier_site,
        "part_revision": part_revision, "lot_no": lot_no, "factory_id": str(factory_id),
        "product_line_code": product_line_code, "recorded_by": str(user_id) if user_id else None,
        "received_on": received_on.isoformat() if received_on else None, "original": original,
        "approved_supply_scope": approved, "purchase_lot_no": purchase.lot_no, "idempotency_key": idempotency_key,
    }
    linked = list(await db.scalars(select(IqcInspection).where(
        IqcInspection.factory_id == factory_id, IqcInspection.product_line_code == product_line_code,
        IqcInspection.workflow_data["receipt_source"]["erp_purchase_order_id"].astext == str(purchase_id),
    )))
    for inspection in linked:
        saved = inspection.workflow_data["receipt_source"]
        same_receipt = (saved["receipt_no"], saved["receipt_line"]) == (receipt_no, receipt_line)
        if same_receipt or (idempotency_key and saved.get("idempotency_key") == idempotency_key):
            if same_receipt and saved["original"] == original:
                return source, await get_inspection(db, inspection.inspection_id)
            raise ValueError("此收货记录已登记，重试资料与原始记录不一致")
    if sum(row.lot_qty or 0 for row in linked) + lot_qty > (purchase.received_quantity or 0):
        raise ValueError("累计登记量超过 ERP 已收货数量")
    issues = _receipt_issues(source, lot_no, part_revision)
    source.update(
        verification_issues=issues,
        verification_status="pending_verification" if issues else "verified",
    )
    return source, None


async def create_inspection(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    inspection_mode: str = "quick",
    material_id: uuid.UUID | None = None,
    template_id: uuid.UUID | None = None,
    part_no: str | None = None,
    part_name: str | None = None,
    lot_no: str | None = None,
    lot_qty: int | None = None,
    aql_level: float | None = None,
    inspection_level: str = "II",
    inspection_date: date | None = None,
    product_line_code: str | None = None,
    user_id: uuid.UUID | None = None,
    *,
    factory_id: uuid.UUID,
    part_revision: str | None = None,
    erp_purchase_order_id: uuid.UUID | None = None,
    purchase_order_no: str | None = None,
    purchase_order_line: str | None = None,
    receipt_no: str | None = None,
    receipt_line: str | None = None,
    supplier_site: str | None = None,
    idempotency_key: str | None = None,
) -> IqcInspection:
    supplier = await db.get(Supplier, supplier_id)
    if supplier is None or supplier.factory_id != factory_id:
        raise ValueError("供应商不在检验单的工厂范围内")
    material = await db.get(IqcMaterial, material_id) if material_id is not None else None
    if material_id is not None and (
        material is None or material.factory_id != factory_id
        or (product_line_code is not None and material.product_line_code != product_line_code)
    ):
        raise ValueError("物料不在检验单的工厂或产品线范围内")
    workflow = {}
    receipt_identity = (erp_purchase_order_id, purchase_order_no, purchase_order_line, receipt_no, receipt_line)
    if any(receipt_identity) or supplier_site:
        if not all(receipt_identity):
            raise ValueError("收货检验必须提供 ERP 采购行与收货行")
        source, replay = await _record_receipt_source(
            db, purchase_id=erp_purchase_order_id, po_number=purchase_order_no, po_line=purchase_order_line,
            receipt_no=receipt_no, receipt_line=receipt_line, supplier_site=supplier_site,
            supplier=supplier, factory_id=factory_id, product_line_code=product_line_code,
            part_no=part_no, part_revision=part_revision, lot_no=lot_no, lot_qty=lot_qty,
            user_id=user_id, idempotency_key=idempotency_key,
        )
        if replay:
            return replay
        workflow["receipt_source"] = source
    template = None
    if template_id or (inspection_mode == "detailed" and material_id):
        template = await template_for_inspection(db, material_id=material_id, factory_id=factory_id,
            product_line_code=product_line_code, template_id=template_id, active=True)
        if template_id and template is None:
            raise ValueError("检验模板不适用于当前工厂或物料")
        if template:
            template_id = template.template_id
            workflow["inspection_plan"] = {
                "template_id": str(template_id), "template_version": template.version,
                "part_revision": part_revision, "product_line_code": product_line_code,
                "approved_reference": f"{template.template_name} V{template.version}",
                "required_items": [
                    {"item_id": str(item.item_id), "name": item.item_name, "sample_size": item.sample_size,
                     "inspection_method": item.inspection_method}
                    for item in template.items
                ],
            }

    inspection_no = await _generate_inspection_no(db)

    inspection = IqcInspection(
        inspection_no=inspection_no,
        supplier_id=supplier_id,
        inspection_mode=inspection_mode,
        material_id=material_id,
        template_id=template_id,
        part_no=part_no,
        part_name=part_name,
        part_revision=part_revision,
        lot_no=lot_no,
        lot_qty=lot_qty,
        aql_level=str(aql_level) if aql_level else None,
        inspection_level=inspection_level,
        inspection_date=inspection_date,
        product_line_code=product_line_code,
        factory_id=factory_id,
        status="pending",
        inspection_result="pending",
        workflow_data=workflow or None,
    )

    inspection_regime = "normal"
    # Dynamic AQL injection from optimization profile
    if not aql_level and material_id and supplier_id:
        from app.services.iqc_aql_service import AqlService
        try:
            profile = await AqlService.get_profile(db, supplier_id, material_id)
            if (profile and profile.factory_id == factory_id
                    and profile.product_line_code == product_line_code):
                # frozen 状态继续使用 profile.current_aql，不降级
                aql_level = profile.current_aql
                if profile.state in {"tightened", "reduced"}:
                    inspection_regime = profile.state
        except Exception:
            pass  # Fall through to material default

    # Fallback: load material and use default_aql if no profile set AQL
    if not aql_level and material and material.default_aql:
        aql_level = material.default_aql

    # Write resolved AQL back to inspection record
    if aql_level and not inspection.aql_level:
        inspection.aql_level = str(aql_level)

    # AQL auto-calculate
    if lot_qty and aql_level:
        try:
            plan = calculate_aql_plan(lot_qty, aql_level, inspection_level, inspection_regime=inspection_regime)
            inspection.workflow_data = workflow | {"sampling_plan": plan}
            inspection.sampling_standard = plan["sampling_standard"]
            inspection.code_letter = plan["code_letter"]
            inspection.sample_qty = plan["sample_size"]
            inspection.accept_number = plan["accept_number"]
            inspection.reject_number = plan["reject_number"]
        except ValueError:
            pass  # Leave AQL fields null if calculation fails

    db.add(inspection)
    await db.flush()

    # Detailed mode: instantiate items from template
    if inspection_mode == "detailed" and template:
        for ti in sorted(template.items, key=lambda x: x.sort_order):
            item_aql = ti.aql_level or aql_level
            item_plan = None
            if lot_qty and item_aql:
                try:
                    item_plan = calculate_aql_plan(
                        lot_qty, item_aql, inspection_level, inspection_regime=inspection_regime,
                    )
                except ValueError:
                    pass

            db.add(IqcInspectionItem(
                inspection_id=inspection.inspection_id,
                template_item_id=ti.item_id,
                factory_id=factory_id,
                sort_order=ti.sort_order,
                category=ti.category,
                item_name=ti.item_name,
                inspect_type=ti.inspect_type,
                spec_upper=ti.spec_upper,
                spec_lower=ti.spec_lower,
                target_value=ti.target_value,
                spec_unit=ti.unit,
                sample_size=item_plan["sample_size"] if item_plan else ti.sample_size,
                accept_no=item_plan["accept_number"] if item_plan else None,
                reject_no=item_plan["reject_number"] if item_plan else None,
            ))

    if user_id:
        db.add(AuditLog(
            table_name="iqc_inspections",
            record_id=inspection.inspection_id,
            action="CREATE",
            changed_fields={"inspection_no": inspection_no, "mode": inspection_mode, "part_revision": part_revision},
            operated_by=user_id,
        ))

    await db.commit()
    return await get_inspection(db, inspection.inspection_id)


async def update_inspection(
    db: AsyncSession,
    inspection_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    supplier_site: str | None = None,
    receipt_verification_evidence: str | None = None,
    reason: str | None = None,
    **kwargs,
) -> IqcInspection:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if not inspection:
        raise ValueError("检验单不存在")
    if inspection.status != "pending":
        raise ValueError("仅待检验状态可编辑")

    changed = {}
    for key, new_val in kwargs.items():
        if new_val is not None and hasattr(inspection, key):
            old_val = getattr(inspection, key)
            if new_val != old_val:
                changed[key] = {"before": old_val, "after": new_val}

    workflow = inspection.workflow_data or {}
    receipt = workflow.get("receipt_source")
    receipt_change = {}
    if inspection.parent_inspection_id and {"part_no", "lot_no", "lot_qty", "part_revision"}.intersection(changed):
        raise ValueError("复检的物料、版本和批次数量须保留原申请依据")
    if receipt:
        if {"part_no", "lot_qty", "inspection_date"}.intersection(changed):
            raise ValueError("收货检验的物料、数量和日期必须与原始采购收货保持一致")
        if {"lot_no", "part_revision"}.intersection(changed) or supplier_site is not None:
            if not receipt_verification_evidence or not reason:
                raise ValueError("更正收货标识必须填写依据和原因")
            if await has_inventory_history(db, inspection_id):
                raise ValueError("已有库存记录，无法改动收货标识")
            corrected_lot = kwargs.get("lot_no") or inspection.lot_no
            corrected_revision = kwargs.get("part_revision") or inspection.part_revision
            corrected = receipt | {
                "supplier_site": supplier_site or receipt["supplier_site"],
                "lot_no": corrected_lot, "part_revision": corrected_revision,
            }
            issues = _receipt_issues(corrected, corrected_lot, corrected_revision)
            corrected.update(
                verification_issues=issues,
                verification_status="pending_verification" if issues else "verified",
                verified_by=str(user_id) if not issues else None,
            )
            receipt_change = {
                "receipt_verification": {
                    "evidence": receipt_verification_evidence, "reason": reason,
                    "before": {name: receipt.get(name) for name in ("supplier_site", "verification_status")},
                    "after": {name: corrected.get(name) for name in ("supplier_site", "verification_status")},
                },
            }
            workflow = workflow | {"receipt_source": corrected}
            if "inspection_plan" in workflow:
                workflow["inspection_plan"] = workflow["inspection_plan"] | {"part_revision": corrected_revision}
            inspection.workflow_data = workflow
    elif supplier_site or receipt_verification_evidence:
        raise ValueError("检验单未登记 ERP 收货来源")
    if changed or receipt_change:
        identity_fields = {"factory_id", "product_line_code", "supplier_id", "material_id", "part_no",
                           "part_revision", "lot_no", "lot_qty"}
        if identity_fields.intersection(changed) and await has_inventory_history(db, inspection_id):
            raise ValueError("已有库存记录，无法改动物料、批次、数量或厂线")
        for key, values in changed.items():
            setattr(inspection, key, values["after"])
        db.add(AuditLog(
            table_name="iqc_inspections",
            record_id=inspection_id,
            action="UPDATE",
            changed_fields={
                key: {side: value.isoformat() if isinstance(value, date) else value for side, value in values.items()}
                for key, values in changed.items()
            } | receipt_change,
            operated_by=user_id,
        ))
        await db.commit()
        await db.refresh(inspection, attribute_names=["updated_at"])
    return inspection


async def delete_inspection(db: AsyncSession, inspection_id: uuid.UUID, user_id: uuid.UUID) -> None:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if not inspection:
        raise ValueError("检验单不存在")
    if inspection.status != "pending":
        raise ValueError("仅待检验状态可删除")
    if inspection.parent_inspection_id or (inspection.workflow_data or {}).get("receipt_source"):
        raise ValueError("有原始收货或复检来源的检验单需保留追溯")
    if await has_inventory_history(db, inspection_id):
        raise ValueError("已有库存记录，无法删除检验单")

    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection.inspection_id,
        action="DELETE",
        changed_fields={"inspection_no": inspection.inspection_no},
        operated_by=user_id,
    ))
    await db.delete(inspection)
    await db.commit()


# ─── State transitions ───

async def start_inspection(db: AsyncSession, inspection_id: uuid.UUID, user_id: uuid.UUID) -> IqcInspection:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if not inspection:
        raise ValueError("检验单不存在")
    receipt = (inspection.workflow_data or {}).get("receipt_source")
    if receipt and receipt["verification_status"] != "verified":
        raise ValueError("请先核对收货标识和批准供货范围")
    new_status = _transition(inspection.status, "start")
    inspection.status = new_status
    inspection.inspected_by = user_id
    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection_id,
        action="UPDATE",
        changed_fields={"status": {"before": "pending", "after": new_status}},
        operated_by=user_id,
    ))
    await db.commit()
    return await get_inspection(db, inspection_id)


async def update_items(
    db: AsyncSession,
    inspection_id: uuid.UUID,
    items_data: list[dict],
    user_id: uuid.UUID,
) -> IqcInspection:
    # Serialize append and replacement requests before counting existing rows.
    locked = await db.scalar(select(IqcInspection.status).where(
        IqcInspection.inspection_id == inspection_id,
    ).with_for_update())
    if not locked:
        raise ValueError("检验单不存在")
    if locked != "inspecting":
        raise ValueError("仅检验中状态可录入结果")
    if len(items_data) > MAX_INSPECTION_ITEMS:
        raise too_large()
    await reserve_evidence(db, inspection_id, ReportBudget(size=64 * 1024**2))
    inspection = await get_inspection(db, inspection_id)
    counts = {str(item.item_id): len(item.measurements) for item in inspection.items}
    for change in items_data:
        key = str(change.get("item_id"))
        incoming = change.get("measurements") or []
        if key in counts and incoming:
            counts[key] = len(incoming) + (counts[key] if change.get("append_measurements") else 0)
    if sum(counts.values()) > MAX_INSPECTION_READINGS or any(n > MAX_ITEM_READINGS for n in counts.values()):
        raise too_large()

    items_by_id = {str(item.item_id): item for item in inspection.items}
    updates = []
    for item_data in items_data:
        item = items_by_id.pop(str(item_data.get("item_id")), None)
        if not item:
            raise ValueError("检验项重复或不属于本检验单")
        measurements = item_data.get("measurements") or []
        append = item_data.get("append_measurements", False)
        existing = item.measurements if append else []
        sequences = [measurement.sequence_no for measurement in existing]
        sequences.extend(measurement.get("sequence_no", 1) for measurement in measurements)
        if len(sequences) != len(set(sequences)) or any(sequence < 1 for sequence in sequences):
            raise ValueError(f"检验项 {item.item_name} 的样本编号无效或重复")
        sample_ids = [entry["sample_id"].casefold() for entry in measurements if entry.get("sample_id")]
        sample_ids.extend(row.evidence["sample_id"].casefold() for row in existing if row.evidence and row.evidence.get("sample_id"))
        if len(set(sample_ids)) != len(sample_ids):
            raise ValueError(f"检验项 {item.item_name} 同一样件编号重复")
        if any(
            str(measurement.get("source_inspection_id") or inspection_id) != str(inspection_id)
            for measurement in measurements
        ):
            raise ValueError(f"检验项 {item.item_name} 的样本不属于本检验单")
        recorded = await iqc_measurement_service.record_measurements(db, inspection, item, measurements, user_id)
        updates.append((item, item_data, recorded, append))

    for item, item_data, measurements, append in updates:
        if "defect_qty" in item_data and not measurements:
            item.defect_qty = item_data["defect_qty"]
        if "result" in item_data and not measurements:
            item.result = item_data["result"]
        if "remark" in item_data:
            item.remark = item_data.get("remark")

        if measurements:
            if not append:
                for previous in item.measurements:
                    await db.delete(previous)
            for measurement in measurements:
                db.add(measurement)
            all_measurements = [*item.measurements, *measurements] if append else measurements
            item.defect_qty = sum(iqc_measurement_service.failed_sample(measurement, item) for measurement in all_measurements)
            item.result = "pass" if item.defect_qty <= (item.accept_no or 0) else "fail"

    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection_id,
        action="UPDATE",
        changed_fields={"items_updated": True},
        operated_by=user_id,
    ))
    await db.commit()
    return await get_inspection(db, inspection_id)


async def _validate_acceptance_evidence(
    db: AsyncSession,
    inspection: IqcInspection,
    sample_qty: int | None,
    defect_qty: int,
    required_documents: list[IqcJudgmentDocument],
) -> None:
    workflow = inspection.workflow_data or {}
    receipt = workflow.get("receipt_source")
    if receipt and receipt["verification_status"] != "verified":
        raise ValueError("收货标识仍待核实，不能判定接收")
    if any(
        document.inspection_id != inspection.inspection_id or document.lot_no != inspection.lot_no
        for document in required_documents
    ):
        raise ValueError("必需证明必须与当前检验单及批次一致")
    if inspection.accept_number is not None and defect_qty > inspection.accept_number:
        raise ValueError("不合格样本数超过接收数")

    template = None
    frozen_plan = workflow.get("inspection_plan")
    if inspection.template_id:
        if inspection.inspection_mode != "detailed":
            raise ValueError("本批次需要按检验模板完成详细检验")
        template = await template_for_inspection(db, material_id=inspection.material_id,
            factory_id=inspection.factory_id, product_line_code=inspection.product_line_code,
            template_id=inspection.template_id, active=False)
        if not template:
            raise ValueError("检验模板与当前工厂或物料不一致")
        if not frozen_plan and not template.is_active:
            raise ValueError("未绑定已批准的检验模板")
        if frozen_plan and (
            frozen_plan["template_id"] != str(inspection.template_id)
            or frozen_plan["part_revision"] != inspection.part_revision
            or frozen_plan["product_line_code"] != inspection.product_line_code
        ):
            raise ValueError("批准检验方案与当前产品线或物料版本不一致")
    if inspection.inspection_mode != "detailed":
        return
    if not inspection.items:
        raise ValueError("缺少必检项")
    if sample_qty is not None and inspection.sample_qty is not None and sample_qty < inspection.sample_qty:
        raise ValueError(f"实检样本量不足，至少需要 {inspection.sample_qty} 件")

    required_sample_sizes = {}
    if frozen_plan:
        for required in frozen_plan["required_items"]:
            matches = [item for item in inspection.items if str(item.template_item_id) == required["item_id"]]
            if len(matches) != 1:
                raise ValueError(f"缺少必检项：{required['name']}")
            required_sample_sizes[matches[0].item_id] = required["sample_size"] or 0
    for template_item in template.items if template and not frozen_plan else []:
        item = next((item for item in inspection.items if item.template_item_id == template_item.item_id), None)
        if item is None:
            # Older inspections may have materialized a row without its template item ID.
            legacy_matches = [
                item for item in inspection.items
                if item.template_item_id is None
                and (item.category, item.item_name, item.inspect_type)
                == (template_item.category, template_item.item_name, template_item.inspect_type)
                and (item.spec_lower, item.spec_upper) == (template_item.spec_lower, template_item.spec_upper)
            ]
            if len(legacy_matches) == 1:
                item = legacy_matches[0]
        if item is None or item.item_id in required_sample_sizes:
            raise ValueError(f"缺少必检项：{template_item.item_name}")
        required_sample_sizes[item.item_id] = template_item.sample_size or 0

    for item in inspection.items:
        samples = {}
        for measurement in item.measurements:
            if item.inspect_type == "variable":
                value = iqc_measurement_service.effective_value(measurement)
                if value is None or not isfinite(value):
                    continue
                failed = measurement.attribute_result == "fail" or not iqc_measurement_service.within_spec(Decimal(str(value)), item)
            else:
                if measurement.attribute_result not in {"pass", "fail"}:
                    continue
                failed = measurement.attribute_result == "fail"
            if measurement.sequence_no < 1 or measurement.sequence_no in samples:
                raise ValueError(f"检验项 {item.item_name} 的样本编号无效或重复")
            samples[measurement.sequence_no] = failed

        minimum = max(item.sample_size or 0, required_sample_sizes.get(item.item_id, 0), 1)
        if len(samples) < minimum:
            raise ValueError(f"必检项 {item.item_name} 的实检样本不足，需要 {minimum} 件")
        accepted_defects = item.accept_no or 0
        if item.result == "fail" or max(item.defect_qty, sum(samples.values())) > accepted_defects:
            raise ValueError(f"必检项 {item.item_name} 的结果不符合接收条件")


async def judge_inspection(
    db: AsyncSession,
    inspection_id: uuid.UUID,
    inspection_result: str,
    defect_qty: int,
    defect_description: str | None,
    sample_qty: int | None,
    user_id: uuid.UUID,
    has_safety_defect: bool = False,
    linked_customer_complaint_id: uuid.UUID | None = None,
    required_documents: list[IqcJudgmentDocument] | None = None,
    decision_reason: str | None = None,
    part_revision: str | None = None,
    measurement_evidence: list[IqcJudgmentMeasurementEvidence] | None = None,
    confirmed_repeat: bool = False,
) -> IqcInspection:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if not inspection:
        raise ValueError("检验单不存在")
    new_status = _transition(inspection.status, "judge")
    if inspection_result not in {"accepted", "rejected"}:
        raise ValueError("检验结论须为接收或拒收")
    if defect_qty < 0 or (sample_qty is not None and (sample_qty < 0 or defect_qty > sample_qty)):
        raise ValueError("样本数或不合格样本数无效")
    if part_revision is not None and inspection.part_revision not in {None, part_revision}:
        raise ValueError("物料版本与来料记录不一致")
    if inspection_result == "accepted":
        if has_safety_defect:
            raise ValueError("存在安全缺陷的批次不能判定接收")
        iqc_measurement_service.validate_measurement_evidence(inspection, measurement_evidence or [])
        await _validate_acceptance_evidence(db, inspection, sample_qty, defect_qty, required_documents or [])
    if has_safety_defect and inspection.material_id:
        from app.services.iqc_aql_service import ProfileManager
        await ProfileManager.get_profile(db, inspection.supplier_id, inspection.material_id, for_update=True)

    inspection.status = new_status
    inspection.inspection_result = inspection_result
    inspection.defect_qty = defect_qty
    if part_revision is not None:
        inspection.part_revision = part_revision
    if defect_description:
        inspection.defect_description = defect_description
    if sample_qty is not None:
        inspection.sample_qty = sample_qty
        inspection.workflow_data = (inspection.workflow_data or {}) | {"judgment_sample_qty": sample_qty}
    inspection.judged_by = user_id
    inspection.judged_at = datetime.now(UTC)
    inspection.has_safety_defect = has_safety_defect
    if linked_customer_complaint_id:
        inspection.linked_customer_complaint_id = linked_customer_complaint_id
    if has_safety_defect or confirmed_repeat:
        await iqc_follow_up_service.record_follow_up(db, inspection, user_id, confirmed_repeat)

    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection_id,
        action="UPDATE",
        changed_fields={
            "status": {"before": "inspecting", "after": new_status},
            "inspection_result": inspection_result,
            "defect_qty": defect_qty,
            "sample_qty": sample_qty,
            "decision_reason": decision_reason,
            "part_revision": inspection.part_revision,
            **({"follow_up": inspection.workflow_data["follow_up"]}
               if (inspection.workflow_data or {}).get("follow_up") else {}),
        },
        operated_by=user_id,
    ))
    # Keep a failed ancillary AQL evaluation from rolling back or expiring the judgment.
    if inspection.material_id:
        await db.flush()
        try:
            from app.services.iqc_aql_service import AqlService
            async with db.begin_nested():
                await AqlService.on_inspection_judged(db, inspection.supplier_id, inspection.material_id, inspection_id)
        except Exception as e:
            logging.getLogger(__name__).warning("AQL rule evaluation failed: %s", e)
    await db.commit()
    inspection = await get_inspection(db, inspection_id)

    # Trigger incremental supplier risk evaluation
    import asyncio
    asyncio.create_task(_trigger_risk_eval(inspection.supplier_id, inspection.product_line_code))

    return inspection


async def request_reinspect(
    db: AsyncSession,
    inspection_id: uuid.UUID,
    user_id: uuid.UUID,
    request: IqcReinspectionRequest | None = None,
    *,
    idempotency_key: str | None = None,
) -> IqcInspection:
    original = await get_inspection(db, inspection_id, for_update=True)
    if not original:
        raise ValueError("检验单不存在")
    if (original.status != "judged" or original.inspection_result != "rejected"
            or not original.judged_by or not original.judged_at):
        raise ValueError("仅已拒收的检验单可申请复检")
    if request is None:
        raise ValueError("复检须登记分选批次、数量、依据和原因")
    if request.source_lot_no != original.lot_no or request.lot_no == original.lot_no:
        raise ValueError("复检须关联原拒收批次并使用单独的分选批号")
    if await has_amended_inspection(db, [inspection_id]):
        raise ValueError("检验记录已更正，须复核影响后再申请复检")

    children = list(await db.scalars(select(IqcInspection).where(IqcInspection.parent_inspection_id == inspection_id)))
    request_data = request.model_dump()
    allocated = 0
    for child in children:
        saved = (child.workflow_data or {}).get("reinspection", {})
        if child.lot_no == request.lot_no or (idempotency_key and saved.get("idempotency_key") == idempotency_key):
            if saved.get("request") == request_data:
                return await get_inspection(db, child.inspection_id)
            raise ValueError("此分选批次已登记，重试资料与原始记录不一致")
        allocated += (child.lot_qty or 0) + saved.get("request", {}).get("scrapped_quantity", 0)
    if allocated + request.quantity + request.scrapped_quantity > (original.lot_qty or 0):
        raise ValueError("复检与报废数量合计不得超过原拒收批次")

    original_data = original.workflow_data or {}
    workflow = {name: original_data[name] for name in ("inspection_plan", "sampling_plan") if name in original_data}
    workflow["reinspection"] = {
        "request": request_data, "idempotency_key": idempotency_key, "requested_by": str(user_id),
    }
    sampling = original_data.get("sampling_plan", {})

    new_inspection = IqcInspection(
        inspection_no=f"{original.inspection_no}-R{len(children) + 1}",
        supplier_id=original.supplier_id,
        inspection_mode=original.inspection_mode,
        material_id=original.material_id,
        template_id=original.template_id,
        part_no=original.part_no,
        part_name=original.part_name,
        part_revision=original.part_revision,
        lot_no=request.lot_no,
        lot_qty=request.quantity,
        aql_level=original.aql_level,
        inspection_level=original.inspection_level,
        sampling_standard=original.sampling_standard,
        product_line_code=original.product_line_code,
        factory_id=original.factory_id,
        status="pending",
        inspection_result="pending",
        re_inspection=True,
        parent_inspection_id=inspection_id,
        workflow_data=workflow,
    )
    db.add(new_inspection)
    await db.flush()

    # Clone items for detailed mode
    if original.inspection_mode == "detailed" and original.items:
        for orig_item in original.items:
            new_item = IqcInspectionItem(
                inspection_id=new_inspection.inspection_id,
                template_item_id=orig_item.template_item_id,
                factory_id=original.factory_id,
                sort_order=orig_item.sort_order,
                category=orig_item.category,
                item_name=orig_item.item_name,
                inspect_type=orig_item.inspect_type,
                spec_upper=orig_item.spec_upper,
                spec_lower=orig_item.spec_lower,
                target_value=orig_item.target_value,
                spec_unit=orig_item.spec_unit,
                sample_size=orig_item.sample_size,
                accept_no=orig_item.accept_no,
                reject_no=orig_item.reject_no,
            )
            db.add(new_item)

    # Recalculate AQL
    if new_inspection.lot_qty and original.aql_level:
        try:
            aql_val = float(original.aql_level)
            plan = calculate_aql_plan(
                new_inspection.lot_qty, aql_val, original.inspection_level or "II",
                inspection_regime=sampling.get("inspection_regime", "normal"),
            )
            new_inspection.workflow_data = workflow | {"sampling_plan": plan}
            new_inspection.code_letter = plan["code_letter"]
            new_inspection.sample_qty = plan["sample_size"]
            new_inspection.accept_number = plan["accept_number"]
            new_inspection.reject_number = plan["reject_number"]
        except ValueError:
            pass

    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection_id,
        action="CREATE",
        changed_fields={"reinspection_no": new_inspection.inspection_no, **request_data},
        operated_by=user_id,
    ))
    await db.commit()
    return await get_inspection(db, new_inspection.inspection_id)


async def close_inspection(
    db: AsyncSession, inspection_id: uuid.UUID, user_id: uuid.UUID
) -> IqcInspection:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if not inspection:
        raise ValueError("检验单不存在")
    new_status = _transition(inspection.status, "close")
    if await has_amended_inspection(db, [inspection_id]):
        raise ValueError("检验记录已更正，须复核影响后再关闭")
    if inspection.inspection_result == "rejected":
        from app.services.iqc_inventory_service import LotLedger, inventory_events

        ledger = LotLedger(inspection, await inventory_events(db, inspection))
        if not inspection.lot_qty or ledger.held != 0:
            raise ValueError("拒收批次须完成全部库存处置后才能关闭")
    inspection.status = new_status
    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection_id,
        action="UPDATE",
        changed_fields={"status": {"before": "judged", "after": new_status}},
        operated_by=user_id,
    ))
    await db.commit()
    await db.refresh(inspection, attribute_names=["updated_at"])
    return inspection


async def trigger_scar(
    db: AsyncSession,
    inspection_id: uuid.UUID,
    user_id: uuid.UUID,
    scar_id: uuid.UUID | None = None,
    *, scope: RequestScope,
) -> IqcInspection:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if not inspection:
        raise ValueError("检验单不存在")
    if inspection.status not in {"judged", "closed"} or inspection.inspection_result != "rejected":
        raise ValueError("仅正式拒收的来料检验单可发起 SCAR")
    if scar_id and inspection.linked_scar_id not in {None, scar_id}:
        raise ValueError("检验单已关联其他 SCAR")
    scope_filter = (
        SupplierSCAR.source_type == "iqc", SupplierSCAR.source_id == inspection_id,
        SupplierSCAR.supplier_id == inspection.supplier_id, SupplierSCAR.factory_id == inspection.factory_id,
        SupplierSCAR.product_line_code == inspection.product_line_code,
    )
    selected_id = scar_id or inspection.linked_scar_id
    candidates = select(SupplierSCAR).where(*scope_filter)
    if selected_id:
        candidates = candidates.where(SupplierSCAR.scar_id == selected_id)
    scar = await db.scalar(candidates.order_by(SupplierSCAR.created_at, SupplierSCAR.scar_id).limit(1))
    if selected_id and not scar:
        raise ValueError("SCAR 来源与检验单不一致或不在同一厂线")
    if scar and scar.scar_id == inspection.linked_scar_id:
        return inspection
    if await has_amended_inspection(db, [inspection_id]):
        raise ValueError("检验记录已更正，须复核影响后再发起 SCAR")
    if not scar:
        supplier = await db.get(Supplier, inspection.supplier_id)
        if supplier is None:
            raise ValueError("供应商不存在")
        draft_facts = scar_issuance_service.draft_from_inspection(supplier, inspection)
        receipt = (inspection.workflow_data or {}).get("receipt_source")
        if receipt and receipt["verification_status"] == "verified":
            draft_facts = draft_facts.model_copy(update={"manufacturing_site": receipt["supplier_site"]})
        scar = await scar_service._create_scar_without_commit(
            db, scope=scope,
            supplier_id=inspection.supplier_id,
            factory_id=inspection.factory_id,
            product_line_code=inspection.product_line_code,
            source_type="iqc",
            source_id=inspection_id,
            description=f"IQC 检验 {inspection.inspection_no} 拒收，"
                        f"物料 {inspection.part_no or 'N/A'}、批号 {inspection.lot_no or 'N/A'}、"
                        f"缺陷数 {inspection.defect_qty}",
            requested_action=inspection.defect_description or None,
            issued_by=user_id,
            draft_facts=draft_facts,
        )
        db.add(AuditLog(
            table_name=SupplierSCAR.__tablename__, record_id=scar.scar_id, action="CREATE",
            changed_fields={"scar_no": scar.scar_no, "source_type": "iqc", "source_id": str(inspection_id)},
            operated_by=user_id, factory_id=inspection.factory_id,
        ))
        await enqueue_embedding(db, "scar", scar.scar_id, scar.product_line_code, scar.factory_id)
    inspection.linked_scar_id = scar.scar_id
    iqc_follow_up_service.complete_follow_up(inspection)

    db.add(AuditLog(
        table_name="iqc_inspections",
        record_id=inspection_id,
        action="UPDATE",
        changed_fields={"linked_scar_id": str(scar.scar_id)},
        operated_by=user_id,
        factory_id=inspection.factory_id,
    ))
    await db.commit()
    return await get_inspection(db, inspection_id)


def qualifies_for_capa(has_safety_defect: bool, follow_up: dict | None) -> bool:
    return has_safety_defect or bool(
        isinstance(follow_up, dict) and follow_up.get("kind") == "repeat" and follow_up.get("previous_inspection_id")
    )


def capa_source(inspection) -> dict:
    return {"kind": "iqc_inspection", "record_id": str(inspection.inspection_id),
            "document_no": inspection.inspection_no}


def matches_capa_source(inspection):
    evidence = {"lot_no": inspection.lot_no, "sources": [capa_source(inspection)]}
    if inspection.part_no:
        evidence["part_no"] = inspection.part_no
    if inspection.part_revision:
        evidence["part_revision"] = inspection.part_revision
    return CAPAEightD.gate_evidence.contains(evidence)


async def readable_capa(db, actor_id, report_id) -> bool:
    try:
        await authorize_root(db, actor_id, report_id)
        await authorize_bound_sources(db, actor_id, report_id, d_step="d5")
    except (PermissionError, LookupError):
        return False
    return True


async def linked_capa_id(db, inspection, actor_id):
    if not inspection.linked_capa_id:
        return None
    linked = await db.scalar(select(CAPAEightD.report_id).where(
        CAPAEightD.report_id == inspection.linked_capa_id, CAPAEightD.factory_id == inspection.factory_id,
        CAPAEightD.product_line_code == inspection.product_line_code, CAPAEightD.supplier_id == inspection.supplier_id,
        matches_capa_source(inspection),
    ))
    return linked if linked and await readable_capa(db, actor_id, linked) else None


async def trigger_capa(
    db: AsyncSession, inspection_id: uuid.UUID, user_id: uuid.UUID, reason: str, lot_no: str,
    *, reviewed_d2: tuple[str, str] | None = None,
) -> IqcInspection:
    inspection = await get_inspection(db, inspection_id, for_update=True)
    if (
        not inspection or inspection.status not in {"judged", "closed"} or inspection.inspection_result != "rejected"
        or not inspection.judged_by or not inspection.judged_at
        or not inspection.product_line_code or inspection.lot_no != lot_no
        or not qualifies_for_capa(inspection.has_safety_defect, (inspection.workflow_data or {}).get("follow_up"))
    ):
        raise ValueError("需使用正式拒收的安全或重复异常单以及对应的来料批次")
    if await has_amended_inspection(db, [inspection_id]):
        raise ValueError("检验记录已更正，须复核影响后再发起 8D")
    source = capa_source(inspection)
    candidate = select(CAPAEightD.report_id, matches_capa_source(inspection).label("matches")).where(
        CAPAEightD.factory_id == inspection.factory_id, CAPAEightD.product_line_code == inspection.product_line_code,
        CAPAEightD.supplier_id == inspection.supplier_id, CAPAEightD.gate_evidence["sources"].contains([
            {"kind": "iqc_inspection", "record_id": str(inspection_id)},
        ]),
    )
    if inspection.linked_capa_id:
        candidate = candidate.where(CAPAEightD.report_id == inspection.linked_capa_id)
    existing = (await db.execute(candidate.order_by(CAPAEightD.created_at, CAPAEightD.report_id)
                                 .limit(1).with_for_update())).one_or_none()
    if existing and (reviewed_d2 or not existing.matches or not await readable_capa(db, user_id, existing.report_id)):
        # Investigation handoffs are create-only. Replays use the original receipt.
        raise ValueError("请核对已有 8D 与来料批次")
    if inspection.linked_capa_id:
        if not existing:
            raise ValueError("8D 来源与检验单不一致或不在同一厂线")
        return inspection
    audit = {"lot_no": lot_no, "reason": reason}
    if existing:
        report_id = existing.report_id
    else:
        capa = await capa_service._create_capa_without_commit(
            db, f"{inspection.inspection_no} 来料异常", f"8D-{inspection.inspection_no}",
            "critical" if inspection.has_safety_defect else "high", None, user_id,
            inspection.product_line_code, inspection.factory_id, inspection.supplier_id,
        )
        if reviewed_d2:
            audit["investigation_version"], capa.d2_description = reviewed_d2
        else:
            capa.d2_description = f"来料检验单 {inspection.inspection_no} 拒收，批次 {lot_no}。{reason}"
        capa.gate_evidence = {
            "part_no": inspection.part_no, "part_revision": inspection.part_revision,
            "lot_no": lot_no, "sources": [source],
        }
        await enqueue_embedding(db, "capa", capa.report_id, capa.product_line_code, capa.factory_id)
        report_id = capa.report_id
    inspection.linked_capa_id = report_id
    iqc_follow_up_service.complete_follow_up(inspection)
    db.add(AuditLog(
        table_name=IqcInspection.__tablename__, record_id=inspection_id, action="UPDATE",
        changed_fields={"linked_capa_id": str(report_id), **audit},
        operated_by=user_id, factory_id=inspection.factory_id,
    ))
    await db.commit()
    return await get_inspection(db, inspection_id)


# ─── Stats ───

async def get_stats(
    db: AsyncSession,
    product_line_code: str | None = None,
    factory_id: uuid.UUID | None = None,
    allowed_product_line_codes: list[str] | None = None,
    *,
    allowed_factory_ids: list[uuid.UUID] | None = None,
) -> dict:
    base = select(func.count(IqcInspection.inspection_id))
    if product_line_code:
        base = base.where(IqcInspection.product_line_code == product_line_code)
    if factory_id:
        base = base.where(IqcInspection.factory_id == factory_id)
    if allowed_factory_ids is not None:
        base = base.where(IqcInspection.factory_id.in_(allowed_factory_ids))
    if allowed_product_line_codes is not None:
        base = base.where(IqcInspection.product_line_code.in_(allowed_product_line_codes))

    total = (await db.execute(base)).scalar() or 0

    accepted_q = base.where(IqcInspection.inspection_result == "accepted")
    accepted = (await db.execute(accepted_q)).scalar() or 0

    rejected_q = base.where(IqcInspection.inspection_result == "rejected")
    rejected = (await db.execute(rejected_q)).scalar() or 0

    recorded_concession = select(IqcInventoryEvent.event_id).where(
        IqcInventoryEvent.inspection_id == IqcInspection.inspection_id, IqcInventoryEvent.kind == "concession",
    ).exists()
    concession_q = base.where(or_(IqcInspection.inspection_result == "concession", recorded_concession))
    concession = (await db.execute(concession_q)).scalar() or 0

    return {
        "total_inspections": total,
        "accepted_count": accepted,
        "rejected_count": rejected,
        "concession_count": concession,
        "acceptance_rate": round(accepted / total * 100, 1) if total > 0 else 0,
        "rejection_rate": round(rejected / total * 100, 1) if total > 0 else 0,
    }
