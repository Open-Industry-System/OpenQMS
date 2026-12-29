import hmac
import logging
import re
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.deps import RequestScope, get_current_user, get_request_scope
from app.core.factory_scope import get_user_product_line_codes
from app.core.password_checks import VerificationBusy, check_password
from app.core.permissions import Module, PermissionLevel, require_permission
from app.core.security import (
    TENANT_AUDIENCE,
    TENANT_ISSUER,
    blocked_public_password,
    create_access_token,
    decode_refresh_token,
    verify_password,
)
from app.database import get_db
from app.models.login_audit_log import LoginAuditLog
from app.models.product_line import ProductLine
from app.models.user import User
from app.schemas.auth import (
    LoginRequest,
    RefreshTokenRequest,
    RefreshTokenResponse,
    RegisterRequest,
    TokenResponse,
    UserResponse,
    UserUpdateRequest,
)
from app.services import employee_login_limiter, factory_service, preview_login_limiter, user_service
from app.services.permission_service import get_role_permissions
from app.services.refresh_session_service import (
    issue_refresh_session,
    legacy_session_id,
    revoke_refresh_session,
    rotate_refresh_session,
    upgrade_legacy_refresh_token,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

logger = logging.getLogger("app.auth")


async def build_user_response(user: User, db: AsyncSession) -> UserResponse:
    permissions = await get_role_permissions(db, user.role_id)

    # Factory scope
    from app.core.factory_scope import get_user_factory_ids, resolve_factory_scope
    from app.core.permissions import Module, PermissionLevel, get_user_permission
    from app.models.factory import Factory

    user_factory_ids = await get_user_factory_ids(user, db)
    group_level = await get_user_permission(user, Module.GROUP, db)
    factory_scope = resolve_factory_scope(user, user_factory_ids, group_level >= PermissionLevel.ADMIN)

    query = (
        select(ProductLine.code, ProductLine.name, ProductLine.factory_id)
        .join(Factory, Factory.id == ProductLine.factory_id)
        .where(ProductLine.is_active.is_(True), Factory.is_active.is_(True))
        .order_by(ProductLine.code)
    )
    if factory_scope.accessible_factory_ids is not None:
        query = query.where(ProductLine.factory_id.in_(factory_scope.accessible_factory_ids))
    if not user.role_definition.bypass_row_level_security:
        codes = await get_user_product_line_codes(user, db, factory_scope.accessible_factory_ids)
        query = query.where(ProductLine.code.in_(codes))
    product_lines = [
        {"product_line_code": code, "name": name, "factory_id": str(factory_id)}
        for code, name, factory_id in (await db.execute(query)).all()
    ]

    # Fetch accessible factories
    if factory_scope.accessible_factory_ids is None:
        fresult = await db.execute(
            select(Factory).where(Factory.is_active == True).order_by(Factory.code)
        )
    else:
        fresult = await db.execute(
            select(Factory).where(Factory.id.in_(factory_scope.accessible_factory_ids), Factory.is_active == True).order_by(Factory.code)
        )
    factory_records = fresult.scalars().all()

    factory_scope_dict = {
        "accessible_factory_ids": [str(fid) for fid in factory_scope.accessible_factory_ids] if factory_scope.accessible_factory_ids is not None else None,
        "default_factory_id": str(factory_scope.default_factory_id) if factory_scope.default_factory_id else None,
    }
    factories_list = [
        {"id": str(f.id), "code": f.code, "name": f.name, "location": f.location, "is_active": f.is_active}
        for f in factory_records
    ]

    return UserResponse(
        user_id=user.user_id, username=user.username,
        display_name=user.display_name, email=user.email,
        role_key=user.role_definition.role_key, legacy_role=user.legacy_role,
        permissions=permissions, product_lines=product_lines,
        agent_task_runtime_enabled=settings.AGENT_TASK_RUNTIME_ENABLED,
        bypass_row_level_security=user.role_definition.bypass_row_level_security,
        is_active=user.is_active, auditor_info=user.auditor_info, updated_at=user.updated_at,
        factory_scope=factory_scope_dict, factories=factories_list,
    )


_COOKIE_PATH = "/api/auth"
_COOKIE_PREFIX = "oq_refresh_"


def _browser_session(request: Request, *, login: bool = False) -> str | None:
    """Only a same-origin browser with a non-simple header may use a cookie."""
    headers = request.headers
    marker = headers.get("x-openqms-browser")
    origin = headers.get("origin")
    site = headers.get("sec-fetch-site")
    if marker is None and site is None and origin is None:
        return None  # Native clients must supply their own JSON credential.
    host = headers.get("host")
    if (not marker or not host or site not in (None, "same-origin")
            or origin not in (f"https://{host}", f"http://{host}")
            or (request.url.scheme == "https" and not origin.startswith("https://"))):
        raise HTTPException(status_code=403, detail="Same-origin browser request required")
    if login:
        if marker != "login":
            raise HTTPException(status_code=403, detail="Invalid browser login")
    else:
        try:
            if str(uuid.UUID(marker)) != marker:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=401, detail="Invalid browser session") from None
    return marker


