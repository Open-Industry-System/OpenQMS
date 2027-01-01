"""Report-level engineering review. All display data is encoded under live source locks."""
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.agent_pfmea_impact import AgentPfmeaImpactBinding, FmeaImpactDecision
from app.models.agent_runtime_event import AgentResult
from app.models.agent_task import AgentTask
from app.models.audit import AuditLog
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.fmea import FMEADocument
from app.models.user import User
from app.services.agent_runtime import pfmea_impact_history as history
from app.services.agent_runtime import pfmea_impact_tasks as tasks
from app.services.agent_runtime.control_authority_fence import ControlFenceBusy, lock_nowait, lock_employee_acl
from app.services.capa_current_access import current_module_access
from app.services.capa_d4_provenance import verification_version
from app.services.capa_impact_material import ImpactMaterialNotReady, read_material
from app.services import fmea_impact_mapping as mapping
from app.services.fmea_impact_projection import read_approved_snapshot
from app.services.fmea_impact_routing import classify, request_key, root_parts
from app.state_machines.eightd_state import is_capa_open_value

_WAITING = {
    "d4_not_verified": "等待 D4 根因验证通过并确认正式来源。",
    "d5_not_adopted": "等待正式采纳 D5 永久纠正措施。",
    "sources_unavailable": "请核实正式材料及来源。",
    "too_large": "正式材料超出评估范围，请人工核实。",
}


def enrollment(db, report_id):
    pilot = db.info.get("r7_impact_pilot")
    if pilot and pilot.automation:
        tenant = tasks._namespace(db)
        if (tenant.tenant_id, tenant.generation) == (pilot.tenant_id, pilot.tenant_generation):
            return pilot.automation.targets(report_id)
    return None


async def _documents(db, report, identifiers):
    doc = FMEADocument
    return {row.fmea_id: row for row in (await db.execute(select(
        doc.fmea_id, doc.fmea_type, doc.document_no, doc.title, doc.status, doc.r7_scope_generation,
    ).where(doc.fmea_id.in_(identifiers), doc.factory_id == report.factory_id,
            doc.product_line_code == report.product_line_code,
            doc.fmea_type.in_(("DFMEA", "PFMEA"))).order_by(doc.fmea_id).with_for_update(read=True))).all()}


async def _decisions(db, result_id):
    table = FmeaImpactDecision
    entries = (await db.execute(select(table, User.display_name, User.username).join(
        User, User.user_id == table.actor_id,
    ).where(table.result_id == result_id).order_by(table.sequence))).all()
    return [dict(choice=row.choice, reason=row.reason, by=display or name, at=row.created_at)
            for row, display, name in entries]


async def _basis(db, binding):
    v = CapaRootCauseVerification
    entry = (await db.execute(select(v.root_cause_text, v.method, v.result, v.conclusion, v.updated_at).where(
        v.verification_id == binding.capa.verification_ref, v.capa_id == binding.capa.report_id,
        v.factory_id == binding.capa.factory_id,
    ).with_for_update(read=True))).one_or_none()
    if not entry or verification_version(binding.capa.verification_ref, entry.conclusion,
                                         entry.updated_at) != binding.capa.verification_version:
        return "", "原验证记录已变化，请核实历史依据。"
    parts = root_parts(entry.root_cause_text)
    root = "；".join(parts[i] for i in binding.applicable_root_indices)
    method = {"measurement": "测量", "reproduction": "复现", "observation": "观察",
              "experiment": "试验", "analysis": "分析"}.get(entry.method, entry.method)
    return root, " · ".join(filter(None, (method, entry.result))) or "根因验证通过"


async def _result(db, scope, report, doc, latest, lookup, levels, current):
    review = await history.read_history_review(db, scope, lookup,
        authorize=history.authorize_history_projection_sources)
    binding = await tasks.load_binding(db, lookup.task_id)
    root, verification = await _basis(db, binding)
    decisions = await _decisions(db, lookup.result_id)
    last = decisions[-1]["choice"] if decisions else None
    stale = review["freshness"] != "current" or not current
    if stale:
        review["freshness"] = "stale"
    editable = is_capa_open_value(report.status) and levels[Module.CAPA] >= PermissionLevel.EDIT
    revision = None
    if last in ("update", "resolved"):
        if latest and latest.major_no > binding.target.major_no:
            revision = "approved"
        elif latest:
            revision = {"draft": "draft", "rework": "draft", "in_review": "submitted"}.get(doc.status, "pending")
    priority = next((m for m in review["measures"] if m["conclusion"] == "impact_found"), review["measures"][0])
    return dict(resultId=lookup.result_id, status="stale" if stale else "completed", review=review,
                rootCause=root, verification=verification, summary=priority["reason"],
                canDecide=bool(editable and not stale and root and last in (None, "verify")
                               and review["conclusion"] != "insufficient_evidence"),
                decisions=decisions, revision=revision, canResolve=editable and last == "update" and revision == "approved",
                latestVersionId=latest.version_id if latest else None,
                latestVersionLabel=f"v{latest.major_no}.0" if latest else None)


