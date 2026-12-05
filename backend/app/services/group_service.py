"""Group dashboard, comparison, shared suppliers, and cross-factory audit service."""
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.audit_program import AuditProgram, AuditProgramTargetFactory
from app.models.capa import CAPAEightD
from app.state_machines.eightd_state import capa_open_clause
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.spc import InspectionCharacteristic, SPCAlarm
from app.models.supplier import Supplier, SupplierSCAR
from app.models.supplier_risk import SupplierRiskAlert
from app.models.supplier_shared_profile import SupplierSharedProfile
from app.schemas.group import (
    AuditProgramFactoriesResponse,
    CrossFactoryAuditResponse,
    FactoryComparisonItem,
    FactoryComparisonResponse,
    FactoryKPI,
    GroupDashboardResponse,
    MergedSupplierResponse,
    SharedSupplierResponse,
)


async def get_group_dashboard(
    db: AsyncSession,
    accessible_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_lines: list[str] | None = None,
) -> GroupDashboardResponse:
    """Aggregate KPIs across all active factories.

    Args:
        accessible_factory_ids: None means all factories (GROUP ADMIN), otherwise filter.
    """
    query = select(Factory).where(Factory.is_active == True).order_by(Factory.code)
    if accessible_factory_ids is not None:
        query = query.where(Factory.id.in_(accessible_factory_ids))
    result = await db.execute(query)
    factories = list(result.scalars().all())

    if not factories:
        return GroupDashboardResponse(factories=[], totals=FactoryKPI(
            factory_id=uuid.UUID(int=0), factory_code="", factory_name="合计",
        ))

    factory_ids = [f.id for f in factories]
    def line_scope(column):
        return () if allowed_product_lines is None else (column.in_(allowed_product_lines),)

    # Open FMEA count per factory (draft or in_review)
    fmea_counts = dict.fromkeys(factory_ids, 0)
    rows = await db.execute(
        select(FMEADocument.factory_id, func.count(FMEADocument.fmea_id))
        .where(FMEADocument.factory_id.in_(factory_ids), *line_scope(FMEADocument.product_line_code))
        .where(FMEADocument.status.in_(["draft", "in_review"]))
        .group_by(FMEADocument.factory_id)
    )
    for fid, cnt in rows.all():
        fmea_counts[fid] = cnt

    # Open CAPA count per factory
    capa_counts = dict.fromkeys(factory_ids, 0)
    rows = await db.execute(
        select(CAPAEightD.factory_id, func.count(CAPAEightD.report_id))
        .where(CAPAEightD.factory_id.in_(factory_ids), *line_scope(CAPAEightD.product_line_code))
        .where(capa_open_clause(CAPAEightD.status))
        .group_by(CAPAEightD.factory_id)
    )
    for fid, cnt in rows.all():
        capa_counts[fid] = cnt

    # Overdue CAPA count per factory
    overdue_capa_counts = dict.fromkeys(factory_ids, 0)
    today = date.today()
    rows = await db.execute(
        select(CAPAEightD.factory_id, func.count(CAPAEightD.report_id))
        .where(CAPAEightD.factory_id.in_(factory_ids), *line_scope(CAPAEightD.product_line_code))
        .where(capa_open_clause(CAPAEightD.status))
        .where(CAPAEightD.due_date < today)
        .group_by(CAPAEightD.factory_id)
    )
    for fid, cnt in rows.all():
        overdue_capa_counts[fid] = cnt

    # Active SPC alarms per factory
    spc_counts = dict.fromkeys(factory_ids, 0)
    rows = await db.execute(
        select(SPCAlarm.factory_id, func.count(SPCAlarm.alarm_id))
        .join(InspectionCharacteristic, (SPCAlarm.ic_id == InspectionCharacteristic.ic_id)
              & (SPCAlarm.factory_id == InspectionCharacteristic.factory_id))
        .where(SPCAlarm.factory_id.in_(factory_ids), *line_scope(InspectionCharacteristic.product_line))
        .where(SPCAlarm.status == "open")
        .group_by(SPCAlarm.factory_id)
    )
    for fid, cnt in rows.all():
        spc_counts[fid] = cnt

    # Pending IQC inspections per factory
    iqc_counts = dict.fromkeys(factory_ids, 0)
    rows = await db.execute(
        select(IqcInspection.factory_id, func.count(IqcInspection.inspection_id))
        .where(IqcInspection.factory_id.in_(factory_ids), *line_scope(IqcInspection.product_line_code))
        .where(IqcInspection.status == "pending")
        .group_by(IqcInspection.factory_id)
    )
    for fid, cnt in rows.all():
        iqc_counts[fid] = cnt

    # Open SCARs per factory
    scar_counts = dict.fromkeys(factory_ids, 0)
    rows = await db.execute(
        select(SupplierSCAR.factory_id, func.count(SupplierSCAR.scar_id))
        .where(SupplierSCAR.factory_id.in_(factory_ids), *line_scope(SupplierSCAR.product_line_code))
        .where(SupplierSCAR.status.notin_(["closed", "cancelled"]))
        .group_by(SupplierSCAR.factory_id)
    )
    for fid, cnt in rows.all():
        scar_counts[fid] = cnt

    # Open supplier risk alerts per factory
    risk_counts = dict.fromkeys(factory_ids, 0)
    rows = await db.execute(
        select(SupplierRiskAlert.factory_id, func.count(SupplierRiskAlert.alert_id))
        .where(SupplierRiskAlert.factory_id.in_(factory_ids), *line_scope(SupplierRiskAlert.product_line_code))
        .where(SupplierRiskAlert.status == "open")
        .group_by(SupplierRiskAlert.factory_id)
    )
    for fid, cnt in rows.all():
        risk_counts[fid] = cnt

    # Recent audit findings per factory (last 90 days)
    finding_counts = dict.fromkeys(factory_ids, 0)
    ninety_days_ago = datetime.now(UTC) - timedelta(days=90)
    rows = await db.execute(
        select(AuditFinding.factory_id, func.count(AuditFinding.finding_id))
        .join(AuditPlan, (AuditFinding.audit_id == AuditPlan.audit_id) & (AuditFinding.factory_id == AuditPlan.factory_id))
        .where(AuditFinding.factory_id.in_(factory_ids), *line_scope(AuditPlan.product_line_code))
        .where(AuditFinding.created_at >= ninety_days_ago)
        .group_by(AuditFinding.factory_id)
    )
    for fid, cnt in rows.all():
        finding_counts[fid] = cnt

    # Build per-factory KPIs
    factory_kpis = []
    for f in factories:
        factory_kpis.append(FactoryKPI(
            factory_id=f.id,
            factory_code=f.code,
            factory_name=f.name,
            open_fmea_count=fmea_counts.get(f.id, 0),
            open_capa_count=capa_counts.get(f.id, 0),
            overdue_capa_count=overdue_capa_counts.get(f.id, 0),
            active_spc_alarms=spc_counts.get(f.id, 0),
            pending_iqc_inspections=iqc_counts.get(f.id, 0),
            open_scars=scar_counts.get(f.id, 0),
            open_supplier_risk_alerts=risk_counts.get(f.id, 0),
            recent_audit_findings=finding_counts.get(f.id, 0),
        ))

    # Aggregate totals
    totals = FactoryKPI(
        factory_id=uuid.UUID(int=0),
        factory_code="",
        factory_name="合计",
        open_fmea_count=sum(k.open_fmea_count for k in factory_kpis),
        open_capa_count=sum(k.open_capa_count for k in factory_kpis),
        overdue_capa_count=sum(k.overdue_capa_count for k in factory_kpis),
        active_spc_alarms=sum(k.active_spc_alarms for k in factory_kpis),
        pending_iqc_inspections=sum(k.pending_iqc_inspections for k in factory_kpis),
        open_scars=sum(k.open_scars for k in factory_kpis),
        open_supplier_risk_alerts=sum(k.open_supplier_risk_alerts for k in factory_kpis),
        recent_audit_findings=sum(k.recent_audit_findings for k in factory_kpis),
    )

    return GroupDashboardResponse(factories=factory_kpis, totals=totals)


