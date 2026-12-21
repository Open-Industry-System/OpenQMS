"""Store D5 actions, D6 measured effectiveness and containment release."""

import math
import uuid
from datetime import UTC, datetime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.customer_quality import CustomerComplaint
from app.models.iqc_inspection import IqcInspection
from app.schemas.capa import CAPACreate
from app.schemas.capa_gate_evidence import (
    ContainmentRelease, CorrectiveAction, EffectivenessVerification, RecurrenceCreate, ReopenRequest,
)
from app.services.apqp_participants import active_participant
from app.state_machines.eightd_state import capa_open_clause


def records(capa: CAPAEightD, key: str) -> list[dict]:
    return (capa.gate_evidence or {}).get(key, [])


def _record(capa: CAPAEightD, key: str, value: dict) -> None:
    capa.gate_evidence = (capa.gate_evidence or {}) | {key: [*records(capa, key), value]}


async def prepare_origin(
    db: AsyncSession, request: CAPACreate, factory_id: uuid.UUID,
) -> tuple[dict | None, uuid.UUID | None]:
    origin = request.origin
    if origin is None:
        return None, None
    if any(not (value or "").strip() for value in (request.part_no, request.part_revision, request.lot_no, origin.document_no)):
        raise ValueError("录入 8D 来源时须同时登记零件、图纸版本和批次")
    if origin.kind == "internal_incident":
        if not (origin.evidence_ref or "").strip():
            raise ValueError("内部异常须关联原始现场凭证")
    else:
        inspection = await db.get(IqcInspection, origin.record_id, with_for_update={"of": IqcInspection}) if origin.record_id else None
        if (not inspection or inspection.factory_id != factory_id or inspection.product_line_code != request.product_line_code
                or inspection.inspection_no != origin.document_no or inspection.part_no != request.part_no
                or inspection.lot_no != request.lot_no or inspection.supplier_id != request.supplier_id
                or (inspection.part_revision and inspection.part_revision != request.part_revision)):
            raise ValueError("来料来源与 8D 工厂、产品线、供应商或零件批次不符")
        existing = await db.scalar(select(CAPAEightD.report_id).where(
            CAPAEightD.factory_id == factory_id, CAPAEightD.product_line_code == request.product_line_code,
            CAPAEightD.status.not_in(("D8_CLOSURE", "ARCHIVED")),
            CAPAEightD.gate_evidence["sources"].contains([{"kind": origin.kind, "record_id": str(origin.record_id)}]),
        ).order_by(CAPAEightD.created_at).limit(1))
        if existing:
            return None, existing
    data = {"part_no": request.part_no.strip(), "part_revision": request.part_revision.strip(),
            "lot_no": request.lot_no.strip(), "sources": [origin.model_dump(mode="json", exclude_none=True)]}
    return data, None


async def linked_sources(db: AsyncSession, capa: CAPAEightD) -> list[dict]:
    complaints = (await db.execute(select(CustomerComplaint.complaint_id, CustomerComplaint.complaint_no).where(
        CustomerComplaint.capa_ref_id == capa.report_id, CustomerComplaint.factory_id == capa.factory_id,
        CustomerComplaint.product_line_code == capa.product_line_code,
    ).order_by(CustomerComplaint.complaint_no))).all()
    findings = (await db.execute(select(AuditFinding.finding_id, AuditPlan.plan_no, AuditFinding.customer_finding_no)
        .join(AuditPlan, AuditPlan.audit_id == AuditFinding.audit_id).where(
            AuditFinding.capa_ref_id == capa.report_id, AuditFinding.factory_id == capa.factory_id,
            AuditPlan.factory_id == capa.factory_id, AuditPlan.product_line_code == capa.product_line_code,
        ).order_by(AuditPlan.plan_no, AuditFinding.finding_id))).all()
    return [
        *capa.sources,
        *({"kind": "complaint", "record_id": str(identifier), "document_no": number} for identifier, number in complaints),
        *({"kind": "audit_finding", "record_id": str(identifier), "document_no": finding_no or plan_no}
          for identifier, plan_no, finding_no in findings),
    ]


