"""Business applicability is independent of the host's R7 release authority."""
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import or_, select

from app.core.permissions import Module, PermissionLevel
from app.models.agent_pfmea_impact import FmeaImpactMapping
from app.models.apqp import APQPProject
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.models.fmea_version import FMEAVersion
from app.models.supplier import SupplierPPAPSubmission
from app.services.capa_current_access import current_module_access
from app.services.fmea_impact_projection import ApprovedImpactTarget, read_approved_snapshot, read_approved_target
from app.services.version_service import get_latest_approved_cp_version, verify_cp_version


@dataclass(frozen=True)
class Basis:
    kind: str | None
    label: str
    source: tuple
    part: str | None
    drawing: str | None


def _digest(*facts):
    return sha256(repr(facts).encode()).hexdigest()


async def _relations(db, report, levels):
    """Only follow typed links from a report or its exact part and drawing revision."""
    c = CAPAEightD
    evidence = c.gate_evidence
    fact = evidence["d2_fact_history"][-1]["fact"]
    row = (await db.execute(select(
        c.fmea_ref_id, c.supplier_id, evidence["part_no"].astext, evidence["part_revision"].astext,
        fact["part_no"].astext, fact["part_revision"].astext,
    ).where(c.report_id == report.report_id).with_for_update(read=True))).one()
    linked, supplier, number, revision, measured, drawing = row
    part, rev = (number, revision) if number or revision else (measured, drawing)
    result = {}
    if (number and measured and number != measured) or (revision and drawing and revision != drawing):
        return result
    if linked:
        result[linked] = Basis(None, "8D 报告直接关联的 FMEA", (linked, number, revision, measured, drawing), part, rev)
    if not part or not rev or levels.get(Module.PLANNING, 0) < PermissionLevel.VIEW:
        return result

    def scoped(table):
        return (table.factory_id == report.factory_id, table.product_line_code == report.product_line_code)

    project = APQPProject
    # Some APQP projects carry their own confirmed product coordinates, others
    # only link a PPAP submission. Never infer a product from its display name.
    project_part = project.plan_data["part_no"].astext
    project_rev = project.plan_data["drawing_revision"].astext
    projects = select(
        project.project_id, project.project_code, project.product_name, project.updated_at,
        project.dfmea_id, project.pfmea_id,
    ).where(*scoped(project), project.project_status.in_(("active", "completed")),
            project_part == part, project_rev == rev)
    for p in (await db.execute(projects.order_by(project.project_id).with_for_update(read=True))).all():
        label = f"零件 {part} · 图纸 {rev} → APQP {p.project_code} · {p.product_name}"
        for kind, identifier in (("DFMEA", p.dfmea_id), ("PFMEA", p.pfmea_id)):
            if identifier:
                result.setdefault(identifier, Basis(kind, label, tuple(p), part, rev))

    ppap = SupplierPPAPSubmission
    if levels.get(Module.PPAP, 0) >= PermissionLevel.VIEW:
        statement = select(
            project.project_id, project.project_code, project.product_name, project.updated_at,
            project.dfmea_id, project.pfmea_id, ppap.submission_id, ppap.ppap_no,
            ppap.revision, ppap.approved_at, ppap.updated_at,
        ).join(ppap, ppap.submission_id == project.ppap_submission_id).where(
            *scoped(project), *scoped(ppap), project.project_status.in_(("active", "completed")),
            or_(project_part.is_(None), project_part == part),
            or_(project_rev.is_(None), project_rev == rev),
            ppap.part_no == part, ppap.drawing_revision == rev, ppap.status == "approved",
            ppap.approved_by.is_not(None), ppap.approved_at.is_not(None),
        )
        if supplier:
            statement = statement.where(ppap.supplier_id == supplier)
        for p in (await db.execute(statement.order_by(project.project_id).with_for_update(read=True))).all():
            label = (f"零件 {part} · 图纸 {rev} → 已批准 PPAP {p.ppap_no} 第 {p.revision} 版"
                     f" → APQP {p.project_code} · {p.product_name}")
            for kind, identifier in (("DFMEA", p.dfmea_id), ("PFMEA", p.pfmea_id)):
                if identifier:
                    result.setdefault(identifier, Basis(kind, label, (supplier, *p), part, rev))

    cp = ControlPlan
    plans = await db.scalars(select(cp).where(
        *scoped(cp), cp.part_no == part, cp.drawing_rev == rev, cp.phase == "production",
        cp.status == "approved", cp.fmea_ref_id.is_not(None),
    ).order_by(cp.cp_id).with_for_update(read=True).execution_options(populate_existing=True))
    for plan in plans:
        version = await get_latest_approved_cp_version(db, plan)
        if not version or not isinstance(version.header_snapshot, dict):
            continue
        header = version.header_snapshot
        if (header.get("part_no") != part or header.get("drawing_rev") != rev
                or header.get("fmea_ref_id") != str(plan.fmea_ref_id)
                or header.get("phase") != "production" or header.get("product_line_code") != report.product_line_code
                or not await verify_cp_version(db, version.version_id)):
            continue
        label = f"零件 {part} · 图纸 {rev} → 已批准量产控制计划 {plan.document_no} v{version.major_no}.0"
        result.setdefault(plan.fmea_ref_id, Basis("PFMEA", label,
            (plan.cp_id, version.version_id, version.sha256_hash), part, rev))
    return result


