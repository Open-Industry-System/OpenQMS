import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.password_checks import VerificationBusy, check_password
from app.core.security import (
    create_platform_admin_token,
    verify_password,
)
from app.database import get_platform_db
from app.models.platform_admin import PlatformAdminUser
from app.schemas.platform import PlatformLoginRequest, PlatformLoginResponse
from app.services import platform_login_limiter

router = APIRouter()


@router.post("/auth/login", response_model=PlatformLoginResponse)
async def platform_login(request: PlatformLoginRequest, http_request: Request, db=Depends(get_platform_db)):
    """Platform admin login — authenticates against platform_admin_users in public schema."""
    admin = None

    async def load_password_hash():
        nonlocal admin
        client_ip = http_request.client.host if http_request.client else "unknown"
        # Do not hold a shared verification slot indefinitely behind database locks.
        async with asyncio.timeout(2):
            if not await platform_login_limiter.consume_login_attempt(db, request.email, client_ip):
                raise HTTPException(429, "Too many login attempts", headers={"Retry-After": "300"})
            result = await db.execute(
                select(PlatformAdminUser).where(PlatformAdminUser.email == request.email)
            )
            admin = result.scalar_one_or_none()
            return admin.password_hash if admin else None

    try:
        valid = await check_password(request.password, load_password_hash, verify_password)
    except (SQLAlchemyError, OSError, TimeoutError):
        await db.rollback()
        raise HTTPException(503, "Login unavailable", headers={"Retry-After": "5"}) from None
    except VerificationBusy:
        raise HTTPException(429, "Too many login attempts", headers={"Retry-After": "1"}) from None
    if not valid or admin is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not admin.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated")
    token = create_platform_admin_token(str(admin.id), admin.role)
    return PlatformLoginResponse(access_token=token, token_type="bearer")