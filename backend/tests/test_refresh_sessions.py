import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from jose import jwt
from sqlalchemy import delete, select, text
from sqlalchemy.orm import selectinload

from app.api import auth as auth_api
from app.config import settings
from app.core.security import create_refresh_token, decode_refresh_token, hash_password
from app.database import get_db
from app.main import app
from app.models.audit import AuditLog
from app.models.login_audit_log import LoginAuditLog
from app.models.role import RoleDefinition
from app.models.user import User
from app.models.user_refresh_session import UserRefreshSession
from app.services.refresh_session_service import issue_refresh_session
from app.services.user_service import update_user

pytestmark = pytest.mark.requires_db

VALID_PASSWORD = "SessionTest!2026"


async def make_loginable_viewer(db, default_factory, username: str) -> User:
    role = (
        await db.execute(
            select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
        )
    ).scalar_one()
    user = User(
        user_id=uuid.uuid4(),
        username=username,
        display_name="Refresh Session Viewer",
        password_hash=hash_password(VALID_PASSWORD),
        role_id=role.id,
        legacy_role="viewer",
        is_active=True,
        factory_id=default_factory.id,
    )
    db.add(user)
    await db.flush()
    return user


@pytest.mark.asyncio
async def test_refresh_sessions_allow_multiple_rows_per_user(db, admin_user):
    first = UserRefreshSession(
        user_id=admin_user.user_id,
        token_hash=hashlib.sha256(b"first").hexdigest(),
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    second = UserRefreshSession(
        user_id=admin_user.user_id,
        token_hash=hashlib.sha256(b"second").hexdigest(),
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    db.add_all([first, second])
    await db.flush()

    assert first.session_id is not None
    assert second.session_id is not None
    assert first.session_id != second.session_id

    rows = (
        await db.execute(
            select(UserRefreshSession).where(
                UserRefreshSession.user_id == admin_user.user_id
            )
        )
    ).scalars().all()
    assert {row.session_id for row in rows} == {
        first.session_id,
        second.session_id,
    }


@pytest.mark.asyncio
async def test_two_logins_create_two_refresh_sessions(
    admin_client, db, default_factory
):
    user = await make_loginable_viewer(
        db, default_factory, f"shared_viewer_{uuid.uuid4().hex[:8]}"
    )

    first = await admin_client.post(
        "/api/auth/login",
        json={"username": user.username, "password": VALID_PASSWORD},
    )
    second = await admin_client.post(
        "/api/auth/login",
        json={"username": user.username, "password": VALID_PASSWORD},
    )

    assert first.status_code == second.status_code == 200
    assert first.json()["refresh_token"] != second.json()["refresh_token"]
    rows = (
        await db.execute(
            select(UserRefreshSession).where(
                UserRefreshSession.user_id == user.user_id,
                UserRefreshSession.revoked_at.is_(None),
            )
        )
    ).scalars().all()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_rotating_one_session_invalidates_only_its_old_token(
    admin_client, db, default_factory
):
    user = await make_loginable_viewer(
        db, default_factory, f"rotating_viewer_{uuid.uuid4().hex[:8]}"
    )
    first_login = await admin_client.post(
        "/api/auth/login",
        json={"username": user.username, "password": VALID_PASSWORD},
    )
    second_login = await admin_client.post(
        "/api/auth/login",
        json={"username": user.username, "password": VALID_PASSWORD},
    )
    first_token = first_login.json()["refresh_token"]
    second_token = second_login.json()["refresh_token"]

    first_rotation = await admin_client.post(
        "/api/auth/refresh", json={"refresh_token": first_token}
    )
    first_reuse = await admin_client.post(
        "/api/auth/refresh", json={"refresh_token": first_token}
    )
    second_rotation = await admin_client.post(
        "/api/auth/refresh", json={"refresh_token": second_token}
    )

    assert first_rotation.status_code == 200
    assert first_reuse.status_code == 401
    assert second_rotation.status_code == 200
    rotated_first_token = first_rotation.json()["refresh_token"]
    first_payload = decode_refresh_token(first_token)
    rotated_first_payload = decode_refresh_token(rotated_first_token)
    assert first_payload is not None
    assert rotated_first_payload is not None
    assert rotated_first_payload["sid"] == first_payload["sid"]
    assert rotated_first_payload["jti"] != first_payload["jti"]
    assert rotated_first_token != first_token
    assert second_rotation.json()["refresh_token"] != second_token


@pytest.mark.asyncio
@pytest.mark.parametrize("session_state", ["expired", "revoked"])
async def test_expired_or_revoked_refresh_session_returns_401(
    admin_client, db, default_factory, session_state
):
    user = await make_loginable_viewer(
        db, default_factory, f"{session_state}_viewer_{uuid.uuid4().hex[:8]}"
    )
    login_response = await admin_client.post(
        "/api/auth/login",
        json={"username": user.username, "password": VALID_PASSWORD},
    )
    raw_token = login_response.json()["refresh_token"]
    payload = decode_refresh_token(raw_token)
    assert payload is not None
    assert payload.get("sid") is not None
    session = await db.get(UserRefreshSession, uuid.UUID(payload["sid"]))
    assert session is not None
    if session_state == "expired":
        session.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    else:
        session.revoked_at = datetime.now(UTC)
    await db.flush()

    response = await admin_client.post(
        "/api/auth/refresh", json={"refresh_token": raw_token}
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_legacy_refresh_token_upgrades_once_and_clears_legacy_fields(
    admin_client, db, default_factory
):
    user = await make_loginable_viewer(
        db, default_factory, f"legacy_viewer_{uuid.uuid4().hex[:8]}"
    )
    legacy_token, legacy_expires = create_refresh_token(str(user.user_id))
    user.refresh_token = legacy_token
    user.refresh_token_expires = legacy_expires
    await db.flush()

    upgraded = await admin_client.post(
        "/api/auth/refresh", json={"refresh_token": legacy_token}
    )
    reused = await admin_client.post(
        "/api/auth/refresh", json={"refresh_token": legacy_token}
    )

    assert upgraded.status_code == 200
    upgraded_token = upgraded.json()["refresh_token"]
    upgraded_payload = decode_refresh_token(upgraded_token)
    assert upgraded_payload is not None
    assert upgraded_payload.get("sid") is not None
    assert upgraded_payload.get("jti") is not None
    assert user.refresh_token is None
    assert user.refresh_token_expires is None
    rows = (
        await db.execute(
            select(UserRefreshSession).where(
                UserRefreshSession.user_id == user.user_id
            )
        )
    ).scalars().all()
    assert len(rows) == 1
    assert reused.status_code == 401


@pytest.mark.asyncio
async def test_password_reset_revokes_all_target_tokens_after_commit(sessionmaker):
    target_id = uuid.uuid4()
    other_id = uuid.uuid4()
    target_tokens: list[str] = []
    other_token = ""
    try:
        async with sessionmaker() as setup_db:
            role = (
                await setup_db.execute(
                    select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
                )
            ).scalar_one()
            setup_db.add_all([
                User(
                    user_id=target_id,
                    username=f"reset_target_{uuid.uuid4().hex[:8]}",
                    display_name="Reset Target",
                    password_hash=hash_password(VALID_PASSWORD),
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                ),
                User(
                    user_id=other_id,
                    username=f"reset_other_{uuid.uuid4().hex[:8]}",
                    display_name="Reset Other",
                    password_hash=hash_password(VALID_PASSWORD),
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                ),
            ])
            await setup_db.flush()
            target_tokens = [
                (await issue_refresh_session(setup_db, target_id))[0],
                (await issue_refresh_session(setup_db, target_id))[0],
            ]
            other_token = (await issue_refresh_session(setup_db, other_id))[0]
            target = (
                await setup_db.execute(
                    select(User)
                    .options(selectinload(User.role_definition))
                    .where(User.user_id == target_id)
                )
            ).scalar_one()
            await update_user(
                setup_db,
                target.user_id,
                {"password": "ValidPass123!"},
                other_id,
            )
            await setup_db.commit()

        async def request_db():
            async with sessionmaker() as session:
                yield session

        previous_override = app.dependency_overrides.get(get_db)
        app.dependency_overrides[get_db] = request_db
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                from app.core.security import create_access_token
                for token in target_tokens:
                    claims = {"sub": str(target_id), "sid": decode_refresh_token(token)["sid"]}
                    assert await _me(client, create_access_token(claims)) == 401
                other = {"sub": str(other_id), "sid": decode_refresh_token(other_token)["sid"]}
                assert await _me(client, create_access_token(other)) == 200
                target_responses = [
                    await client.post("/api/auth/refresh", json={"refresh_token": token})
                    for token in target_tokens
                ]
                other_response = await client.post(
                    "/api/auth/refresh", json={"refresh_token": other_token}
                )

            assert all(response.status_code == 401 for response in target_responses)
            assert other_response.status_code == 200
        finally:
            if previous_override is None:
                app.dependency_overrides.pop(get_db, None)
            else:
                app.dependency_overrides[get_db] = previous_override
    finally:
        async with sessionmaker() as cleanup_db:
            await cleanup_db.execute(
                delete(AuditLog).where(
                    AuditLog.record_id == target_id,
                    AuditLog.table_name == "users",
                )
            )
            await cleanup_db.execute(
                delete(UserRefreshSession).where(
                    UserRefreshSession.user_id.in_([target_id, other_id])
                )
            )
            await cleanup_db.execute(
                delete(User).where(User.user_id.in_([target_id, other_id]))
            )
            await cleanup_db.commit()


@pytest.mark.asyncio
async def test_password_reset_between_login_phases_rejects_old_credentials(
    sessionmaker, monkeypatch
):
    target_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    target_username = f"lock_login_target_{uuid.uuid4().hex[:8]}"
    phase_one_read = asyncio.Event()
    before_phase_two_lock = asyncio.Event()
    release_phase_two_lock = asyncio.Event()
    login_task = None
    reset_task = None
    previous_override = app.dependency_overrides.get(get_db)

    class PausingSession:
        def __init__(self, session):
            self._session = session

        async def execute(self, statement, *args, **kwargs):
            is_locked = getattr(statement, "_for_update_arg", None) is not None
            if getattr(statement, "is_select", False) and not is_locked and not phase_one_read.is_set():
                phase_one_read.set()
            elif (
                is_locked
                and phase_one_read.is_set()
                and not before_phase_two_lock.is_set()
            ):
                before_phase_two_lock.set()
                await release_phase_two_lock.wait()
            return await self._session.execute(statement, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._session, name)

    monkeypatch.setattr(
        "app.services.user_service.hash_password",
        lambda _password: "new-password-hash",
    )
    try:
        async with sessionmaker() as setup_db:
            role = (
                await setup_db.execute(
                    select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
                )
            ).scalar_one()
            setup_db.add_all([
                User(
                    user_id=target_id,
                    username=target_username,
                    display_name="Locked Login Target",
                    password_hash=hash_password(VALID_PASSWORD),
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                ),
                User(
                    user_id=actor_id,
                    username=f"lock_login_actor_{uuid.uuid4().hex[:8]}",
                    display_name="Locked Login Actor",
                    password_hash="actor-password-hash",
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                ),
            ])
            await setup_db.commit()

        async def request_db():
            async with sessionmaker() as session:
                yield PausingSession(session)

        async def reset_password():
            async with sessionmaker() as reset_db:
                target = (
                    await reset_db.execute(
                        select(User)
                        .options(selectinload(User.role_definition))
                        .where(User.user_id == target_id)
                    )
                ).scalar_one()
                await update_user(
                    reset_db,
                    target.user_id,
                    {"password": "ValidPass123!"},
                    actor_id,
                )
                await reset_db.commit()

        app.dependency_overrides[get_db] = request_db
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            login_task = asyncio.create_task(
                client.post(
                    "/api/auth/login",
                    json={"username": target_username, "password": VALID_PASSWORD},
                )
            )
            await asyncio.wait_for(phase_one_read.wait(), timeout=2.0)
            await asyncio.wait_for(before_phase_two_lock.wait(), timeout=2.0)

            reset_task = asyncio.create_task(reset_password())
            await reset_task

            release_phase_two_lock.set()
            login_response = await login_task
            assert login_response.status_code == 401

        async with sessionmaker() as verify_db:
            sessions = (
                await verify_db.execute(
                    select(UserRefreshSession).where(
                        UserRefreshSession.user_id == target_id
                    )
                )
            ).scalars().all()
            assert sessions == []
    finally:
        release_phase_two_lock.set()
        if login_task is not None:
            await asyncio.gather(login_task, return_exceptions=True)
        if reset_task is not None:
            await asyncio.gather(reset_task, return_exceptions=True)
        if previous_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous_override
        async with sessionmaker() as cleanup_db:
            await cleanup_db.execute(
                delete(LoginAuditLog).where(LoginAuditLog.username == target_username)
            )
            await cleanup_db.execute(
                delete(LoginAuditLog).where(
                    LoginAuditLog.user_id.in_([target_id, actor_id])
                )
            )
            await cleanup_db.execute(
                delete(AuditLog).where(
                    AuditLog.record_id == target_id,
                    AuditLog.table_name == "users",
                )
            )
            await cleanup_db.execute(
                delete(UserRefreshSession).where(
                    UserRefreshSession.user_id.in_([target_id, actor_id])
                )
            )
            await cleanup_db.execute(
                delete(User).where(User.user_id.in_([target_id, actor_id]))
            )
            await cleanup_db.commit()


@pytest.mark.asyncio
async def test_wrong_password_login_does_not_wait_on_user_lock(sessionmaker, monkeypatch):
    target_id = uuid.uuid4()
    target_username = f"wrong_password_target_{uuid.uuid4().hex[:8]}"
    previous_override = app.dependency_overrides.get(get_db)
    verify_called = asyncio.Event()
    login_task = None

    loop = asyncio.get_running_loop()

    def wrong_password(_password, _hash):
        loop.call_soon_threadsafe(verify_called.set)
        return False

    monkeypatch.setattr(auth_api, "verify_password", wrong_password)
    try:
        async with sessionmaker() as setup_db:
            role = (
                await setup_db.execute(
                    select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
                )
            ).scalar_one()
            setup_db.add(
                User(
                    user_id=target_id,
                    username=target_username,
                    display_name="Wrong Password Target",
                    password_hash="password-hash",
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                )
            )
            await setup_db.commit()

        async def request_db():
            async with sessionmaker() as session:
                yield session

        async with sessionmaker() as lock_db:
            await lock_db.execute(
                select(User)
                .where(User.user_id == target_id)
                .with_for_update(of=User)
            )
            app.dependency_overrides[get_db] = request_db
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                login_task = asyncio.create_task(
                    client.post(
                        "/api/auth/login",
                        json={"username": target_username, "password": "wrong"},
                    )
                )
                try:
                    await asyncio.wait_for(verify_called.wait(), timeout=0.2)
                    verification_reached = True
                except asyncio.TimeoutError:
                    verification_reached = False
                finally:
                    await lock_db.rollback()
                response = await login_task
            assert verification_reached
            assert response.status_code == 401
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous_override
        async with sessionmaker() as cleanup_db:
            await cleanup_db.execute(
                delete(LoginAuditLog).where(LoginAuditLog.username == target_username)
            )
            await cleanup_db.execute(delete(User).where(User.user_id == target_id))
            await cleanup_db.commit()


@pytest.mark.asyncio
async def test_old_password_login_is_rejected_after_password_reset(sessionmaker):
    target_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    target_username = f"reset_first_target_{uuid.uuid4().hex[:8]}"
    previous_override = app.dependency_overrides.get(get_db)
    try:
        async with sessionmaker() as setup_db:
            role = (
                await setup_db.execute(
                    select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
                )
            ).scalar_one()
            setup_db.add_all([
                User(
                    user_id=target_id,
                    username=target_username,
                    display_name="Reset First Target",
                    password_hash=hash_password(VALID_PASSWORD),
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                ),
                User(
                    user_id=actor_id,
                    username=f"reset_first_actor_{uuid.uuid4().hex[:8]}",
                    display_name="Reset First Actor",
                    password_hash="actor-password-hash",
                    role_id=role.id,
                    legacy_role="viewer",
                    is_active=True,
                ),
            ])
            await setup_db.flush()
            target = (
                await setup_db.execute(
                    select(User)
                    .options(selectinload(User.role_definition))
                    .where(User.user_id == target_id)
                )
            ).scalar_one()
            await update_user(
                setup_db,
                target.user_id,
                {"password": "ValidPass123!"},
                actor_id,
            )
            await setup_db.commit()

        async def request_db():
            async with sessionmaker() as session:
                yield session

        app.dependency_overrides[get_db] = request_db
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/auth/login",
                json={"username": target_username, "password": VALID_PASSWORD},
            )
        assert response.status_code == 401
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous_override
        async with sessionmaker() as cleanup_db:
            await cleanup_db.execute(
                delete(LoginAuditLog).where(LoginAuditLog.username == target_username)
            )
            await cleanup_db.execute(
                delete(AuditLog).where(
                    AuditLog.record_id == target_id,
                    AuditLog.table_name == "users",
                )
            )
            await cleanup_db.execute(
                delete(UserRefreshSession).where(
                    UserRefreshSession.user_id.in_([target_id, actor_id])
                )
            )
            await cleanup_db.execute(
                delete(User).where(User.user_id.in_([target_id, actor_id]))
            )
            await cleanup_db.commit()


@pytest.mark.asyncio
async def test_concurrent_rotation_of_same_token_has_at_most_one_success(sessionmaker):
    session_id = uuid.uuid4()
    user_id = uuid.uuid4()
    raw_token = jwt.encode(
        {
            "sub": str(user_id),
            "sid": str(session_id),
            "jti": str(uuid.uuid4()),
            "type": "refresh",
            "exp": datetime.now(UTC) + timedelta(days=7),
        },
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )

    async with sessionmaker() as setup_db:
        role = (
            await setup_db.execute(
                select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
            )
        ).scalar_one()
        setup_db.add(
            User(
                user_id=user_id,
                username=f"concurrent_viewer_{uuid.uuid4().hex[:8]}",
                display_name="Concurrent Refresh Viewer",
                password_hash="unused",
                role_id=role.id,
                legacy_role="viewer",
                is_active=True,
                factory_id=None,
            )
        )
        setup_db.add(
            UserRefreshSession(
                session_id=session_id,
                user_id=user_id,
                token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
                expires_at=datetime.now(UTC) + timedelta(days=7),
            )
        )
        await setup_db.commit()

    async def request_db():
        async with sessionmaker() as session:
            yield session

    previous_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = request_db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                client.post(
                    "/api/auth/refresh", json={"refresh_token": raw_token}
                ),
                client.post(
                    "/api/auth/refresh", json={"refresh_token": raw_token}
                ),
            )

        assert sorted(response.status_code for response in responses) == [200, 401]
        successful = next(response for response in responses if response.status_code == 200)
        new_token = successful.json()["refresh_token"]
        async with sessionmaker() as verify_db:
            session = await verify_db.get(UserRefreshSession, session_id)
            assert session is not None
            assert session.token_hash == hashlib.sha256(
                new_token.encode("utf-8")
            ).hexdigest()
            assert session.token_hash != hashlib.sha256(
                raw_token.encode("utf-8")
            ).hexdigest()
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous_override
        async with sessionmaker() as cleanup_db:
            await cleanup_db.execute(
                delete(UserRefreshSession).where(
                    UserRefreshSession.user_id == user_id
                )
            )
            await cleanup_db.execute(delete(User).where(User.user_id == user_id))
            await cleanup_db.commit()


@pytest.mark.asyncio
async def test_issuance_locks_user_before_cleaning_expired_sessions(sessionmaker):
    user_id = uuid.uuid4()
    expired_session_id = uuid.uuid4()
    async with sessionmaker() as setup_db:
        role = (
            await setup_db.execute(
                select(RoleDefinition).where(RoleDefinition.role_key == "viewer")
            )
        ).scalar_one()
        setup_db.add(
            User(
                user_id=user_id,
                username=f"lock_order_viewer_{uuid.uuid4().hex[:8]}",
                display_name="Lock Order Viewer",
                password_hash="unused",
                role_id=role.id,
                legacy_role="viewer",
                is_active=True,
                factory_id=None,
            )
        )
        setup_db.add(
            UserRefreshSession(
                session_id=expired_session_id,
                user_id=user_id,
                token_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
                expires_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        await setup_db.commit()

    issue_task = None
    try:
        async with (
            sessionmaker() as user_lock_db,
            sessionmaker() as issue_db,
            sessionmaker() as observer_db,
        ):
            try:
                await user_lock_db.execute(
                    select(User.user_id)
                    .where(User.user_id == user_id)
                    .with_for_update()
                )
                issue_pid = await issue_db.scalar(text("SELECT pg_backend_pid()"))
                issue_task = asyncio.create_task(
                    issue_refresh_session(issue_db, user_id)
                )

                for _ in range(100):
                    wait_event_type = await observer_db.scalar(
                        text(
                            "SELECT wait_event_type FROM pg_stat_activity "
                            "WHERE pid = :pid"
                        ),
                        {"pid": issue_pid},
                    )
                    if wait_event_type == "Lock":
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("refresh issuance did not reach a database lock wait")

                unlocked_expired_session = (
                    await observer_db.execute(
                        select(UserRefreshSession.session_id)
                        .where(UserRefreshSession.session_id == expired_session_id)
                        .with_for_update(nowait=True)
                    )
                ).scalar_one()
                assert unlocked_expired_session == expired_session_id
                await observer_db.rollback()
                await user_lock_db.rollback()
                await asyncio.wait_for(issue_task, timeout=2)
            finally:
                await observer_db.rollback()
                await user_lock_db.rollback()
                if issue_task is not None:
                    await asyncio.gather(issue_task, return_exceptions=True)
                await issue_db.rollback()
    finally:
        async with sessionmaker() as cleanup_db:
            await cleanup_db.execute(
                delete(UserRefreshSession).where(
                    UserRefreshSession.user_id == user_id
                )
            )
            await cleanup_db.execute(delete(User).where(User.user_id == user_id))
            await cleanup_db.commit()


@pytest.mark.asyncio
async def test_reusing_predecessor_revokes_successor(admin_client, db, default_factory):
    user = await make_loginable_viewer(db, default_factory, f"reuse_{uuid.uuid4().hex[:8]}")
    login = await admin_client.post("/api/auth/login", json={"username": user.username, "password": VALID_PASSWORD})
    original = login.json()["refresh_token"]
    first = await admin_client.post("/api/auth/refresh", json={"refresh_token": original})
    assert first.status_code == 200
    successor = first.json()["refresh_token"]
    replay = await admin_client.post("/api/auth/refresh", json={"refresh_token": original})
    assert replay.status_code == 401
    rejected = await admin_client.post("/api/auth/refresh", json={"refresh_token": successor})
    assert rejected.status_code == 401


@pytest.mark.asyncio
async def test_rotation_does_not_extend_session_absolute_expiry(admin_client, db, default_factory):
    user = await make_loginable_viewer(db, default_factory, f"expiry_{uuid.uuid4().hex[:8]}")
    login = await admin_client.post("/api/auth/login", json={"username": user.username, "password": VALID_PASSWORD})
    original = login.json()["refresh_token"]
    payload = decode_refresh_token(original)
    row = await db.get(UserRefreshSession, uuid.UUID(payload["sid"]))
    absolute_expiry = datetime.now(UTC) + timedelta(minutes=2)
    row.expires_at = absolute_expiry
    await db.flush()
    refreshed = await admin_client.post("/api/auth/refresh", json={"refresh_token": original})
    assert refreshed.status_code == 200
    assert row.expires_at == absolute_expiry
    assert decode_refresh_token(refreshed.json()["refresh_token"])["exp"] == int(absolute_expiry.timestamp())


@pytest.mark.asyncio
async def test_logout_revokes_session_server_side(admin_client, db, default_factory):
    user = await make_loginable_viewer(db, default_factory, f"logout_{uuid.uuid4().hex[:8]}")
    login = await admin_client.post("/api/auth/login", json={"username": user.username, "password": VALID_PASSWORD})
    original = login.json()["refresh_token"]
    assert (await admin_client.post("/api/auth/logout", json={"refresh_token": original})).status_code == 204
    assert (await admin_client.post("/api/auth/refresh", json={"refresh_token": original})).status_code == 401
    assert (await admin_client.post("/api/auth/logout", json={"refresh_token": original})).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["replay", "logout"])
async def test_legacy_upgrade_keeps_absolute_expiry_and_family_revocation(admin_client, db, default_factory, operation):
    user = await make_loginable_viewer(db, default_factory, f"legacy_family_{uuid.uuid4().hex[:8]}")
    legacy, _ = create_refresh_token(str(user.user_id))
    absolute = datetime.now(UTC) + timedelta(minutes=2)
    user.refresh_token, user.refresh_token_expires = legacy, absolute
    await db.flush()
    upgraded = await admin_client.post("/api/auth/refresh", json={"refresh_token": legacy})
    assert upgraded.status_code == 200
    successor = upgraded.json()["refresh_token"]
    assert decode_refresh_token(successor)["exp"] == int(absolute.timestamp())
    endpoint = "/api/auth/refresh" if operation == "replay" else "/api/auth/logout"
    predecessor = await admin_client.post(endpoint, json={"refresh_token": legacy})
    assert predecessor.status_code == (401 if operation == "replay" else 204)
    final = await admin_client.post("/api/auth/refresh", json={"refresh_token": successor})
    assert final.status_code == 401


@pytest.fixture
async def browser(db, monkeypatch):
    """Exercise the actual bearer dependency, including server-side state."""
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _login_browser(browser, user):
    response = await browser.post(
        "/api/auth/login", json={"username": user.username, "password": VALID_PASSWORD}
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _me(browser, access_token):
    return (await browser.get("/api/auth/me", headers={"Authorization": "Bearer " + access_token})).status_code


@pytest.mark.parametrize("operation", ["logout", "replay"])
async def test_access_session_revokes_one_device_and_its_rotations(browser, db, default_factory, operation):
    user = await make_loginable_viewer(db, default_factory, f"browser_{uuid.uuid4().hex[:8]}")
    first = await _login_browser(browser, user)
    other = await _login_browser(browser, user)
    predecessor = {"refresh_token": first["refresh_token"]}
    rotated = (await browser.post("/api/auth/refresh", json=predecessor)).json()
    assert await _me(browser, first["access_token"]) == 200
    assert await _me(browser, rotated["access_token"]) == 200
    if operation == "logout":
        assert (await browser.post("/api/auth/logout", json=predecessor)).status_code == 204
    else:
        assert (await browser.post("/api/auth/refresh", json=predecessor)).status_code == 401
    assert await _me(browser, first["access_token"]) == 401
    assert await _me(browser, rotated["access_token"]) == 401
    assert await _me(browser, other["access_token"]) == 200
    assert (await browser.post("/api/auth/refresh", json={"refresh_token": rotated["refresh_token"]})).status_code == 401


async def test_access_requires_matching_live_session(browser, db, default_factory):
    from app.core.security import create_access_token, verify_token

    user = await make_loginable_viewer(db, default_factory, f"expired_{uuid.uuid4().hex[:8]}")
    peer = await make_loginable_viewer(db, default_factory, f"peer_{uuid.uuid4().hex[:8]}")
    pair = await _login_browser(browser, user)
    sid = verify_token(pair["access_token"])["sid"]
    assert sid == decode_refresh_token(pair["refresh_token"])["sid"]
    for invalid in (
        {"sub": str(user.user_id)},
        {"sub": str(user.user_id), "sid": "invalid"},
        {"sub": str(peer.user_id), "sid": sid},
        {"sub": str(user.user_id), "sid": str(uuid.uuid4())},
        {"sub": str(user.user_id), "sid": sid, "tenant_id": str(uuid.uuid4())},
    ):
        assert await _me(browser, create_access_token(invalid)) == 401

    row = await db.get(UserRefreshSession, uuid.UUID(sid))
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db.flush()
    assert await _me(browser, pair["access_token"]) == 401


async def test_legacy_upgrade_issues_revocable_access(browser, db, default_factory):
    user = await make_loginable_viewer(db, default_factory, f"upgrade_{uuid.uuid4().hex[:8]}")
    legacy, expiry = create_refresh_token(str(user.user_id))
    user.refresh_token = legacy
    user.refresh_token_expires = expiry
    await db.flush()
    pair = (await browser.post("/api/auth/refresh", json={"refresh_token": legacy})).json()
    assert await _me(browser, pair["access_token"]) == 200
    assert (await browser.post("/api/auth/logout", json={"refresh_token": legacy})).status_code == 204
    assert await _me(browser, pair["access_token"]) == 401


async def test_preview_success_refunds_and_failed_source_does_not_block_other_visitors(
    admin_client, db, default_factory, monkeypatch,
):
    from app.services import employee_login_limiter

    monkeypatch.setattr(settings, "PREVIEW_LOGIN_PROXY_TOKEN", "test-edge-only")
    monkeypatch.setattr(employee_login_limiter, "SOURCE_MAX", 1)
    user = await make_loginable_viewer(db, default_factory, f"preview_{uuid.uuid4().hex[:8]}")
    credentials = {"username": user.username, "password": VALID_PASSWORD}
    headers = {"X-OpenQMS-Proxy": "test-edge-only", "X-OpenQMS-Client": "192.0.2.37"}
    for _ in range(2):
        assert (await admin_client.post("/api/auth/login", json=credentials, headers=headers)).status_code == 200
    failed = {**credentials, "password": "wrong"}
    assert (await admin_client.post("/api/auth/login", json=failed, headers=headers)).status_code == 401
    other = {**headers, "X-OpenQMS-Client": "192.0.2.38"}
    assert (await admin_client.post("/api/auth/login", json=credentials, headers=other)).status_code == 200
    assert (await admin_client.post("/api/auth/login", json=credentials, headers=headers)).status_code == 429


@pytest.mark.asyncio
async def test_browser_cookie_rotation_csrf_and_logout(admin_client, db, default_factory):
    user = await make_loginable_viewer(db, default_factory, f"browser_{uuid.uuid4().hex[:8]}")
    credentials = {"username": user.username, "password": VALID_PASSWORD}
    base = "https://qms.example.test/api/auth"
    headers = {"Origin": "https://qms.example.test", "Sec-Fetch-Site": "same-origin",
               "X-OpenQMS-Browser": "login"}
    # Browsers cannot select the SDK's JSON-token response by dropping the marker.
    denied = await admin_client.post(base + "/login", headers={"Origin": headers["Origin"]}, json=credentials)
    assert denied.status_code == 403 and "set-cookie" not in denied.headers
    login = await admin_client.post(base + "/login", headers=headers, json=credentials)
    assert login.status_code == 200
    assert "refresh_token" not in login.json()
    assert login.headers["cache-control"] == "no-store"
    sid = jwt.get_unverified_claims(login.json()["access_token"])["sid"]
    headers["X-OpenQMS-Browser"] = sid
    cookie = "oq_refresh_" + sid
    raw = login.cookies[cookie]
    for attr in ("HttpOnly", "Secure", "Path=/api/auth", "SameSite=strict"):
        assert attr in login.headers["set-cookie"]
    assert "domain=" not in login.headers["set-cookie"].lower()

    for route in ("/refresh", "/logout"):
        for rejected in (
            {}, {"Origin": headers["Origin"]},
            {**headers, "Sec-Fetch-Site": "same-site"},
            {**headers, "Origin": "https://foreign.test"},
            {**headers, "Origin": "http://qms.example.test"},
            {**headers, "X-OpenQMS-Browser": str(uuid.uuid4())},
        ):
            result = await admin_client.post(base + route, headers=rejected)
            assert result.status_code in (401, 403) and "set-cookie" not in result.headers
        mixed = await admin_client.post(base + route, headers=headers, json={"refresh_token": raw})
        assert mixed.status_code == 401
    refreshed = await admin_client.post(base + "/refresh", headers=headers)
    assert refreshed.status_code == 200
    assert "refresh_token" not in refreshed.json() and refreshed.cookies[cookie] != raw
    assert jwt.get_unverified_claims(refreshed.json()["access_token"])["sid"] == sid
    assert refreshed.headers["cache-control"] == "no-store"

    logout = await admin_client.post(base + "/logout", headers=headers)
    assert logout.status_code == 204 and "Max-Age=0" in logout.headers["set-cookie"]
    assert cookie not in admin_client.cookies
    assert (await admin_client.post(base + "/refresh", headers=headers)).status_code == 401
    replay = await admin_client.post(base + "/refresh", json={"refresh_token": refreshed.cookies[cookie]})
    assert replay.status_code == 401


@pytest.mark.asyncio
async def test_browser_old_logout_cannot_revoke_new_login(admin_client, db, default_factory):
    user = await make_loginable_viewer(db, default_factory, f"tabs_{uuid.uuid4().hex[:8]}")
    headers = {"Origin": "http://test", "X-OpenQMS-Browser": "login"}
    credentials = {"username": user.username, "password": VALID_PASSWORD}
    first = await admin_client.post("/api/auth/login", headers=headers, json=credentials)
    second = await admin_client.post("/api/auth/login", headers=headers, json=credentials)
    first_sid, second_sid = (jwt.get_unverified_claims(r.json()["access_token"])["sid"]
                             for r in (first, second))
    assert first_sid != second_sid
    assert "oq_refresh_" + first_sid not in admin_client.cookies
    headers["X-OpenQMS-Browser"] = first_sid
    assert (await admin_client.post("/api/auth/logout", headers=headers)).status_code == 401
    headers["X-OpenQMS-Browser"] = second_sid
    assert (await admin_client.post("/api/auth/refresh", headers=headers)).status_code == 200


@pytest.mark.parametrize("mode", ["disabled", "preview"])
async def test_success_budget_stops_before_bcrypt_and_session_issue(browser, db, default_factory, monkeypatch, mode):
    from unittest.mock import AsyncMock

    from app.services import employee_login_limiter as limiter

    monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", mode)
    monkeypatch.setattr(limiter, "VERIFY_ACCOUNT_MAX", 1)
    user = await make_loginable_viewer(db, default_factory, f"work_{uuid.uuid4().hex[:8]}")
    credentials = {"username": user.username, "password": VALID_PASSWORD}
    assert (await browser.post("/api/auth/login", json=credentials)).status_code == 200
    check, issue = AsyncMock(), AsyncMock()
    monkeypatch.setattr(auth_api, "check_password", check)
    monkeypatch.setattr(auth_api, "issue_refresh_session", issue)
    denied = await browser.post("/api/auth/login", json=credentials)
    assert denied.status_code == 429 and denied.headers["Retry-After"] == "60"
    check.assert_not_awaited()
    issue.assert_not_awaited()


async def test_session_capacity_revokes_oldest_and_retains_audit(browser, db, default_factory, monkeypatch):
    from app.services import refresh_session_service

    monkeypatch.setattr(refresh_session_service, "MAX_ACTIVE_SESSIONS", 2)
    user = await make_loginable_viewer(db, default_factory, f"bounded_{uuid.uuid4().hex[:8]}")
    pairs = [await _login_browser(browser, user) for _ in range(3)]
    assert [await _me(browser, pair["access_token"]) for pair in pairs] == [401, 200, 200]
    denied = await browser.post("/api/auth/refresh", json={"refresh_token": pairs[0]["refresh_token"]})
    assert denied.status_code == 401
    audit = await db.scalars(select(LoginAuditLog).where(LoginAuditLog.user_id == user.user_id))
    assert [entry.success for entry in audit] == [True] * 3


async def test_concurrent_session_issuance_is_bounded(sessionmaker, monkeypatch):
    from app.services import refresh_session_service

    monkeypatch.setattr(refresh_session_service, "MAX_ACTIVE_SESSIONS", 2)
    user_id = uuid.uuid4()
    async with sessionmaker() as db:
        role = await db.scalar(select(RoleDefinition).where(RoleDefinition.role_key == "viewer"))
        db.add(User(user_id=user_id, username=f"cap_{user_id.hex}", display_name="Test",
                    password_hash="unused", role_id=role.id, legacy_role="viewer", is_active=True))
        await db.commit()

    async def issue():
        async with sessionmaker() as db:
            await issue_refresh_session(db, user_id)
            await db.commit()

    try:
        await asyncio.gather(*(issue() for _ in range(5)))
        async with sessionmaker() as db:
            rows = await db.scalars(select(UserRefreshSession).where(UserRefreshSession.user_id == user_id))
            assert sum(row.revoked_at is None for row in rows) == 2
    finally:
        async with sessionmaker() as db:
            await db.execute(delete(User).where(User.user_id == user_id))
            await db.commit()