def _secure_cookie(request: Request) -> bool:
    return (getattr(settings, "OPENQMS_PROFILE", None) == "production"
            or request.url.scheme == "https" or request.headers.get("origin", "").startswith("https://"))


def _browser_response(request: Request, session_id: uuid.UUID, expires: datetime,
                      result: TokenResponse | RefreshTokenResponse) -> Response:
    response = JSONResponse(jsonable_encoder(result, exclude={"refresh_token"}),
                            headers={"Cache-Control": "no-store"})
    # Session-specific names isolate late rotation and logout responses from a new login.
    name = _COOKIE_PREFIX + str(session_id)
    secure = _secure_cookie(request)
    if isinstance(result, TokenResponse):
        for old in request.cookies:
            if old != name and re.fullmatch(_COOKIE_PREFIX + r"[0-9a-f-]{36}", old):
                response.delete_cookie(old, path=_COOKIE_PATH, secure=secure, httponly=True, samesite="strict")
    response.set_cookie(name, result.refresh_token, expires=expires, path=_COOKIE_PATH,
                        secure=secure, httponly=True, samesite="strict")
    return response


def _refresh_credential(request: Request, req: RefreshTokenRequest | None) -> tuple[str, str | None, dict | None]:
    sid = _browser_session(request)
    if sid is None:
        if req is None:
            raise HTTPException(status_code=401, detail="Missing refresh token")
        return req.refresh_token, None, _verified_refresh(request, req.refresh_token)
    token = request.cookies.get(_COOKIE_PREFIX + sid)
    claims = _verified_refresh(request, token) if token else None
    if req is not None or not claims or claims.get("sid") != sid:
        raise HTTPException(status_code=401, detail="Invalid browser session")
    return token, sid, claims


