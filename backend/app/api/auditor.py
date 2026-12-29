import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas
from app.core.deps import RequestScope, get_request_scope, require_admin
from app.core.factory_scope import check_product_line_access, get_user_factory_ids, get_user_product_line_codes
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.database import get_db
from app.models.user import User
from app.services import audit_service, internal_audit_planning_service

router = APIRouter(prefix="/api/auditors", tags=["auditors"])


@router.get("")
async def list_auditors(
    db: AsyncSession = Depends(get_db),
    scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.AUDIT, db) < PermissionLevel.VIEW:
        raise HTTPException(status_code=403, detail="需要 audit 模块的 VIEW 权限")
    auditors = await audit_service.list_auditors(db, scope)
    return [
        {
            "user_id": str(u.user_id),
            "username": u.username,
            "display_name": u.display_name,
            "auditor_info": u.auditor_info,
        }
        for u in auditors
    ]


@router.put("/{user_id}/auditor-info")
async def update_auditor_info(
    user_id: uuid.UUID,
    req: schemas.audit.AuditorInfoUpdate,
    db: AsyncSession = Depends(get_db),
    admin_user: User = Depends(require_admin),
):
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")

    last_date = None
    if req.last_qualification_date:
        try:
            last_date = date.fromisoformat(req.last_qualification_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid last_qualification_date format, expected ISO date")

    try:
        user = await audit_service.update_auditor_info(
            db,
            user=user,
            is_auditor=req.is_auditor,
            qualifications=req.qualifications,
            last_qualification_date=last_date,
            user_id=admin_user.user_id,
            qualification_basis=req.qualification_basis,
            minimum_annual_audits=req.minimum_annual_audits,
        )
        return {
            "user_id": str(user.user_id),
            "username": user.username,
            "display_name": user.display_name,
            "auditor_info": user.auditor_info,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{user_id}/qualification-history")
async def get_qualification_history(
    user_id: uuid.UUID, year: int = Query(ge=1900, le=9999), product_line_code: str | None = Query(None),
    db: AsyncSession = Depends(get_db), scope: RequestScope = Depends(get_request_scope),
):
    if await get_user_permission(scope.user, Module.AUDIT, db) < PermissionLevel.APPROVE:
        raise HTTPException(403, "查看审核员资格历史需要审批权限")
    if product_line_code is not None:
        check_product_line_access(product_line_code, scope)
    auditor = await db.get(User, user_id)
    if auditor is None or scope.pl_scope.mode == "NONE":
        raise HTTPException(404, "审核员不存在")
    factory_ids = [scope.effective_factory_id] if scope.effective_factory_id else scope.factory_scope.accessible_factory_ids
    auditor_factories = await get_user_factory_ids(auditor, db) or [auditor.factory_id]
    if factory_ids is not None and not set(factory_ids).intersection(auditor_factories):
        raise HTTPException(404, "审核员不存在")
    relevant_lines = [product_line_code] if product_line_code else (
        scope.pl_scope.codes if scope.pl_scope.mode == "EXPLICIT" else None
    )
    if relevant_lines is not None and not set(relevant_lines).intersection(
        await get_user_product_line_codes(auditor, db, factory_ids),
    ):
        raise HTTPException(404, "审核员不存在")
    return await internal_audit_planning_service.qualification_history(db, auditor, year, relevant_lines, factory_ids)