def owner_ids(team: list | None) -> list[uuid.UUID]:
    members = []
    for member in team or []:
        if isinstance(member, dict) and member.get("role") in {"负责人", "组长", "owner", "team_lead"}:
            try:
                members.append(uuid.UUID(str(member["user_id"])))
            except (KeyError, ValueError, TypeError):
                continue
    return members


async def require_team_owner(db: AsyncSession, capa: CAPAEightD) -> None:
    if not capa.d1_team and not capa.sources:
        return
    owners = owner_ids(capa.d1_team)
    if (len(owners) != 1 or not capa.due_date
            or not await active_participant(db, owners[0], capa.factory_id, capa.product_line_code)):
        raise ValueError("D1 须指定一名本厂线启用负责人并填写期限")


async def current_tasks(db: AsyncSession, actor_id: uuid.UUID, factory_ids, line_codes) -> list[dict]:
    query = select(CAPAEightD).where(capa_open_clause(CAPAEightD.status), CAPAEightD.due_date.is_not(None),
                                  CAPAEightD.d1_team.contains([{"user_id": str(actor_id)}]))
    if factory_ids is not None:
        query = query.where(CAPAEightD.factory_id.in_(factory_ids))
    if line_codes is not None:
        query = query.where(CAPAEightD.product_line_code.in_(line_codes))
    tasks = []
    for report in await db.scalars(query):
        if actor_id in owner_ids(report.d1_team):
            tasks.append({
                "task_kind": "capa_owner", "task_id": f"capa-owner:{report.report_id}", "source_id": str(report.report_id),
                "owner_id": str(actor_id), "due_date": report.due_date.isoformat(), "title": report.title,
                "record_url": f"/capa/{report.report_id}", "status": "pending",
            })
    return tasks


def record_problem_fact(capa: CAPAEightD, fact: dict | None, reason: str | None, actor_id: uuid.UUID) -> None:
    if capa.status != "D2_DESCRIPTION" or not fact:
        raise ValueError("问题事实仅可在 D2 阶段登记")
    if any(not isinstance(fact.get(key), str) or not fact[key].strip() for key in ("process_step", "part_no", "part_revision", "lot_no", "characteristic")):
        raise ValueError("问题事实须有工序、零件、图纸、批次和量测特性")
    if any(getattr(capa, key) and getattr(capa, key) != fact[key] for key in ("part_no", "part_revision", "lot_no")):
        raise ValueError("实测零件或批次与 8D 范围不符")
    quantity, sample, failed, sorted_failed = (fact.get(key) for key in ("lot_quantity", "sample_size", "sample_nonconforming", "lot_nonconforming"))
    if (any(type(value) is not int for value in (quantity, sample, failed)) or not 0 <= failed <= sample <= quantity
            or sample <= 0 or (sorted_failed is not None and (type(sorted_failed) is not int or not failed <= sorted_failed <= quantity))):
        raise ValueError("抽样和全数分选数量与批次总量不一致")
    attachments, readings = fact.get("attachments"), fact.get("recorded_mm")
    if (fact.get("unit") != "mm" or not isinstance(readings, list) or len(readings) < failed
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in readings)):
        raise ValueError("问题量测须保存原始毫米值")
    if not isinstance(attachments, list) or not attachments or any(
        not isinstance(item, dict) or not item.get("reference") or item.get("lot_no") != fact["lot_no"] for item in attachments
    ):
        raise ValueError("须附上匹配批次的原始量测来源")
    if capa.d2_fact == fact:
        return
    if capa.d2_fact_history and not (reason or "").strip():
        raise ValueError("更正问题事实须填写原因")
    _record(capa, "d2_fact_history", {"fact": fact, "reason": reason, "recorded_by": str(actor_id),
                                     "recorded_at": datetime.now(UTC).isoformat()})


async def _confirmed_causes(db: AsyncSession, capa: CAPAEightD) -> list[CapaRootCauseVerification]:
    return list(await db.scalars(select(CapaRootCauseVerification).where(
        CapaRootCauseVerification.capa_id == capa.report_id, CapaRootCauseVerification.factory_id == capa.factory_id,
        CapaRootCauseVerification.conclusion == "passed", CapaRootCauseVerification.verified_by.is_not(None),
    )))