@router.post("/login", response_model=TokenResponse)
async def login(req: LoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    browser = _browser_session(request, login=True)
    client_ip = preview_login_limiter.client_source(request)
    tenant = getattr(request.state, "tenant", None)
    tenant_id = str(tenant.id) if tenant else None
    reservations = await employee_login_limiter.reserve(db, req.username, client_ip, tenant_id or "")
    user_agent = request.headers.get("user-agent", "")[:512]
    result = await db.execute(select(User).where(User.username == req.username))
    user = result.scalar_one_or_none()
    verified_password_hash = user.password_hash if user is not None else None
    try:
        if not await employee_login_limiter.verification_slot(db, reservations):
            raise VerificationBusy
        valid = await check_password(req.password, verified_password_hash, verify_password)
    except VerificationBusy:
        await employee_login_limiter.refund(db, reservations, busy=True)
        await db.commit()
        raise HTTPException(429, "登录请求繁忙，请稍后重试", headers={"Retry-After": "1"}) from None
    if not valid or user is None:
        logger.warning("AUTH_LOGIN_FAILED username=%s ip=%s ua=%s", req.username, client_ip, user_agent[:200])
        db.add(LoginAuditLog(
            username=req.username, user_id=None, success=False,
            failure_reason="Invalid credentials", ip_address=client_ip, user_agent=user_agent,
        ))
        await db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    result = await db.execute(
        select(User)
        .where(User.user_id == user.user_id)
        .with_for_update(of=User)
        .execution_options(populate_existing=True)
    )
    user = result.scalar_one_or_none()
    if user is None or not hmac.compare_digest(
        user.password_hash, verified_password_hash
    ):
        logger.warning("AUTH_LOGIN_FAILED username=%s ip=%s ua=%s", req.username, client_ip, user_agent[:200])
        db.add(LoginAuditLog(
            username=req.username, user_id=None, success=False,
            failure_reason="Invalid credentials", ip_address=client_ip, user_agent=user_agent,
        ))
        await db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    if not user.is_active:
        logger.warning("AUTH_LOGIN_DEACTIVATED user_id=%s username=%s ip=%s", user.user_id, user.username, client_ip)
        db.add(LoginAuditLog(
            username=user.username, user_id=user.user_id, success=False,
            failure_reason="Account deactivated", ip_address=client_ip, user_agent=user_agent,
        ))
        await db.commit()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account deactivated")
    if await blocked_public_password(user, req.password):
        db.add(LoginAuditLog(
            username=user.username, user_id=user.user_id, success=False,
            failure_reason="Published password requires private reset",
            ip_address=client_ip, user_agent=user_agent,
        ))
        # Invalidate existing refresh families as well as denying a new login.
        from app.services.refresh_session_service import revoke_all_refresh_sessions
        await revoke_all_refresh_sessions(db, user.user_id)
        user.refresh_token = None
        user.refresh_token_expires = None
        await db.commit()
        raise HTTPException(status_code=403, detail="公开演示密码不可用，请通过私密渠道重置")
    session_id = uuid.uuid4()
    refresh_token, _refresh_expires = await issue_refresh_session(
        db, user.user_id, tenant_id=tenant_id, session_id=session_id,
    )
    token = _session_access(user, session_id, tenant_id)
    db.add(LoginAuditLog(
        username=user.username, user_id=user.user_id, success=True,
        failure_reason=None, ip_address=client_ip, user_agent=user_agent,
    ))
    await employee_login_limiter.refund(db, reservations)
    await db.commit()
    await db.refresh(user, ["updated_at"])
    logger.info("AUTH_LOGIN_SUCCESS user_id=%s username=%s role=%s ip=%s", user.user_id, user.username, user.role_definition.role_key, client_ip)
    user_resp = await build_user_response(user, db)
    result = TokenResponse(access_token=token, refresh_token=refresh_token, user=user_resp)
    return _browser_response(request, session_id, _refresh_expires, result) if browser else result


@router.post("/register", response_model=UserResponse)
async def register(
    req: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_permission(Module.USER_MGMT, PermissionLevel.ADMIN)),
    scope: RequestScope = Depends(get_request_scope),
):
    if await db.scalar(select(User.user_id).where(User.username == req.username)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username exists")
    try:
        user = await user_service.register_user(
            db, req, _admin.user_id,
            managed_factory_ids=scope.factory_scope.accessible_factory_ids,
            preferred_factory_id=scope.effective_factory_id or scope.factory_scope.default_factory_id,
        )
        await db.commit()
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except IntegrityError as error:
        await db.rollback()
        if await db.scalar(select(User.user_id).where(User.username == req.username)):
            raise HTTPException(status_code=409, detail="Username exists") from error
        raise
    await db.refresh(user)
    logger.info("AUTH_REGISTER new_user_id=%s username=%s role=%s by=%s", user.user_id, user.username, req.role_key, _admin.user_id)
    return await build_user_response(user, db)


@router.get("/users", response_model=list[UserResponse])
async def list_users(
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_permission(Module.USER_MGMT, PermissionLevel.ADMIN)),
    scope: RequestScope = Depends(get_request_scope),
):
    users = await db.scalars(user_service.managed_accounts_query(scope.factory_scope.accessible_factory_ids))
    return [await build_user_response(u, db) for u in users]


@router.patch("/users/{user_id}", response_model=UserResponse)
async def update_user_endpoint(
    user_id: uuid.UUID,
    req: UserUpdateRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_permission(Module.USER_MGMT, PermissionLevel.ADMIN)),
    scope: RequestScope = Depends(get_request_scope),
):
    updates = req.model_dump(exclude_unset=True)
    try:
        user = await user_service.update_user(
            db, user_id, updates, _admin.user_id,
            managed_factory_ids=scope.factory_scope.accessible_factory_ids,
        )
        await db.flush()
        await db.refresh(user, ["role_definition", "updated_at"])
        response = await build_user_response(user, db)
        await db.commit()
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except user_service.StaleUserUpdate as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        if req.reason and req.reason.strip() and {"factory_ids", "product_line_codes", "default_factory_id"} & updates.keys():
            await user_service.record_rejected_grant(db, user_id, _admin.user_id, req.reason)
            await db.commit()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    logger.info("AUTH_USER_UPDATE user_id=%s by=%s fields=%s", user_id, _admin.user_id, list(updates.keys()))
    return response


@router.delete("/users/{user_id}")
async def delete_user_endpoint(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_permission(Module.USER_MGMT, PermissionLevel.ADMIN)),
    scope: RequestScope = Depends(get_request_scope),
):
    try:
        await user_service.delete_user(
            db, user_id, _admin.user_id, managed_factory_ids=scope.factory_scope.accessible_factory_ids,
        )
        await db.commit()
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该用户存在关联业务记录，无法删除；建议改为停用",
        )
    logger.info("AUTH_USER_DELETE user_id=%s by=%s", user_id, _admin.user_id)
    return {"message": "用户已删除"}


