from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from app.core.security import (
    create_platform_admin_token,
    verify_password,
)
from app.database import get_platform_db
from app.models.platform_admin import PlatformAdminUser
from app.schemas.platform import PlatformLoginRequest, PlatformLoginResponse

router = APIRouter()


@router.post("/auth/login", response_model=PlatformLoginResponse)
async def platform_login(request: PlatformLoginRequest, http_request: Request, db=Depends(get_platform_db)):
    """Platform admin login — authenticates against platform_admin_users in public schema."""
    from app.services.platform_login_limiter import consume_login_attempt
    client_ip = http_request.client.host if http_request.client else "unknown"
    if not await consume_login_attempt(db, request.email, client_ip):
        raise HTTPException(status_code=429, detail="Too many login attempts", headers={"Retry-After": "300"})
    result = await db.execute(
        select(PlatformAdminUser).where(PlatformAdminUser.email == request.email)
    )
    admin = result.scalar_one_or_none()
    if not verify_password(request.password, admin.password_hash if admin else None) or not admin:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not admin.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated")
    token = create_platform_admin_token(str(admin.id), admin.role)
    return PlatformLoginResponse(access_token=token, token_type="bearer")