async def visible_actions(db: AsyncSession, capa: CAPAEightD, scope) -> list[dict]:
    from app.services.capa_d5_measures import action_measures
    from app.services.capa_verification_sources import authorize_verifications

    actions = records(capa, "corrective_actions")
    visible = None
    if any(row.get("measure_id") for row in actions):
        visible = await action_measures(db, scope, capa.report_id)
        actions = [row for row in actions if not row.get("measure_id")
                   or visible.get(row["measure_id"]) == row["verification_id"]]
    for verification_id in {row["verification_id"] for row in actions}:
        await authorize_verifications(db, capa.report_id, actor_id=scope.user.user_id,
            verification_id=uuid.UUID(verification_id))
    if visible is not None and visible != await action_measures(db, scope, capa.report_id):
        raise PermissionError("D5 view changed")
    return actions


async def add_action(db: AsyncSession, capa: CAPAEightD, request: CorrectiveAction, actor_id: uuid.UUID) -> dict:
    if capa.status != "D5_CORRECTION":
        raise ValueError("永久纠正措施须在 D5 阶段登记")
    from app.services.capa_verification_sources import authorize_verifications

    if request.measure_id:
        from types import SimpleNamespace

        from app.core.permissions import PermissionLevel
        from app.services.capa_current_access import current_capa_actor_access
        from app.services.capa_d5_correction_material import complete_material_version
        from app.services.capa_d5_measures import action_measures

        scope = SimpleNamespace(user=SimpleNamespace(user_id=actor_id))
        await complete_material_version(db, scope, capa.report_id, lock=True)
    await authorize_verifications(db, capa.report_id, actor_id=actor_id,
        verification_id=request.verification_id, lock=True)
    cause = await db.scalar(select(CapaRootCauseVerification).where(
        CapaRootCauseVerification.verification_id == request.verification_id,
        CapaRootCauseVerification.capa_id == capa.report_id,
        CapaRootCauseVerification.factory_id == capa.factory_id,
        CapaRootCauseVerification.conclusion == "passed",
        CapaRootCauseVerification.verified_by.is_not(None),
    ))
    if not cause:
        raise ValueError("措施必须关联本 8D 已确认的根因")
    if not await active_participant(db, request.owner_id, capa.factory_id, capa.product_line_code):
        raise ValueError("纠正责任人须有当前厂线的有效授权")
    entry = request.model_dump(mode="json", exclude_none=True, exclude={"expected_measure_version"})
    entry.update(action_id=str(uuid.uuid4()), created_by=str(actor_id), created_at=datetime.now(UTC).isoformat())
    if request.measure_id:
        await current_capa_actor_access(db, actor_id, PermissionLevel.EDIT)
        await action_measures(db, scope, capa.report_id, request=request)
        if any(row.get("measure_id") == entry["measure_id"] for row in records(capa, "corrective_actions")):
            raise ValueError("该措施已登记执行信息")
    else:
        entry["cause"] = cause.root_cause_text
    _record(capa, "corrective_actions", entry)
    changes = {key: entry[key] for key in ("action_id", "verification_id", "measure_id") if key in entry}
    await _commit(db, capa, actor_id, "D5_ACTION_RECORDED", changes)
    return entry


async def require_actions(db: AsyncSession, capa: CAPAEightD) -> None:
    causes = await _confirmed_causes(db, capa)
    entries = records(capa, "corrective_actions")
    linked = [entry for entry in entries if entry.get("measure_id")]
    if linked:
        from app.services.capa_d5_measures import business_measures

        measures = await business_measures(db, capa.report_id)
        if any(measures.get(entry["measure_id"]) != entry["verification_id"] for entry in linked):
            raise ValueError("正式措施与已确认根因的关联无效")
    actions = {entry["verification_id"] for entry in entries}
    if not causes or any(str(cause.verification_id) not in actions for cause in causes):
        raise ValueError("D5 每项已确认根因都须有永久措施、责任人及验证方式")


