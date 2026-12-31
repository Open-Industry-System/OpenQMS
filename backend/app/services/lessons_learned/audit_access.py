"""Current authorization for audit lessons, including cached and fused results."""
import json
from types import SimpleNamespace
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import case, select

from app.core.permissions import Module, PermissionLevel
from app.models.audit_finding import AuditFinding
from app.models.audit_plan import AuditPlan
from app.models.document_embedding import DocumentEmbedding
from app.services.capa_current_access import current_module_access


class AuditAccess(NamedTuple):
    categories: tuple[str, ...]
    factories: tuple[str, ...] | None
    lines: tuple[str, ...] | None


async def audit_access(db, actor_id) -> AuditAccess | None:
    if not actor_id:
        return None
    scope = SimpleNamespace(user=SimpleNamespace(user_id=actor_id))
    levels, factories, lines = await current_module_access(db, scope, Module.AUDIT, PermissionLevel.NONE)
    if levels.get(Module.AUDIT, 0) < PermissionLevel.VIEW:
        return None
    categories = ("internal", "supplier")
    if levels.get(Module.CUSTOMER_AUDIT, 0) >= PermissionLevel.VIEW:
        categories += ("customer",)
    ids = factories.accessible_factory_ids
    return AuditAccess(categories, None if ids is None else tuple(sorted(map(str, ids))),
                       None if lines.mode == "ALL" else tuple(sorted(lines.codes or ())))


def visible_audit_chunks(access):
    """Scope the database query before ranking, including stale embedding checks."""
    de, finding, plan = DocumentEmbedding, AuditFinding, AuditPlan
    current_text = case(
        (de.entity_field == "description", finding.description),
        (de.entity_field == "root_cause", finding.root_cause),
        (de.entity_field == "corrective_action", finding.corrective_action),
    )
    query = (select(de.id, finding.finding_id, plan.audit_id, plan.factory_id,
                    plan.product_line_code, plan.audit_category, plan.plan_no)
             .select_from(de).join(finding, finding.finding_id == de.entity_id)
             .join(plan, plan.audit_id == finding.audit_id)
             .where(de.entity_type == "audit_finding", finding.status == "closed",
                    finding.corrective_action.is_not(None), plan.audit_category.in_(access.categories),
                    de.factory_id == finding.factory_id, finding.factory_id == plan.factory_id,
                    de.product_line_code == plan.product_line_code, de.chunk_text == current_text))
    if access.factories is not None:
        query = query.where(plan.factory_id.in_([UUID(value) for value in access.factories]))
    if access.lines is not None:
        query = query.where(plan.product_line_code.in_(access.lines))
    return query


def audit_binding(row):
    # The signed cache header binds each chunk to both source IDs and its scope.
    return ("audit:" + str(row[0]), json.dumps([str(v) for v in row[1:7]]))


async def require_audit_bindings(db, bindings, actor):
    access = await audit_access(db, actor.user_id if actor else None)
    if access is None:
        raise PermissionError("AUDIT_SOURCE_UNAVAILABLE")
    ids = [UUID(key.removeprefix("audit:")) for key, _ in bindings]
    rows = await db.execute(visible_audit_chunks(access).where(DocumentEmbedding.id.in_(ids)))
    if {audit_binding(row) for row in rows} != set(bindings):
        raise PermissionError("AUDIT_SOURCE_UNAVAILABLE")
