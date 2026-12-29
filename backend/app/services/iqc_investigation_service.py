"""Prepare scoped IQC advice. The only confirmation releases text for copying."""
import json
from dataclasses import dataclass, replace
from hashlib import sha256

from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from app.config import settings
from app.core.factory_scope import is_factory_visible
from app.core.permissions import Module, PermissionLevel
from app.models.capa import CAPAEightD
from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem
from app.models.iqc_inventory_event import IqcInventoryEvent
from app.models.product_line import ProductLine
from app.models.supplier import SupplierSCAR
from app.models.user import User
from app.schemas.iqc_investigation import (
    InvestigationFacts, InvestigationGap, InvestigationLink, InvestigationPreview, InvestigationRecord, InvestigationStep,
)
from app.services.agent import pi_agent, provider_adapter
from app.services.agent.assistant_capacity import inference_slot
from app.services.agent.delivery import chat_delivery
from app.services.agent_runtime.control_authority_fence import lock_employee_acl
from app.services.capa_current_access import current_module_access
from app.services.capa_d4_material import authorize_root
from app.services.capa_legacy_capture import authorize_bound_sources
from app.services.egress_guard import with_delivery_guard

_FAMILY_LIMIT = 20
_LINK_LIMIT = 10
_OUTCOMES = {"rejected": "拒收", "concession": "让步接收"}


class InvestigationChanged(ValueError):
    """The authorized review input no longer matches the preview."""


def enabled() -> bool:
    return (settings.AGENT_R7_IQC_INVESTIGATION_ENABLED and settings.AGENT_TASK_RUNTIME_ENABLED
            and settings.TENANT_MODE == "dev")


def eligible(inspection) -> bool:
    return (inspection.status in {"judged", "closed"} and inspection.inspection_result in _OUTCOMES
            and inspection.judged_at is not None and inspection.judged_by is not None)


async def _access(db, scope, row, levels, factories, lines):
    if (row is None or levels.get(Module.AGENT_TASK, PermissionLevel.NONE) < PermissionLevel.CREATE
            or not is_factory_visible(row.factory_id, scope)
            or (factories.accessible_factory_ids is not None and row.factory_id not in factories.accessible_factory_ids)
            or any(line.mode != "ALL" and row.product_line_code not in (line.codes or ())
                   for line in (scope.pl_scope, lines))):
        raise PermissionError
    if row.product_line_code is not None and await db.scalar(select(ProductLine.factory_id).where(
            ProductLine.code == row.product_line_code)) != row.factory_id:
        raise PermissionError


async def available(db, scope, inspection) -> bool:
    if not enabled() or not eligible(inspection):
        return False
    try:
        await _access(db, scope, inspection, *await current_module_access(db, scope, Module.IQC, PermissionLevel.VIEW))
    except PermissionError:
        return False
    return True


def _same_supply(model, row):
    return (model.factory_id == row.factory_id,
            model.product_line_code.is_not_distinct_from(row.product_line_code),
            model.supplier_id == row.supplier_id)


async def _linked(db, scope, row, family, levels):
    ids = [member.inspection_id for member in family]
    links = []
    scars = []
    if levels.get(Module.SCAR, PermissionLevel.NONE) >= PermissionLevel.VIEW:
        scars = (await db.execute(select(SupplierSCAR.scar_id, SupplierSCAR.scar_no, SupplierSCAR.capa_ref_id)
            .where(*_same_supply(SupplierSCAR, row), or_(
                SupplierSCAR.scar_id.in_([member.linked_scar_id for member in family if member.linked_scar_id]),
                (SupplierSCAR.source_type == "iqc") & SupplierSCAR.source_id.in_(ids),
            )).order_by(SupplierSCAR.scar_id).limit(_LINK_LIMIT))).all()
        links.extend(InvestigationLink(number=scar.scar_no, href=f"/scars/{scar.scar_id}") for scar in scars)
    if levels.get(Module.CAPA, PermissionLevel.NONE) >= PermissionLevel.VIEW:
        direct = [member.linked_capa_id for member in family if member.linked_capa_id]
        direct.extend(scar.capa_ref_id for scar in scars if scar.capa_ref_id)
        candidates = (await db.scalars(select(CAPAEightD.report_id).where(*_same_supply(CAPAEightD, row), or_(
            CAPAEightD.report_id.in_(direct), CAPAEightD.scar_ref_id.in_([scar.scar_id for scar in scars]),
            *(CAPAEightD.gate_evidence["sources"].contains([{
                "kind": "iqc_inspection", "record_id": str(member.inspection_id), "document_no": member.inspection_no,
            }]) for member in family),
        )).order_by(CAPAEightD.report_id).limit(_LINK_LIMIT))).all()
        for report_id in candidates:
            try:
                await authorize_root(db, scope.user.user_id, report_id)
                await authorize_bound_sources(db, scope.user.user_id, report_id, d_step="d5")
            except (PermissionError, LookupError):
                continue
            number = await db.scalar(select(CAPAEightD.document_no).where(
                CAPAEightD.report_id == report_id, *_same_supply(CAPAEightD, row)))
            if number:
                links.append(InvestigationLink(number=number, href=f"/capa/{report_id}"))
    return links


