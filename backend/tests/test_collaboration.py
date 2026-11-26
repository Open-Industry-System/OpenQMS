import os
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-collaboration-tests")

import pytest
import uuid
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import select

from app.services.collaboration_service import (
    upsert_session,
    delete_session,
    get_active_users,
    delete_expired_sessions,
)
from app.models.collaboration_session import CollaborationSession
from app.models.fmea import FMEADocument


DOC_ID = uuid.UUID("123e4567-e89b-12d3-a456-426614174000")
USER_ID = uuid.uuid4()


def _create_mock_db():
    """Create a mock AsyncSession, same style as test_audit.py."""
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


def _mock_session_result(sessions: list):
    """Build the mock chain of db.execute().scalars().all()."""
    mock_result = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = sessions
    mock_result.scalars.return_value = mock_scalars
    return mock_result


@pytest.mark.asyncio
async def test_upsert_session_calls_execute_and_commit():
    """heartbeat executes SQL and commits."""
    db = _create_mock_db()
    db.execute.return_value = MagicMock()

    await upsert_session(
        db, "fmea", DOC_ID,
        user_id=USER_ID, user_name="J. Smith", action="viewing", editing_area=None,
        factory_id=uuid.uuid4(),
    )

    db.execute.assert_called_once()
    db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_heartbeat_session_carries_factory_id(db, default_factory, admin_user):
    """Real DB: the session row of the heartbeat upsert must carry the document's factory_id (N2 regression)."""
    from app.services import collaboration_service

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(),
        document_no=f"PFMEA-COLLAB-{uuid.uuid4().hex[:6]}",
        title="t",
        fmea_type="PFMEA",
        product_line_code="DC-DC-100",
        factory_id=default_factory.id,
        status="draft",
        created_by=admin_user.user_id,
        graph_data={"nodes": [], "edges": []},
    )
    db.add(fmea)
    await db.flush()

    await collaboration_service.upsert_session(
        db,
        document_type="fmea",
        document_id=fmea.fmea_id,
        user_id=admin_user.user_id,
        user_name="admin",
        action="viewing",
        editing_area=None,
        factory_id=fmea.factory_id,
    )

    row = (await db.execute(
        select(CollaborationSession).where(
            CollaborationSession.document_id == fmea.fmea_id,
            CollaborationSession.user_id == admin_user.user_id,
        )
    )).scalar_one()
    assert row.factory_id == default_factory.id


@pytest.mark.asyncio
async def test_get_active_users_filters_expired():
    """TTL filter: only users active within the last 60 seconds are returned."""
    db = _create_mock_db()

    active_session = CollaborationSession(
        document_type="fmea", document_id=DOC_ID,
        user_id=USER_ID, user_name="J. Smith", action="viewing",
        last_activity=datetime.now(timezone.utc),
    )
    db.execute.return_value = _mock_session_result([active_session])

    users = await get_active_users(db, "fmea", DOC_ID)

    assert len(users) == 1
    assert users[0].user_name == "J. Smith"
    # the query condition includes last_activity
    executed_stmt = db.execute.call_args[0][0]
    assert "last_activity" in str(executed_stmt)


@pytest.mark.asyncio
async def test_delete_expired_sessions():
    """The cleanup function runs a delete and returns the deleted count."""
    db = _create_mock_db()
    mock_result = MagicMock()
    mock_result.rowcount = 3
    db.execute.return_value = mock_result

    deleted = await delete_expired_sessions(db)

    assert deleted == 3
    db.commit.assert_called_once()


# ─── FMEA optimistic locking tests ───

FMEA_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _mock_for_update_result(lock_version: int):
    """Build the mock result of a SELECT ... FOR UPDATE query."""
    fresh = MagicMock()
    fresh.lock_version = lock_version
    fresh.title = "Original Title"
    fresh.graph_data = {"nodes": [], "edges": []}
    fresh.product_line_code = "DC-DC-100"
    fresh.version = 1
    fresh.fmea_id = FMEA_ID
    mock_result = MagicMock()
    mock_result.scalar_one.return_value = fresh
    return mock_result