async def add_verification(db: AsyncSession, capa: CAPAEightD, request: EffectivenessVerification, actor_id: uuid.UUID) -> dict:
    if capa.status != "D6_VERIFICATION":
        raise ValueError("效果验证须在 D6 阶段登记")
    criteria = request.criteria
    if criteria.diameter_lower_mm > criteria.diameter_upper_mm or criteria.max_nonconforming_per_lot > criteria.minimum_sample_per_lot:
        raise ValueError("效果验证的量测区间、抽样或允许不合格数无效")
    scope = (capa.gate_evidence or {}).get("part_no")
    drawing = (capa.gate_evidence or {}).get("part_revision")
    if (scope and criteria.part_no != scope) or (drawing and criteria.spec_revision != drawing):
        raise ValueError("效果验证准则的零件或图纸与 8D 范围不符")
    issues = []
    if len(request.lots) < criteria.minimum_lots:
        issues.append("合格验证批次不足")
    if len({lot.lot_no for lot in request.lots}) < len(request.lots):
        issues.append("重复批次")
    for lot in request.lots:
        if (lot.measured_at < request.implemented_at or lot.sample_qty < criteria.minimum_sample_per_lot
                or lot.nonconforming_qty > min(criteria.max_nonconforming_per_lot, lot.sample_qty)
                or lot.spec_revision != criteria.spec_revision or lot.process_step != criteria.process_step
                or lot.part_no != criteria.part_no or lot.first_article_diameter_mm is None
                or not criteria.diameter_lower_mm <= lot.first_article_diameter_mm <= criteria.diameter_upper_mm):
            issues.append(f"批次 {lot.lot_no} 的时间、样本、工序或量测结果不符合验证准则")
    value = request.model_dump(mode="json") | {
        "verification_id": str(uuid.uuid4()), "result": "failed" if issues else "passed", "issues": issues,
        "recorded_by": str(actor_id), "recorded_at": datetime.now(UTC).isoformat(),
    }
    _record(capa, "effectiveness_verifications", value)
    await _commit(db, capa, actor_id, "D6_VERIFICATION_RECORDED", {"verification_id": value["verification_id"], "result": value["result"]})
    return value


def require_effectiveness(capa: CAPAEightD) -> dict:
    entries = records(capa, "effectiveness_verifications")
    invalidated_count = (capa.gate_evidence or {}).get("reopened_after_verifications", 0)
    if len(entries) <= invalidated_count or entries[-1]["result"] != "passed":
        raise ValueError("D6 须用已实施变更后的适用批次和实际量测验证效果")
    return entries[-1]


async def record_recurrence(
    db: AsyncSession, capa: CAPAEightD, request: RecurrenceCreate, actor_id: uuid.UUID,
) -> uuid.UUID:
    from app.services.capa_service import _create_capa_without_commit

    if capa.status not in {"D8_CLOSURE", "ARCHIVED"}:
        raise ValueError("仅已结案的 8D 可登记复发")
    if capa.lot_no and request.lot_no == capa.lot_no:
        raise ValueError("复发须绑定新的发生批次")
    for record in records(capa, "recurrences"):
        if record["source_ref"] == request.source_ref:
            if record["lot_no"] != request.lot_no:
                raise ValueError("复发来源已绑定其他批次")
            return uuid.UUID(record["report_id"])
    new_report = await _create_capa_without_commit(
        db, capa.title, f"8D-REC-{uuid.uuid4().hex[:16]}", capa.severity, None, actor_id,
        capa.product_line_code, capa.factory_id, capa.supplier_id,
    )
    new_report.d2_description = request.description
    new_report.gate_evidence = {
        "previous_report_id": str(capa.report_id), "part_no": capa.part_no,
        "part_revision": capa.part_revision, "lot_no": request.lot_no,
        "sources": [{"kind": "recurrence", "document_no": request.source_ref}],
    }
    new_report_id = new_report.report_id
    entry = {**request.model_dump(), "report_id": str(new_report_id)}
    _record(capa, "recurrences", entry)
    await _commit(db, capa, actor_id, "D8_RECURRENCE_RECORDED", entry)
    return new_report_id