_MEMBER_COLUMNS = (
    IqcInspection.inspection_id, IqcInspection.inspection_no, IqcInspection.factory_id,
    IqcInspection.product_line_code, IqcInspection.supplier_id, IqcInspection.status,
    IqcInspection.inspection_result, IqcInspection.parent_inspection_id, IqcInspection.re_inspection,
    IqcInspection.judged_by, IqcInspection.judged_at, IqcInspection.updated_at,
    IqcInspection.linked_scar_id, IqcInspection.linked_capa_id,
)


@dataclass(frozen=True)
class Snapshot:
    version: str
    facts: InvestigationFacts
    records: list[InvestigationRecord]
    links: list[InvestigationLink]
    gaps: list[InvestigationGap]
    draft: str | None

    def next_steps(self) -> list[InvestigationStep]:
        steps: list[InvestigationStep] = ["review_existing" if self.links else "check_existing"]
        if self.gaps:
            steps.append("complete_evidence")
        if "reinspection" in self.gaps:
            steps.append("verify_reinspection")
        return steps


async def _snapshot(db, scope, inspection_id) -> Snapshot:
    if not enabled():
        raise PermissionError
    levels, factories, lines = await current_module_access(db, scope, Module.IQC, PermissionLevel.VIEW)
    anchor = (await db.execute(select(*_MEMBER_COLUMNS).where(
        IqcInspection.inspection_id == inspection_id))).one_or_none()
    await _access(db, scope, anchor, levels, factories, lines)
    if not eligible(anchor):
        raise PermissionError

    related = select(IqcInspection.inspection_id, IqcInspection.parent_inspection_id).where(
        IqcInspection.inspection_id == inspection_id, *_same_supply(IqcInspection, anchor),
    ).cte("investigation_family", recursive=True)
    member = aliased(IqcInspection)
    related = related.union(select(member.inspection_id, member.parent_inspection_id).join(related, or_(
        member.inspection_id == related.c.parent_inspection_id,
        member.parent_inspection_id == related.c.inspection_id,
    )).where(*_same_supply(member, anchor)))
    bounded = select(related.c.inspection_id).limit(_FAMILY_LIMIT + 1).subquery()
    family = (await db.execute(select(*_MEMBER_COLUMNS).join(bounded,
        IqcInspection.inspection_id == bounded.c.inspection_id,
    ).order_by(IqcInspection.re_inspection, IqcInspection.inspection_id))).all()
    complete = (len(family) <= _FAMILY_LIMIT and any(row.parent_inspection_id is None and not row.re_inspection
                                                  for row in family))
    family = family if complete else [anchor]
    # Use only the currently scoped formal inspection. Cap text at selection.
    fact = (await db.execute(select(
        IqcInspection.part_no, IqcInspection.part_name, IqcInspection.lot_no, IqcInspection.sample_qty,
        IqcInspection.inspection_date, func.left(IqcInspection.defect_description, 1500).label("observation"),
    ).where(IqcInspection.inspection_id == inspection_id, *_same_supply(IqcInspection, anchor),
            IqcInspection.updated_at == anchor.updated_at))).one_or_none()
    if fact is None:
        raise InvestigationChanged
    items = (await db.scalars(select(IqcInspectionItem.item_name).where(
        IqcInspectionItem.inspection_id == inspection_id, IqcInspectionItem.result == "fail",
        IqcInspectionItem.factory_id == anchor.factory_id,
    ).order_by(IqcInspectionItem.sort_order, IqcInspectionItem.item_id).limit(10))).all()
    observed = (fact.observation or "").strip()
    if anchor.inspection_result == "concession":
        observed = "" if observed.startswith("让步接收原因: ") else observed.split("; 让步接收: ", 1)[0].strip()
    if not observed and items:
        observed = "正式检验项目判定不合格：" + "、".join(items)
    event_rows = (await db.execute(select(IqcInventoryEvent.inspection_id, IqcInventoryEvent.kind,
                                         func.max(IqcInventoryEvent.sequence)).where(
        IqcInventoryEvent.inspection_id.in_([member.inspection_id for member in family]),
        IqcInventoryEvent.kind.in_(["concession", "amendment"]),
    ).group_by(IqcInventoryEvent.inspection_id, IqcInventoryEvent.kind)
      .order_by(IqcInventoryEvent.inspection_id, IqcInventoryEvent.kind))).all()
    events = {row.kind for row in event_rows}
    records = [InvestigationRecord(number=member.inspection_no, outcome=member.inspection_result,
                                   is_reinspection=member.re_inspection) for member in family]
    links = await _linked(db, scope, anchor, family, levels)
    gaps: list[InvestigationGap] = []
    part = fact.part_no or fact.part_name
    concession = anchor.inspection_result == "concession" or any(
        row.kind == "concession" and row.inspection_id == inspection_id for row in event_rows)
    facts = InvestigationFacts(part=part, lot=fact.lot_no,
        inspection_date=fact.inspection_date.isoformat() if fact.inspection_date else None,
        observation=observed or None, concession_recorded=concession)
    for key, value in (("part", part), ("lot", fact.lot_no), ("observed_date", fact.inspection_date),
                       ("observation", observed)):
        if not value or not str(value).strip():
            gaps.append(key)
    if not complete or any(member.judged_at is None or member.inspection_result == "pending" for member in family):
        gaps.append("reinspection")
    if "amendment" in events:
        gaps.append("amendment")
    draft = None
    if not gaps:
        sample = str(fact.sample_qty) if fact.sample_qty else "未记录"
        outcome = _OUTCOMES[anchor.inspection_result]
        disposition = "有让步记录，实际处置另行核对。" if concession else ""
        draft = (
            f"{fact.inspection_date}，来料检验单 {anchor.inspection_no} 对物料 {part}、批次 {fact.lot_no} "
            f"实施检验，抽样量 {sample}。记录现象：{observed}。正式判定：{outcome}。{disposition}"
            "上述描述仅覆盖该检验记录，原因和实际处置待核对。"
        )
    binding = db.info["tenant_binding"]
    inputs = (binding.tenant_id, binding.generation, scope.user.user_id, list(fact),
              [list(member) for member in family], items, [list(event) for event in event_rows], gaps, draft,
              [link.model_dump() for link in links])
    version = sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()
    return Snapshot(version, facts, records, links, gaps, draft)