async def get_factory_comparison(
    db: AsyncSession,
    metric_names: list[str] | None = None,
    accessible_factory_ids: list[uuid.UUID] | None = None,
    allowed_product_lines: list[str] | None = None,
) -> FactoryComparisonResponse:
    """Compare factories side by side on standardized metrics."""
    default_metrics = [
        "open_fmea_count", "open_capa_count", "overdue_capa_count",
        "active_spc_alarms", "pending_iqc_inspections", "open_scars",
        "open_supplier_risk_alerts", "recent_audit_findings",
    ]
    metrics = metric_names if metric_names else default_metrics

    # Reuse dashboard data (pass filter through)
    dashboard = await get_group_dashboard(db, accessible_factory_ids=accessible_factory_ids, allowed_product_lines=allowed_product_lines)

    items = []
    for kpi in dashboard.factories:
        metric_values = {}
        for m in metrics:
            if hasattr(kpi, m):
                metric_values[m] = getattr(kpi, m)
            else:
                metric_values[m] = None
        items.append(FactoryComparisonItem(
            factory_id=kpi.factory_id,
            factory_code=kpi.factory_code,
            factory_name=kpi.factory_name,
            metrics=metric_values,
        ))

    return FactoryComparisonResponse(factories=items, metric_names=metrics)


