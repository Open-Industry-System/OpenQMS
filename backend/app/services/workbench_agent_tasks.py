"""Project fixed-target investigations without copying messages or model output."""
from uuid import UUID

from sqlalchemy import and_, func, or_, select

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.models.agent_runtime_event import AgentResult, AgentResultShare
from app.models.agent_task import AgentTask
from app.models.capa import CAPAEightD
from app.models.factory import Factory
from app.models.fmea import FMEADocument
from app.models.iqc_inspection import IqcInspection
from app.models.supplier import Supplier, SupplierSCAR
from app.services.agent_runtime import result_shares, task_service
from app.services.capa_current_access import capa_target_filters, current_capa_access
from app.services.capa_d4_material import authorize_root
from app.services.capa_legacy_capture import authorize_bound_sources
from app.services.supplier_reference import scar_supplier_join

HISTORY = {"completed", "cancelled", "failed"}
ACTIONS = {
    "blocked_capability": "核对任务能力和授权",
    "ready": "查看进度或补充调查指令",
    "paused": "核对证据后继续调查",
    "completed": "查看调查结果",
    "cancelled": "查看取消记录",
    "failed": "查看失败记录",
}


async def _report_links(db, report, levels, lines):
    """These are current business references, never historical evidence versions."""
    links = []
    factory, line = report.factory_id, report.product_line_code
    if levels.get(Module.IQC, 0) >= PermissionLevel.VIEW:
        # IQC can open an 8D, or an employee can register an IQC origin on the report.
        # Match the live document in either case, without projecting the source JSON.
        registered = CAPAEightD.gate_evidence["sources"].contains(func.jsonb_build_array(
            func.jsonb_build_object("kind", "iqc_inspection", "record_id", IqcInspection.inspection_id,
                                    "document_no", IqcInspection.inspection_no),
        ))
        inspections = await db.execute(select(IqcInspection.inspection_id, IqcInspection.inspection_no)
            .join(CAPAEightD, CAPAEightD.report_id == report.report_id).where(
                IqcInspection.factory_id == factory, IqcInspection.product_line_code == line,
                or_(IqcInspection.linked_capa_id == report.report_id, registered),
            ).order_by(IqcInspection.inspection_no))
        for key, number in inspections:
            links.append({"module": "iqc", "number": number, "url": f"/iqc/inspections/{key}"})
    if report.fmea_ref_id and levels.get(Module.FMEA, 0) >= PermissionLevel.VIEW:
        document = (await db.execute(select(FMEADocument.document_no, FMEADocument.version).where(
            FMEADocument.fmea_id == report.fmea_ref_id, FMEADocument.factory_id == factory,
            FMEADocument.product_line_code == line,
        ))).one_or_none()
        if document:
            links.append({"module": "fmea", "number": document.document_no, "version": document.version,
                          "url": f"/fmea/{report.fmea_ref_id}"})
    if levels.get(Module.SCAR, 0) >= PermissionLevel.VIEW:
        query = select(SupplierSCAR.scar_id, SupplierSCAR.scar_no).join(
            Supplier, scar_supplier_join(None if lines.mode == "ALL" else lines.codes or []),
        ).where(
            SupplierSCAR.factory_id == factory, SupplierSCAR.product_line_code == line,
            or_(SupplierSCAR.capa_ref_id == report.report_id, SupplierSCAR.scar_id == report.scar_ref_id),
        )
        if report.supplier_id:
            query = query.where(SupplierSCAR.supplier_id == report.supplier_id)
        for key, number in await db.execute(query.order_by(SupplierSCAR.scar_no)):
            links.append({"module": "scar", "number": number, "url": f"/scars/{key}"})
    return links


async def _owned_report(db, scope, report_id, scopes):
    actor = scope.user.user_id
    await authorize_root(db, actor, report_id)
    await authorize_bound_sources(db, actor, report_id, d_step="d5")
    levels, factories, lines = await current_capa_access(db, scope)
    query = select(
        CAPAEightD.report_id, CAPAEightD.document_no, CAPAEightD.title, CAPAEightD.factory_id,
        CAPAEightD.product_line_code, CAPAEightD.fmea_ref_id, CAPAEightD.scar_ref_id,
        CAPAEightD.supplier_id, Factory.name,
    ).join(Factory, Factory.id == CAPAEightD.factory_id).where(CAPAEightD.report_id == report_id)
    report = (await db.execute(capa_target_filters(query, factories, lines))).one_or_none()
    if not report or report.product_line_code not in scopes.get(report.factory_id, []):
        raise LookupError
    return {
        "source_id": str(report_id), "source_record_no": report.document_no,
        "title": f"调查 · {report.title}", "record_url": f"/capa/{report_id}",
        "factory_id": str(report.factory_id), "factory_name": report.name,
        "product_line_code": report.product_line_code,
        "related_records": await _report_links(db, report, levels, lines),
    }


async def investigations(db, scope, scopes: dict[UUID, list[str]], view: str) -> list[dict]:
    if not settings.AGENT_TASK_RUNTIME_ENABLED or not scopes or view == "team":
        return []
    actor = scope.user.user_id
    query = select(AgentTask.task_id, AgentTask.target_capa_id).join(
        CAPAEightD, and_(CAPAEightD.report_id == AgentTask.target_capa_id,
                         CAPAEightD.factory_id == AgentTask.factory_id),
    ).where(or_(*(and_(AgentTask.factory_id == factory, CAPAEightD.product_line_code.in_(codes))
                  for factory, codes in scopes.items())))
    if view == "shared":
        # A recipient has a grant for one result only, never the task directory.
        shares = await db.execute(query.add_columns(AgentResultShare.share_id)
            .join(AgentResult, AgentResult.task_id == AgentTask.task_id)
            .join(AgentResultShare, AgentResultShare.result_id == AgentResult.result_id)
            .where(AgentResultShare.recipient_id == actor, AgentResultShare.revoked_at.is_(None)))
        rows = []
        for _, _, share_id in shares:
            try:
                await result_shares.get_shared_result(db, scope, share_id)
            except (PermissionError, LookupError):
                continue
            rows.append({
                "task_kind": "agent_shared_result", "task_id": str(share_id), "relationship": "shared",
                "source_module": "agent_task", "title": f"共享调查结果 · {str(share_id)[:8]}",
                "record_url": f"/agent/shared-results/{share_id}", "next_action": "查看获准共享的结果与来源",
            })
        return rows

    historical = view == "history"
    candidates = await db.execute(query.where(
        AgentTask.initiator_id == actor, AgentTask.executor_user_id == actor,
        AgentTask.status.in_(HISTORY) if historical else AgentTask.status.not_in(HISTORY),
    ))
    reports = {}
    rows = []
    for task_id, report_id in candidates:
        try:
            if report_id not in reports:
                reports[report_id] = await _owned_report(db, scope, report_id, scopes)
            task = await task_service.get_task_for_view(db, scope, task_id)
        except (PermissionError, LookupError):
            continue
        report = reports[report_id]
        if (task.target_capa_id != report_id or str(task.factory_id) != report["factory_id"]
                or (task.status in HISTORY) != historical):
            continue
        rows.append(report | {
            "task_kind": "agent_investigation", "task_id": str(task_id), "source_module": "agent_task",
            "relationship": "history" if historical else "assigned",
            "owner_id": str(actor), "assignee_id": str(actor), "owner_name": scope.user.display_name or scope.user.username,
            "status": task.status, "updated_at": task.updated_at.isoformat(), "due_date": None,
            "action_kind": "review" if historical else "investigate", "next_action": ACTIONS[task.status],
        })
    return rows