@router.get("/roles")
async def list_assignable_roles(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_permission(Module.USER_MGMT, PermissionLevel.ADMIN)),
    scope: RequestScope = Depends(get_request_scope),
):
    roles = await db.scalars(user_service.account_roles_query(scope.factory_scope.accessible_factory_ids))
    return [{"role_key": r.role_key, "name_zh": r.name_zh, "name_en": r.name_en} for r in roles]


@router.get("/factories")
async def list_factories_for_admin(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_permission(Module.USER_MGMT, PermissionLevel.ADMIN)),
    scope: RequestScope = Depends(get_request_scope),
):
    factories = await factory_service.list_factories(db, is_active=True)
    managed_factory_ids = scope.factory_scope.accessible_factory_ids
    return [
        {"id": str(f.id), "code": f.code, "name": f.name, "location": f.location, "is_active": f.is_active}
        for f in factories
        if managed_factory_ids is None or f.id in managed_factory_ids
    ]


@router.get("/me", response_model=UserResponse)
async def me(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await build_user_response(user, db)


def _session_access(user: User, session_id: uuid.UUID, tenant_id: str | None) -> str:
    claims = {
        "sub": str(user.user_id),
        "sid": str(session_id),
        "jti": str(uuid.uuid4()),
        "role_id": str(user.role_id),
        "factory_id": str(user.factory_id) if user.factory_id else None,
    }
    if tenant_id:
        claims["tenant_id"] = tenant_id
    return create_access_token(data=claims)


def _verified_refresh(request: Request, raw_token: str) -> dict | None:
    payload = decode_refresh_token(raw_token)
    if payload is None:
        return None
    tenant = getattr(request.state, "tenant", None)
    if tenant is None:
        return None if payload.get("tenant_id") or payload.get("aud") or payload.get("iss") else payload
    if payload.get("tenant_id") != str(tenant.id):
        return None
    if payload.get("iss") != TENANT_ISSUER or payload.get("aud") != TENANT_AUDIENCE:
        return None
    return payload


@router.post("/refresh", response_model=RefreshTokenResponse)
async def refresh_token(request: Request, req: RefreshTokenRequest | None = None, db: AsyncSession = Depends(get_db)):
    raw_token, browser_sid, payload = _refresh_credential(request, req)
    client_ip = request.client.host if request.client else "unknown"
    if payload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    user_id = payload.get("sub")
    if user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    result = await db.execute(select(User).where(User.user_id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        logger.warning("AUTH_REFRESH_INVALID user_id=%s ip=%s", user_id, client_ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account deactivated")

    if await blocked_public_password(user):
        from app.services.refresh_session_service import revoke_all_refresh_sessions
        await revoke_all_refresh_sessions(db, user.user_id)
        user.refresh_token = None
        user.refresh_token_expires = None
        await db.commit()
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    tenant_id = payload.get("tenant_id")
    if "sid" in payload:
        rotated = await rotate_refresh_session(db, user, raw_token, payload)
    else:
        rotated = await upgrade_legacy_refresh_token(
            db,
            user,
            raw_token,
            tenant_id=tenant_id,
        )
    if rotated is None:
        # Replay revocation must survive the dependency rollback on a 401.
        await db.commit()
        logger.warning("AUTH_REFRESH_INVALID user_id=%s ip=%s", user_id, client_ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
    new_refresh, _new_expires = rotated

    session_id = uuid.UUID(payload["sid"]) if "sid" in payload else legacy_session_id(raw_token)
    new_access = _session_access(user, session_id, tenant_id)
    await db.commit()
    logger.info("AUTH_REFRESH_SUCCESS user_id=%s ip=%s", user.user_id, client_ip)
    response = RefreshTokenResponse(access_token=new_access, refresh_token=new_refresh)
    return _browser_response(request, session_id, _new_expires, response) if browser_sid else response


@router.post("/logout", status_code=204)
async def logout(request: Request, req: RefreshTokenRequest | None = None, db: AsyncSession = Depends(get_db)):
    raw_token, browser_sid, payload = _refresh_credential(request, req)
    if payload is not None:
        await revoke_refresh_session(db, raw_token, payload)
        await db.commit()
    response = Response(status_code=204)
    if browser_sid:
        response.delete_cookie(_COOKIE_PREFIX + browser_sid, path=_COOKIE_PATH,
                               secure=_secure_cookie(request), httponly=True, samesite="strict")
    return response