async def get_shared_suppliers(
    db: AsyncSession,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> list[SharedSupplierResponse]:
    """Get suppliers with shared profiles across accessible factories.

    Args:
        accessible_factory_ids: None means all factories (GROUP ADMIN), otherwise filter.
    """
    # Base query: shared profiles that have suppliers in >1 factory
    stmt = (
        select(
            SupplierSharedProfile.id,
            SupplierSharedProfile.unified_credit_code,
            SupplierSharedProfile.name,
            SupplierSharedProfile.short_name,
            SupplierSharedProfile.industry,
        )
        .join(Supplier, Supplier.shared_profile_id == SupplierSharedProfile.id)
        .group_by(
            SupplierSharedProfile.id,
            SupplierSharedProfile.unified_credit_code,
            SupplierSharedProfile.name,
            SupplierSharedProfile.short_name,
            SupplierSharedProfile.industry,
        )
        .having(func.count(Supplier.supplier_id) > 1)
    )
    if accessible_factory_ids is not None:
        stmt = stmt.where(Supplier.factory_id.in_(accessible_factory_ids))

    rows = await db.execute(stmt)
    profiles = rows.all()

    results = []
    for pid, credit_code, name, short_name, industry in profiles:
        supp_stmt = (
            select(
                Supplier.factory_id,
                Factory.code,
                Supplier.status,
            )
            .join(Factory, Supplier.factory_id == Factory.id)
            .where(Supplier.shared_profile_id == pid)
        )
        if accessible_factory_ids is not None:
            supp_stmt = supp_stmt.where(Supplier.factory_id.in_(accessible_factory_ids))
        supp_rows = await db.execute(supp_stmt)
        evaluations = []
        for fid, fcode, status in supp_rows.all():
            evaluations.append({
                "factory_id": str(fid),
                "factory_code": fcode,
                "grade": status,
            })

        results.append(SharedSupplierResponse(
            shared_profile_id=pid,
            unified_credit_code=credit_code,
            name=name,
            short_name=short_name,
            industry=industry,
            factory_evaluations=evaluations,
        ))

    return results


async def get_cross_factory_audits(
    db: AsyncSession,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> list[CrossFactoryAuditResponse]:
    """Get audit programs that span multiple factories.

    Args:
        accessible_factory_ids: None means all factories (GROUP ADMIN), otherwise filter.
    """
    stmt = (
        select(
            AuditProgram.program_id,
            AuditProgram.program_no,
            AuditProgram.audit_type,
            AuditProgram.status,
        )
        .join(AuditProgramTargetFactory, AuditProgramTargetFactory.program_id == AuditProgram.program_id)
        .group_by(
            AuditProgram.program_id,
            AuditProgram.program_no,
            AuditProgram.audit_type,
            AuditProgram.status,
        )
        .having(func.count(AuditProgramTargetFactory.factory_id) > 1)
    )
    if accessible_factory_ids is not None:
        stmt = stmt.where(AuditProgramTargetFactory.factory_id.in_(accessible_factory_ids))

    rows = await db.execute(stmt)
    programs = rows.all()

    results = []
    for pid, pno, atype, status in programs:
        tf_stmt = (
            select(AuditProgramTargetFactory.factory_id)
            .where(AuditProgramTargetFactory.program_id == pid)
        )
        if accessible_factory_ids is not None:
            tf_stmt = tf_stmt.where(AuditProgramTargetFactory.factory_id.in_(accessible_factory_ids))
        tf_rows = await db.execute(tf_stmt)
        target_ids = [row[0] for row in tf_rows.all()]

        f_rows = await db.execute(
            select(Factory.id, Factory.code)
            .where(Factory.id.in_(target_ids))
        )
        id_to_code = {row[0]: row[1] for row in f_rows.all()}

        # Count findings via AuditPlan join
        finding_count = await db.scalar(
            select(func.count(AuditFinding.finding_id))
            .join(AuditPlan, AuditFinding.audit_id == AuditPlan.audit_id)
            .where(AuditPlan.program_id == pid)
        ) or 0

        results.append(CrossFactoryAuditResponse(
            program_id=pid,
            program_no=pno,
            audit_type=atype,
            status=status,
            target_factory_ids=target_ids,
            target_factory_codes=[id_to_code.get(fid, "") for fid in target_ids],
            finding_count=finding_count,
        ))

    return results


async def merge_suppliers(
    db: AsyncSession,
    supplier_ids: list[uuid.UUID],
    shared_profile_id: uuid.UUID | None = None,
) -> MergedSupplierResponse:
    """Merge two+ supplier records from different factories into a shared profile."""
    if len(supplier_ids) < 2:
        raise ValueError("至少需要两个供应商记录才能合并")

    rows = await db.execute(
        select(Supplier).where(Supplier.supplier_id.in_(supplier_ids))
    )
    suppliers = list(rows.scalars().all())

    if len(suppliers) != len(supplier_ids):
        raise ValueError("部分供应商 ID 不存在")

    # Verify they're from different factories
    factory_ids = list({s.factory_id for s in suppliers})
    if len(factory_ids) < 2:
        raise ValueError("合并的供应商必须来自不同工厂")

    # Get or create shared profile
    if shared_profile_id:
        profile = await db.get(SupplierSharedProfile, shared_profile_id)
        if not profile:
            raise ValueError("指定的共享档案不存在")
    else:
        # Use first supplier's name as default for new profile
        first = suppliers[0]
        profile = SupplierSharedProfile(
            unified_credit_code=None,
            name=first.name,
            short_name=first.short_name,
            industry=None,
        )
        db.add(profile)
        await db.flush()
        shared_profile_id = profile.id

    # Link all suppliers to the shared profile
    for s in suppliers:
        s.shared_profile_id = shared_profile_id

    await db.flush()

    return MergedSupplierResponse(
        shared_profile_id=shared_profile_id,
        unified_credit_code=profile.unified_credit_code,
        name=profile.name,
        short_name=profile.short_name,
        industry=profile.industry,
        supplier_ids=[s.supplier_id for s in suppliers],
        factory_ids=factory_ids,
    )


async def get_audit_program_factories(
    db: AsyncSession,
    program_id: uuid.UUID,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> AuditProgramFactoriesResponse:
    """Get target factories for an audit program.

    Args:
        accessible_factory_ids: None means all factories (GROUP ADMIN), otherwise filter.
    """
    program = await db.get(AuditProgram, program_id)
    if not program:
        raise ValueError("审核项目不存在")

    stmt = (
        select(AuditProgramTargetFactory.factory_id)
        .where(AuditProgramTargetFactory.program_id == program_id)
    )
    if accessible_factory_ids is not None:
        stmt = stmt.where(AuditProgramTargetFactory.factory_id.in_(accessible_factory_ids))
    rows = await db.execute(stmt)
    factory_ids = [row[0] for row in rows.all()]

    f_rows = await db.execute(
        select(Factory.id, Factory.code).where(Factory.id.in_(factory_ids))
    )
    id_to_code = {row[0]: row[1] for row in f_rows.all()}

    return AuditProgramFactoriesResponse(
        program_id=program_id,
        factory_ids=factory_ids,
        factory_codes=[id_to_code.get(fid, "") for fid in factory_ids],
    )


async def add_factory_to_audit_program(
    db: AsyncSession,
    program_id: uuid.UUID,
    factory_id: uuid.UUID,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> AuditProgramFactoriesResponse:
    """Add a factory to an audit program."""
    program = await db.get(AuditProgram, program_id)
    if not program:
        raise ValueError("审核项目不存在")

    factory = await db.get(Factory, factory_id)
    if not factory:
        raise ValueError("工厂不存在")

    existing = await db.scalar(
        select(AuditProgramTargetFactory)
        .where(AuditProgramTargetFactory.program_id == program_id)
        .where(AuditProgramTargetFactory.factory_id == factory_id)
    )
    if existing:
        raise ValueError("该工厂已分配到此审核项目")

    db.add(AuditProgramTargetFactory(program_id=program_id, factory_id=factory_id))
    await db.flush()

    return await get_audit_program_factories(db, program_id, accessible_factory_ids=accessible_factory_ids)


async def remove_factory_from_audit_program(
    db: AsyncSession,
    program_id: uuid.UUID,
    factory_id: uuid.UUID,
    accessible_factory_ids: list[uuid.UUID] | None = None,
) -> AuditProgramFactoriesResponse:
    """Remove a factory from an audit program."""
    link = await db.scalar(
        select(AuditProgramTargetFactory)
        .where(AuditProgramTargetFactory.program_id == program_id)
        .where(AuditProgramTargetFactory.factory_id == factory_id)
    )
    if not link:
        raise ValueError("该工厂未分配到此审核项目")

    await db.delete(link)
    await db.flush()

    return await get_audit_program_factories(db, program_id, accessible_factory_ids=accessible_factory_ids)
