"""PFMEA authorization and source binding for control-plan validation."""
from types import SimpleNamespace

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.control_plan import ControlPlan
from app.models.fmea import FMEADocument
from app.services.capa_current_access import current_module_access


class SourceUnavailable(ValueError):
    def __init__(self):
        super().__init__("关联 PFMEA 不可用")


def matching_source(source_id, factory_id, line):
    return select(FMEADocument.fmea_id).where(
        FMEADocument.fmea_id == source_id,
        FMEADocument.fmea_type == "PFMEA",
        FMEADocument.factory_id == factory_id,
        FMEADocument.product_line_code == line,
    )


async def require_source(db, user_id, source_id, factory_id, line, required=PermissionLevel.EDIT):
    """Lock only the matching source metadata, then check the actor's live grants.

    Callers already constrain the plan to the request scope. This second check
    also works for isolated automatic validation sessions with no RequestScope.
    """
    if source_id is None:
        return
    query = matching_source(source_id, factory_id, line)
    if await db.scalar(query.with_for_update(read=True)) is None:
        raise SourceUnavailable
    actor = SimpleNamespace(user=SimpleNamespace(user_id=user_id))
    try:
        levels, factories, lines = await current_module_access(db, actor, Module.PLANNING, required)
    except PermissionError:
        raise SourceUnavailable from None
    allowed = factories.accessible_factory_ids
    if (levels.get(Module.FMEA, 0) < PermissionLevel.VIEW
            or (allowed is not None and factory_id not in allowed)
            or (lines.mode != "ALL" and line not in (lines.codes or []))):
        raise SourceUnavailable


async def visible_validation_plans(db, scope, query):
    """Keep batch summaries set-based, including plans with no PFMEA source."""
    try:
        levels, factories, lines = await current_module_access(db, scope, Module.PLANNING, PermissionLevel.VIEW)
    except PermissionError:
        return query.where(False)
    if factories.accessible_factory_ids is not None:
        query = query.where(ControlPlan.factory_id.in_(factories.accessible_factory_ids))
    if lines.mode != "ALL":
        query = query.where(ControlPlan.product_line_code.in_(lines.codes or []))
    unlinked = ControlPlan.fmea_ref_id.is_(None)
    if levels.get(Module.FMEA, 0) < PermissionLevel.VIEW:
        return query.where(unlinked)
    return query.where(unlinked | matching_source(
        ControlPlan.fmea_ref_id, ControlPlan.factory_id, ControlPlan.product_line_code,
    ).exists())


def source_binding(cp):
    """Private provenance in occurrence metadata. Never infer it from a later link."""
    return {"pfmea_id": str(cp.fmea_ref_id), "factory_id": str(cp.factory_id), "line": cp.product_line_code}