async def change_mapping(db, scope, report_id, body):
    if enrollment(db, report_id) is None:
        raise PermissionError()
    await tasks._report_scope(db, scope, report_id)
    await current_module_access(db, scope, Module.CAPA, PermissionLevel.EDIT)
    # Serialize changes on the report, including the first decision for a file.
    # Active releases already hold its shared lock until the transaction ends.
    await db.scalar(select(CAPAEightD.report_id).where(CAPAEightD.report_id == report_id).with_for_update())
    await lock_employee_acl(db, (scope.user.user_id,), read=True)
    report = await tasks._report_scope(db, scope, report_id)
    await current_module_access(db, scope, Module.CAPA, PermissionLevel.EDIT)
    if not is_capa_open_value(report.status) or db.info["r7_impact_pilot"].expires_at <= datetime.now(UTC):
        raise PermissionError()
    try:
        await read_material(db, scope, report_id)
    except ImpactMaterialNotReady as exc:
        if exc.reason != "d5_not_adopted":
            raise
    await mapping.record(db, scope, report, body)


async def overview(db, scope, report_id, *, only=None):
    identifiers = enrollment(db, report_id)
    if identifiers is None:
        return {"enabled": False}
    await lock_nowait(db, select(CAPAEightD.report_id).where(CAPAEightD.report_id == report_id), read=True)
    await lock_employee_acl(db, (scope.user.user_id,), read=True)
    report = await tasks._report_scope(db, scope, report_id)
    levels, _, _ = await current_module_access(db, scope, Module.FMEA, PermissionLevel.VIEW)
    if getattr(scope, "effective_factory_id", None) not in (None, report.factory_id):
        raise PermissionError()
    docs = await _documents(db, report, identifiers)
    pilot = db.info["r7_impact_pilot"]
    notices, items, keys, latest = [], [], {}, {}
    active = is_capa_open_value(report.status)
    if not active:
        notices.append("报告已关闭或归档，仅可回看历史。")
    elif pilot.expires_at <= datetime.now(UTC):
        notices.append("等待恢复自动评估授权。")
    routes = {}
    material = None
    awaiting_adoption = False
    try:
        material = await read_material(db, scope, report_id)
        routes = classify(material.root_cause)
        if active and ("unknown" in routes or not routes):
            notices.append("请在 D4 核实根因归属，区分设计原因和制造原因。")
    except ImpactMaterialNotReady as exc:
        awaiting_adoption = exc.reason == "d5_not_adopted"
        if active:
            notices.append(_WAITING[exc.reason])
    except PermissionError:
        # Historical results require their own complete original source check.
        if active:
            notices.append("请核实正式材料及来源。")
    links = await mapping.candidates(db, scope, report) if material or awaiting_adoption else {}
    editable = active and levels[Module.CAPA] >= PermissionLevel.EDIT and pilot.expires_at > datetime.now(UTC)
    candidates = [link.display(identifiers, editable) for link in links.values()]
    for kind in ("DFMEA", "PFMEA"):
        if active and kind in routes and not any(link.target.fmea_type == kind for link in links.values()):
            notices.append(f"请核对 {kind} 适用关系及授权范围。")
    for identifier, link in links.items():
        target = link.target
        if identifier not in docs or not link.mapping_id:
            continue
        latest[identifier] = target
        if target.fmea_type in routes:
            keys[identifier] = {request_key(material, target, pilot.automation, i, link.mapping_id) for i in range(2)}

    query = select(AgentTask.task_id, AgentTask.status, AgentTask.request_key, AgentResult.result_id).join(
        AgentPfmeaImpactBinding, AgentPfmeaImpactBinding.task_id == AgentTask.task_id,
    ).outerjoin(AgentResult, AgentResult.task_id == AgentTask.task_id).where(
        AgentTask.target_capa_id == report_id, AgentTask.factory_id == report.factory_id,
        AgentTask.request_key.startswith("auto-v1:"),
    ).order_by(AgentPfmeaImpactBinding.created_at.desc())
    if only:
        query = query.where(AgentTask.task_id == only)
    seen = set()
    for task_id, status, key, result_id in (await db.execute(query.limit(100))).all():
        binding = await tasks.load_binding(db, task_id)
        doc = docs.get(binding.target.fmea_id)
        if not doc or doc.r7_scope_generation != binding.target.scope_generation:
            continue
        current = key in keys.get(doc.fmea_id, ()) and doc.fmea_id not in seen
        if current:
            seen.add(doc.fmea_id)
        if status == "completed" and result_id:
            try:
                fields = await _result(db, scope, report, doc, latest.get(doc.fmea_id),
                    history.HistoryLookup(report_id, task_id, result_id), levels, current)
            except history.ImpactHistoryUnavailable:
                if not db.in_transaction():
                    raise ControlFenceBusy() from None
                continue
            if fields["canResolve"]:
                # Only an approval change may bridge the original assessment
                # to a resolution. A later re-link starts a separate review.
                original = replace(latest[doc.fmea_id], version_id=binding.target.approved_version_id,
                                   sha256_hash=binding.target.snapshot_hash)
                fields["canResolve"] = bool(material and key in {
                    request_key(material, original, pilot.automation, i, links[doc.fmea_id].mapping_id)
                    for i in range(2)
                })
        elif current and active:
            fields = dict(status="running" if status in ("ready", "blocked_capability", "queued", "running") else "failed",
                          canDecide=False, decisions=[], canResolve=False)
        else:
            continue
        items.append(dict(taskId=task_id, fmeaId=doc.fmea_id, documentNo=doc.document_no, title=doc.title,
                          type=doc.fmea_type, approvedVersionLabel=f"v{binding.target.major_no}.0",
                          canEdit=levels[Module.FMEA] >= PermissionLevel.EDIT, **fields))
    if active and keys.keys() - seen and pilot.expires_at > datetime.now(UTC):
        waiting = keys.keys() - seen
        if any(item["status"] == "running" for item in items):
            notices.append(f"另有 {len(waiting)} 份文件等待评估。")
        else:
            notices.append("等待自动评估。若长时间未完成，请联系质量负责人核实文件范围及授权。")
    report_no = await db.scalar(select(CAPAEightD.document_no).where(CAPAEightD.report_id == report_id))
    return dict(enabled=True, notices=notices, items=items, candidates=candidates, reportNo=report_no)