async def prepare(db, scope, inspection_id) -> InvestigationPreview:
    # Rollback around inference must not expire the identity used for rechecks.
    actor = scope.user.user_id
    scope = replace(scope, user=User(user_id=actor))
    snapshot = await _snapshot(db, scope, inspection_id)
    steps = snapshot.next_steps()
    tenant = db.info["tenant_binding"].schema_name
    async_engine = db.bind
    await db.rollback()

    async def check_current():
        try:
            if (await _snapshot(db, scope, inspection_id)).version != snapshot.version:
                raise InvestigationChanged
        finally:
            if db.in_transaction():
                await db.rollback()

    # The provider receives only enumerated gap and action codes. The bridge
    # never sees the formal record, identifiers, draft, or provider credentials.
    async def infer(_):
        client = await provider_adapter.build_client(db)
        await db.rollback()
        prompt = "为来料调查选择优先复核事项。只返回 JSON 对象，字段 next_step。" + json.dumps({
            "allowed_steps": steps, "evidence_gaps": snapshot.gaps,
        })
        result = await with_delivery_guard(check_current, lambda: provider_adapter.complete_json(client, prompt, {}))
        step = result.get("next_step") if isinstance(result, dict) and set(result) == {"next_step"} else None
        if not isinstance(step, str) or step not in steps:
            raise pi_agent.PiUnavailable()
        return chat_delivery(step)

    async def execute(_):
        raise pi_agent.PiUnavailable()

    async with inference_slot(async_engine, tenant, actor):
        delivery = await pi_agent.run_agent([], infer, execute, max_turns=1, timeout=30)
    await lock_employee_acl(db, (actor,))
    if (await _snapshot(db, scope, inspection_id)).version != snapshot.version:
        raise InvestigationChanged
    return InvestigationPreview(version=snapshot.version, facts=snapshot.facts,
                                records=snapshot.records, investigations=snapshot.links,
                                gaps=snapshot.gaps, next_step=delivery.message, d2_draft=snapshot.draft)


async def confirm(db, scope, inspection_id, version: str) -> str:
    if not enabled():
        raise PermissionError
    await lock_employee_acl(db, (scope.user.user_id,))
    current = await _snapshot(db, scope, inspection_id)
    if current.version != version or current.draft is None:
        raise InvestigationChanged
    return current.draft
