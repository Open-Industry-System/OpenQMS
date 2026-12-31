"""Permission checking utilities."""
import uuid
from enum import IntEnum, StrEnum

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import TENANT_AUDIENCE, TENANT_ISSUER, blocked_public_password, verify_token
from app.database import get_db
from app.models.role import RolePermission
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession

bearer_scheme = HTTPBearer(auto_error=False)


class PermissionLevel(IntEnum):
    NONE = 0
    VIEW = 1
    CREATE = 2
    EDIT = 3
    APPROVE = 4
    ADMIN = 5


class Module(StrEnum):
    FMEA = "fmea"
    CAPA = "capa"
    AGENT_TASK = "agent_task"
    DASHBOARD = "dashboard"
    AUDIT = "audit"
    CUSTOMER_QUALITY = "customer_quality"
    CUSTOMER_AUDIT = "customer_audit"
    SUPPLIER = "supplier"
    IQC = "iqc"
    PPAP = "ppap"
    SPC = "spc"
    MSA = "msa"
    PLANNING = "planning"
    MANAGEMENT_REVIEW = "management_review"
    USER_MGMT = "user_mgmt"
    PERMISSION_MGMT = "permission_mgmt"
    SPECIAL_CHARACTERISTIC = "special_characteristic"
    QUALITY_GOAL = "quality_goal"
    SCAR = "scar"
    KNOWLEDGE_GRAPH = "knowledge_graph"  # 新增
    MES = "mes"
    PLM = "plm"
    ERP = "erp"
    SUPPLIER_RISK = "supplier_risk"
    SUPPLY_CHAIN_RISK_MAP = "supply_chain_risk_map"
    GROUP = "group"


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = credentials.credentials
    try:
        if request and hasattr(request.state, "tenant") and request.state.tenant:
            # Tenant route: cryptographically verify tenant issuer/audience
            payload = verify_token(token, issuer=TENANT_ISSUER, audience=TENANT_AUDIENCE)
        else:
            # Single-tenant mode: token has no issuer/audience claims
            payload = verify_token(token)
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Reject refresh tokens — they must not be used as access tokens
    if payload.get("type") != "access":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token type")

    # --- Tenant JWT validation ---
    # If request has a resolved tenant, enforce tenant JWT requirements:
    # - Platform tokens (is_platform_admin) are forbidden on tenant routes
    # - Only tokens issued by the tenant issuer are accepted
    # - tenant_id must be present and must match the resolved tenant
    if request and hasattr(request.state, "tenant") and request.state.tenant:
        if payload.get("is_platform_admin"):
            raise HTTPException(status_code=403, detail="Platform token cannot access tenant routes")
        if payload.get("iss") != TENANT_ISSUER or payload.get("aud") != TENANT_AUDIENCE:
            raise HTTPException(status_code=403, detail="Invalid tenant token")
        jwt_tenant_id = payload.get("tenant_id")
        if not jwt_tenant_id:
            raise HTTPException(status_code=403, detail="Missing tenant_id")
        if jwt_tenant_id != str(request.state.tenant.id):
            raise HTTPException(status_code=403, detail="Token tenant mismatch")

    elif payload.get("tenant_id") or payload.get("is_platform_admin"):
        raise HTTPException(status_code=401, detail="Invalid token domain")

    # Never accept an unbound access token, including one issued before the
    # rollout. A live refresh credential can still upgrade the browser session.
    try:
        user_uuid = uuid.UUID(payload["sub"])
        session_uuid = uuid.UUID(payload["sid"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(status_code=401, detail="Invalid token") from None
    # Resolve user and active browser family in one tenant-local statement.
    # Normal refresh rotates the hash, not the sid. Revocation takes effect on
    # the next request on every instance, including after account reactivation.
    result = await db.execute(
        select(User)
        .join(UserRefreshSession, UserRefreshSession.user_id == User.user_id)
        .where(
            User.user_id == user_uuid,
            User.is_active.is_(True),
            UserRefreshSession.session_id == session_uuid,
            UserRefreshSession.revoked_at.is_(None),
            UserRefreshSession.expires_at > func.statement_timestamp(),
        )
        .execution_options(populate_existing=True)
    )
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if await blocked_public_password(user):
        raise HTTPException(status_code=401, detail="公开演示密码不可用，请通过私密渠道重置")
    return user


async def get_user_permission(
    user: User,
    module: Module,
    db: AsyncSession,
) -> PermissionLevel:
    result = await db.execute(
        select(RolePermission.permission_level)
        .where(RolePermission.role_id == user.role_id)
        .where(RolePermission.module == module.value)
    )
    level = result.scalar_one_or_none()
    return PermissionLevel(level) if level is not None else PermissionLevel.NONE


def require_edit(level: PermissionLevel) -> None:
    """Editing or deleting a persisted object requires more than CREATE."""
    if level < PermissionLevel.EDIT:
        raise HTTPException(status_code=403, detail="修改已有记录需要 EDIT 权限")


def require_permission(module: Module, min_level: PermissionLevel):
    async def _check(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        level = await get_user_permission(user, module, db)
        if level < min_level:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"需要 {module.value} 模块的 {min_level.name} 权限",
            )
        return user
    return _check


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role_definition.role_key != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user