@pytest.mark.asyncio
@patch("app.services.fmea_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.fmea_service.enqueue_embedding", new_callable=AsyncMock)
async def test_fmea_lock_version_mismatch(mock_embed, mock_validate):
    """Mismatching lock_version raises."""
    from app.services.fmea_service import update_fmea

    db = _create_mock_db()
    db.execute.return_value = _mock_for_update_result(lock_version=6)

    fmea = MagicMock()
    fmea.fmea_id = FMEA_ID
    fmea.lock_version = 5
    fmea.title = "Original Title"
    fmea.graph_data = {"nodes": [], "edges": []}
    fmea.product_line_code = "DC-DC-100"

    with pytest.raises(ValueError, match="lock_version_mismatch"):
        await update_fmea(
            db, fmea, title="New Title", graph_data=None,
            user_id=USER_ID, lock_version=5,
        )


@pytest.mark.asyncio
@patch("app.services.fmea_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.fmea_service.enqueue_embedding", new_callable=AsyncMock)
async def test_fmea_force_save_changed_again(mock_embed, mock_validate):
    """force save the database version changed again during force save, raises."""
    from app.services.fmea_service import update_fmea

    db = _create_mock_db()
    db.execute.return_value = _mock_for_update_result(lock_version=7)

    fmea = MagicMock()
    fmea.fmea_id = FMEA_ID
    fmea.lock_version = 5
    fmea.title = "Original Title"
    fmea.graph_data = {"nodes": [], "edges": []}
    fmea.product_line_code = "DC-DC-100"

    with pytest.raises(ValueError, match="lock_version_changed_again"):
        await update_fmea(
            db, fmea, title="New Title", graph_data=None,
            user_id=USER_ID, confirmed_latest_lock_version=6,
        )


@pytest.mark.asyncio
@patch("app.services.fmea_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.fmea_service.enqueue_embedding", new_callable=AsyncMock)
async def test_fmea_no_version_bump_when_no_actual_change(mock_embed, mock_validate):
    """No real change does not increment lock_version."""
    from app.services.fmea_service import update_fmea

    db = _create_mock_db()
    db.execute.return_value = _mock_for_update_result(lock_version=5)

    fmea = MagicMock()
    fmea.fmea_id = FMEA_ID
    fmea.lock_version = 5
    fmea.title = "Original Title"
    fmea.graph_data = {"nodes": [], "edges": []}
    fmea.product_line_code = "DC-DC-100"

    await update_fmea(
        db, fmea, title="Original Title", graph_data=None,
        user_id=USER_ID, lock_version=5,
    )

    assert fmea.lock_version == 5
    # commit is still called because updated_by is set, but lock_version doesn't bump


@pytest.mark.asyncio
@patch("app.services.fmea_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.fmea_service.enqueue_embedding", new_callable=AsyncMock)
async def test_fmea_version_bumps_on_actual_change(mock_embed, mock_validate):
    """A real change increments lock_version."""
    from app.services.fmea_service import update_fmea

    db = _create_mock_db()
    db.execute.return_value = _mock_for_update_result(lock_version=5)

    fmea = MagicMock()
    fmea.fmea_id = FMEA_ID
    fmea.lock_version = 5
    fmea.title = "Original Title"
    fmea.graph_data = {"nodes": [], "edges": []}
    fmea.product_line_code = "DC-DC-100"

    await update_fmea(
        db, fmea, title="Changed Title", graph_data=None,
        user_id=USER_ID, lock_version=5,
    )

    assert fmea.lock_version == 6
    db.commit.assert_called_once()


# ─── Control Plan optimistic locking tests ───

CP_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _mock_cp_for_update_result(lock_version: int):
    """Build the mock result of a ControlPlan SELECT ... FOR UPDATE query."""
    fresh = MagicMock()
    fresh.lock_version = lock_version
    fresh.title = "Original Title"
    fresh.cp_id = CP_ID
    fresh.status = "draft"
    fresh.product_line_code = "DC-DC-100"
    mock_result = MagicMock()
    mock_result.scalar_one.return_value = fresh
    return mock_result


