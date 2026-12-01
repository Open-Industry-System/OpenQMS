import re
import uuid

from pydantic import BaseModel, EmailStr, Field, field_validator


class LoginRequest(BaseModel):
    username: str
    password: str


def validate_password_complexity(v: str) -> str:
    if len(v) < 8:
        raise ValueError("Password must be at least 8 characters long")
    if len(v.encode("utf-8")) > 72:
        raise ValueError("Password must not be longer than 72 bytes")
    if not re.search(r"[A-Z]", v):
        raise ValueError("Password must contain at least one uppercase letter")
    if not re.search(r"[a-z]", v):
        raise ValueError("Password must contain at least one lowercase letter")
    if not re.search(r"\d", v):
        raise ValueError("Password must contain at least one digit")
    if not re.search(r"[!@#$%^&*(),.?\":{}|<>_\-+=\[\]\\;'/`~]", v):
        raise ValueError("Password must contain at least one special character")
    return v


class RegisterRequest(BaseModel):
    username: str
    password: str
    display_name: str | None = None
    email: EmailStr | None = None
    role_key: str = "viewer"

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return validate_password_complexity(v)


class UserUpdateRequest(BaseModel):
    display_name: str | None = None
    email: EmailStr | None = None
    role_key: str | None = None
    is_active: bool | None = None
    password: str | None = None
    default_factory_id: uuid.UUID | None = None
    factory_ids: list[uuid.UUID] | None = None

    @field_validator("email", mode="before")
    @classmethod
    def _empty_email_to_none(cls, v):
        # empty/whitespace-only strings become None before EmailStr validation to avoid 422 (matches the frontend trim->null)
        if isinstance(v, str) and v.strip() == "":
            return None
        return v



class UserResponse(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str | None
    email: str | None
    role_key: str = ""
    legacy_role: str | None = None
    permissions: dict[str, int] = Field(default_factory=dict)
    product_lines: list[dict] = Field(default_factory=list)
    bypass_row_level_security: bool = False
    auditor_info: dict | None = None
    is_active: bool
    factory_scope: dict | None = None   # {"accessible_factory_ids": [...]|null, "default_factory_id": "..."}
    factories: list[dict] = Field(default_factory=list)  # [{"id": ..., "code": ..., "name": ..., ...}]

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None
    token_type: str = "bearer"
    user: UserResponse


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class RefreshTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