async def decide(db, scope, report_id, body):
    # Polling locks the task and run FOR SHARE. Serialize writers only on the
    # immutable result, then recheck every source and the decision sequence.
    await tasks._report_scope(db, scope, report_id)
    locked = await db.scalar(select(AgentResult.result_id).join(
        AgentTask, AgentTask.task_id == AgentResult.task_id,
    ).where(AgentResult.result_id == body.resultId, AgentTask.task_id == body.taskId,
            AgentTask.target_capa_id == report_id).with_for_update(of=AgentResult))
    if not locked:
        raise PermissionError()
    page = await overview(db, scope, report_id, only=body.taskId)
    item = next((x for x in page.get("items", []) if x.get("resultId") == body.resultId), None)
    if not item:
        raise PermissionError()
    if len(item["decisions"]) != body.expectedCount:
        raise ValueError("Decision changed")
    binding = await tasks.load_binding(db, body.taskId)
    version = binding.target.approved_version_id
    if body.choice == "resolved":
        if not item["canResolve"] or body.latestVersionId != item["latestVersionId"]:
            raise ValueError("Approval changed")
        version = body.latestVersionId
        await read_approved_snapshot(db, scope, item["fmeaId"], factory_id=binding.capa.factory_id,
            product_line_code=binding.capa.product_line_code, expected_version_id=version)
    elif not item["canDecide"]:
        raise ValueError("Result unavailable")
    decision = FmeaImpactDecision(decision_id=uuid4(), result_id=body.resultId, actor_id=scope.user.user_id,
        sequence=body.expectedCount + 1, choice=body.choice, reason=body.reason.strip(), reviewed_version_id=version)
    db.add(decision)
    db.add(AuditLog(table_name="fmea_impact_decisions", record_id=decision.decision_id,
        operated_by=scope.user.user_id, factory_id=binding.capa.factory_id, action="FMEA_IMPACT_DECISION",
        changed_fields={"result_id": str(body.resultId), "choice": body.choice, "version_id": str(version)}))
    await db.flush()