def _mock_cp_items_result(items: list):
    """Build the mock result of a ControlPlanItem query."""
    mock_result = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = items
    mock_result.scalars.return_value = mock_scalars
    return mock_result


@pytest.mark.asyncio
@patch("app.services.control_plan_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.control_plan_service.create_audit_log", new_callable=AsyncMock)
async def test_cp_lock_version_mismatch(mock_audit, mock_validate):
    """Control Plan: mismatching lock_version raises."""
    from app.services.control_plan_service import update_control_plan
    from app.schemas.control_plan import ControlPlanUpdate

    db = _create_mock_db()
    db.execute.return_value = _mock_cp_for_update_result(lock_version=6)

    cp = MagicMock()
    cp.cp_id = CP_ID
    cp.status = "draft"
    cp.lock_version = 5
    cp.title = "Original Title"
    cp.product_line_code = "DC-DC-100"

    data = ControlPlanUpdate(title="New Title", lock_version=5)

    with pytest.raises(ValueError, match="lock_version_mismatch"):
        await update_control_plan(db, cp, data, USER_ID)


@pytest.mark.asyncio
@patch("app.services.control_plan_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.control_plan_service.create_audit_log", new_callable=AsyncMock)
async def test_cp_force_save_changed_again(mock_audit, mock_validate):
    """Control Plan: force save the database version changed again during force save, raises."""
    from app.services.control_plan_service import update_control_plan
    from app.schemas.control_plan import ControlPlanUpdate

    db = _create_mock_db()
    db.execute.return_value = _mock_cp_for_update_result(lock_version=7)

    cp = MagicMock()
    cp.cp_id = CP_ID
    cp.status = "draft"
    cp.lock_version = 5
    cp.title = "Original Title"
    cp.product_line_code = "DC-DC-100"

    data = ControlPlanUpdate(title="New Title", confirmed_latest_lock_version=6)

    with pytest.raises(ValueError, match="lock_version_changed_again"):
        await update_control_plan(db, cp, data, USER_ID)


@pytest.mark.asyncio
@patch("app.services.control_plan_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.control_plan_service.create_audit_log", new_callable=AsyncMock)
async def test_cp_no_version_bump_when_no_actual_change(mock_audit, mock_validate):
    """Control Plan: no real change does not increment lock_version."""
    from app.services.control_plan_service import update_control_plan
    from app.schemas.control_plan import ControlPlanUpdate

    db = _create_mock_db()
    # Two executes: FOR UPDATE + items query
    db.execute.side_effect = [
        _mock_cp_for_update_result(lock_version=5),
        _mock_cp_items_result([]),
    ]

    cp = MagicMock()
    cp.cp_id = CP_ID
    cp.status = "draft"
    cp.lock_version = 5
    cp.title = "Original Title"
    cp.product_line_code = "DC-DC-100"

    data = ControlPlanUpdate(title="Original Title", items=[])

    await update_control_plan(db, cp, data, USER_ID)

    assert cp.lock_version == 5


@pytest.mark.asyncio
@patch("app.services.control_plan_service.validate_product_line", new_callable=AsyncMock)
@patch("app.services.control_plan_service.create_audit_log", new_callable=AsyncMock)
async def test_cp_version_bumps_on_actual_change(mock_audit, mock_validate):
    """Control Plan: a real change increments lock_version."""
    from app.services.control_plan_service import update_control_plan
    from app.schemas.control_plan import ControlPlanUpdate

    db = _create_mock_db()
    db.execute.side_effect = [
        _mock_cp_for_update_result(lock_version=5),
        _mock_cp_items_result([]),
    ]

    cp = MagicMock()
    cp.cp_id = CP_ID
    cp.status = "draft"
    cp.lock_version = 5
    cp.title = "Original Title"
    cp.product_line_code = "DC-DC-100"

    data = ControlPlanUpdate(title="Changed Title")

    await update_control_plan(db, cp, data, USER_ID)

    assert cp.lock_version == 6
    db.commit.assert_called_once()