async def reopen(db: AsyncSession, capa: CAPAEightD, request: ReopenRequest, actor_id: uuid.UUID) -> CAPAEightD:
    from app.services.capa_r6_local_closure import eligible, latest
    from app.services.capa_review_guard import ReviewedContentLocked

    if await eligible(db, capa.report_id) or await latest(db, capa.report_id, "prevention"):
        raise ReviewedContentLocked()
    if capa.status != "D8_CLOSURE":
        raise ValueError("仅已结案的 8D 可重新启动验证")
    approval = await db.scalar(
        select(AuditLog).where(
            AuditLog.table_name == "capa_eightd",
            AuditLog.record_id == capa.report_id,
            AuditLog.action == "D8_APPROVED",
        ).order_by(AuditLog.operated_at.desc()).limit(1)
    )
    if approval is None:
        raise ValueError("未找到原结案审批记录")
    changes = approval.changed_fields or {}
    version = changes.get("closure_version", capa.closure_version or 1)
    version_number = int(str(version).lstrip("V")) if str(version).lstrip("V").isdigit() else 1
    _record(capa, "previous_closures", {
        "version": version, "approved_by": str(approval.operated_by),
        "approved_at": approval.operated_at.isoformat(), "conclusion": changes.get("conclusion", capa.d8_closure),
        "approval_audit_id": str(approval.log_id),
    })
    evidence = dict(capa.gate_evidence)
    evidence.update(
        closure_version=version_number,
        reopened_after_verifications=len(records(capa, "effectiveness_verifications")),
        document_gate_submitted=False,
    )
    evidence.pop("lateral_assessments", None)
    capa.gate_evidence = evidence
    capa.status = "D6_VERIFICATION"
    await _commit(db, capa, actor_id, "D8_REOPENED", {
        **request.model_dump(), "old_status": "D8_CLOSURE", "new_status": capa.status,
        "closure_version": version,
    })
    await db.refresh(capa)
    return capa


async def release_containment(db: AsyncSession, capa: CAPAEightD, request: ContainmentRelease, actor_id: uuid.UUID) -> dict:
    if capa.status not in {"D6_VERIFICATION", "D7_PREVENTION", "D7_COMPLETED"} or not capa.d3_interim:
        raise ValueError("当前阶段没有可解除的临时围堵")
    verified = require_effectiveness(capa)
    requested = set(request.lots)
    eligible = {row["lot_no"] for row in verified["lots"]}
    if (str(request.verification_id) != verified["verification_id"] or request.product_line_code != capa.product_line_code
            or len(requested) != len(request.lots) or not requested <= eligible
            or any(request.effective_at < datetime.fromisoformat(row["measured_at"]) for row in verified["lots"] if row["lot_no"] in requested)):
        raise ValueError("放行批次、执行时间或厂线超出当前有效的验证范围")
    value = request.model_dump(mode="json")
    for prior in records(capa, "containment_releases"):
        if prior["execution_reference"] == request.execution_reference:
            if all(prior[key] == current for key, current in value.items()):
                return prior
            raise ValueError("执行凭证已用于其他围堵放行")
    entry = value | {"release_id": str(uuid.uuid4()), "approved_by": str(actor_id), "approved_at": datetime.now(UTC).isoformat()}
    _record(capa, "containment_releases", entry)
    await _commit(db, capa, actor_id, "D3_CONTAINMENT_RELEASED", {"release_id": entry["release_id"], "lots": request.lots})
    return entry


async def _commit(db: AsyncSession, capa: CAPAEightD, actor_id: uuid.UUID, action: str, changes: dict) -> None:
    from app.services.capa_d4_material import bump_material

    db.add(AuditLog(table_name="capa_eightd", record_id=capa.report_id, action=action, changed_fields=changes,
                    operated_by=actor_id, factory_id=capa.factory_id))
    await bump_material(db, capa.report_id)
    await db.commit()
