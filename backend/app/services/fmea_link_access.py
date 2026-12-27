"""FMEA authorization for writes originating in another module."""
from types import SimpleNamespace

from sqlalchemy import select

from app.core.permissions import Module, PermissionLevel
from app.models.fmea import FMEADocument
from app.services.capa_current_access import current_module_access, require_capa_source_access


async def locked_fmea_link(db, user_id, fmea_id, factory_id, line, *, node_id=None):
    """Validate the document and its current owner before saving the relation."""
    if not fmea_id:
        raise LookupError("目标 FMEA 不存在")
    actor = SimpleNamespace(user=SimpleNamespace(user_id=user_id))
    target = SimpleNamespace(factory_id=factory_id, product_line_code=line)
    await current_module_access(db, actor, Module.FMEA, PermissionLevel.VIEW)
    source = await db.scalar(
        select(FMEADocument).where(
            FMEADocument.fmea_id == fmea_id,
            FMEADocument.factory_id == factory_id,
            FMEADocument.product_line_code == line,
        ).with_for_update().execution_options(populate_existing=True)
    )
    # The row lock may have blocked while the caller's grants were revoked.
    access = await current_module_access(db, actor, Module.FMEA, PermissionLevel.VIEW)
    require_capa_source_access(*access, Module.FMEA, source, target)
    if node_id is not None and (not node_id or not any(
        node.get("id") == node_id for node in (source.graph_data or {}).get("nodes", [])
        if isinstance(node, dict)
    )):
        raise LookupError("目标 FMEA 节点不存在")
    return source