@dataclass(frozen=True)
class Candidate:
    target: ApprovedImpactTarget
    basis: Basis
    basis_hash: str
    last: FmeaImpactMapping | None

    @property
    def mapping_id(self):
        if self.last and self.last.confirmed and self.last.basis_hash == self.basis_hash:
            return self.last.mapping_id
        return None

    @property
    def token(self):
        return _digest(self.basis_hash, self.target.version_id, self.target.sha256_hash,
                       self.last.mapping_id if self.last else None)

    def display(self, enrolled, editable):
        target = self.target
        return dict(fmeaId=target.fmea_id, documentNo=target.document_no, title=target.title,
                    type=target.fmea_type, basis=self.basis.label, token=self.token, versionId=target.version_id,
                    versionLabel=f"v{target.major_no}.0", confirmed=self.mapping_id is not None,
                    confirmedAt=self.last.created_at if self.mapping_id else None,
                    enrolled=target.fmea_id in enrolled, canChange=editable)


async def candidates(db, scope, report, *, target=None):
    """Call under report and employee locks after authorizing the formal report sources."""
    levels, _, _ = await current_module_access(db, scope, Module.FMEA, PermissionLevel.VIEW)
    if getattr(scope, "effective_factory_id", None) not in (None, report.factory_id):
        raise PermissionError()
    links = await _relations(db, report, levels)
    if target:
        links = {target.fmea_id: links[target.fmea_id]} if target.fmea_id in links else {}
    if not links:
        return {}
    mapping = FmeaImpactMapping
    rows = await db.scalars(select(mapping).where(
        mapping.report_id == report.report_id, mapping.fmea_id.in_(links),
    ).distinct(mapping.fmea_id).order_by(mapping.fmea_id, mapping.sequence.desc()))
    latest = {row.fmea_id: row for row in rows}
    result = {}
    for identifier, basis in links.items():
        try:
            approved = target or await read_approved_target(db, scope, identifier, factory_id=report.factory_id,
                product_line_code=report.product_line_code, lock=True)
        except LookupError:
            continue
        if basis.kind and basis.kind != approved.fmea_type:
            continue
        graph = FMEAVersion.snapshot
        coordinates = (await db.execute(select(
            graph["part_no"].astext, graph["metadata"]["part_no"].astext,
            graph["drawing_revision"].astext, graph["metadata"]["drawing_revision"].astext,
        ).join(FMEADocument, FMEADocument.fmea_id == FMEAVersion.fmea_id).where(
            FMEAVersion.version_id == approved.version_id, FMEADocument.fmea_id == identifier,
            FMEADocument.status != "archived",
        ))).one_or_none()
        if not coordinates or any(expected and actual and expected != actual for expected, actual in zip(
            (basis.part, basis.part, basis.drawing, basis.drawing), coordinates,
        )):
            continue
        # Confirm the document relationship, not perpetual use of one graph.
        # Every assessment still pins the current approval and verifies its hash.
        key = _digest(report.report_id, report.factory_id, report.product_line_code, identifier,
                      approved.fmea_type, approved.scope_generation, basis)
        result[identifier] = Candidate(approved, basis, key, latest.get(identifier))
    return result


async def require_mapping(db, scope, report, target):
    current = (await candidates(db, scope, report, target=target)).get(target.fmea_id)
    if not current or not current.mapping_id:
        raise PermissionError()
    return current.mapping_id


async def record(db, scope, report, body):
    current = (await candidates(db, scope, report)).get(body.fmeaId)
    if not current:
        raise PermissionError()
    if (body.token != current.token or body.versionId != current.target.version_id
            or body.confirm == bool(current.mapping_id)):
        raise ValueError("Applicability changed")
    if body.confirm:
        await read_approved_snapshot(db, scope, body.fmeaId, factory_id=report.factory_id,
            product_line_code=report.product_line_code, expected_version_id=body.versionId)
    entry = FmeaImpactMapping(mapping_id=uuid4(), report_id=report.report_id, fmea_id=body.fmeaId,
        actor_id=scope.user.user_id, version_id=body.versionId, basis_hash=current.basis_hash,
        confirmed=body.confirm, sequence=current.last.sequence + 1 if current.last else 1)
    db.add(entry)
    db.add(AuditLog(table_name=entry.__tablename__, record_id=entry.mapping_id, operated_by=entry.actor_id,
        factory_id=report.factory_id, action="FMEA_IMPACT_MAPPING", changed_fields={
            "report_id": str(entry.report_id), "fmea_id": str(entry.fmea_id), "confirmed": entry.confirmed,
            "version_id": str(entry.version_id), "basis_hash": entry.basis_hash, "sequence": entry.sequence,
        }))
    await db.flush()
