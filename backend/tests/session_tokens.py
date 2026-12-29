"""Real, revocable employee sessions for fixtures that exercise HTTP guards.

The per-run namespace lets synchronous header builders refer to an actor's
already persisted test session without passing session state across fixtures.
No auth dependency is overridden. Missing or revoked rows must fail normally.
"""
from uuid import uuid4, uuid5

from app.core.security import create_access_token
from app.services.refresh_session_service import issue_refresh_session

_NAMESPACE = uuid4()


def _session_id(user_id):
    return uuid5(_NAMESPACE, str(user_id))


async def seed_employee_session(db, user):
    binding = db.info.get("tenant_binding")
    await issue_refresh_session(
        db, user.user_id,
        tenant_id=str(binding.tenant_id) if binding else None,
        session_id=_session_id(user.user_id),
    )


def employee_token(claims):
    return create_access_token({**claims, "sid": str(_session_id(claims["sub"]))})


def tenant_employee_token(user_id, tenant_id, role_id):
    return employee_token({"sub": user_id, "tenant_id": tenant_id, "role_id": role_id})
