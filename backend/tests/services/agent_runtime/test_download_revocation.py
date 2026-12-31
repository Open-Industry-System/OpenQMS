"""A verified descriptor is not continuing permission to send employee data."""
from types import SimpleNamespace

import pytest
from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from app import database
from app.api.agent_task_attachments import _AuthorizedDownload
from app.main import app
from app.models.agent_task import AgentTask
from app.models.role import RolePermission
from app.services.agent_runtime import task_attachments
from tests.services.agent_runtime.test_task_attachments import attachment_settings, prepare_clean_download
from tests.services.agent_runtime.test_task_controls import scope

pytestmark = [pytest.mark.requires_db, pytest.mark.asyncio]


async def test_acl_fenced_during_download_audit_and_every_chunk(committed_runtime, attachment_settings, monkeypatch):
    case = committed_runtime
    monkeypatch.setattr(database, "tenant_async_session", case.factory)
    request = Request({"type": "http", "app": app})
    request.state.tenant_binding = case.binding
    request.state.tenant = SimpleNamespace(
        id=case.binding.tenant_id, schema_name=case.binding.schema_name, generation=case.binding.generation)
    permission = select(RolePermission.id).where(
        RolePermission.role_id == case.role_id, RolePermission.module == "capa")

    async def assert_locked():
        async with case.factory(binding=case.binding) as rival:
            with pytest.raises(DBAPIError) as conflict:
                await rival.execute(permission.with_for_update(nowait=True))
            assert conflict.value.orig.sqlstate == "55P03"

    async with case.factory(binding=case.binding) as db:
        actor = await scope(db, case)
        task = await db.get(AgentTask, case.task_id)
        attachment = await prepare_clean_download(SimpleNamespace(
            db=db, task_id=case.task_id, factory_id=task.factory_id, scope=actor), task_attachments)
        commit = db.commit

        async def checked_commit():
            await assert_locked()
            await commit()

        monkeypatch.setattr(db, "commit", checked_commit)
        handle = await task_attachments.open_download(db, actor, case.task_id, attachment.attachment_id)

    response = _AuthorizedDownload(handle, request, actor)
    received = []

    async def send(message):
        if message.get("body"):
            await assert_locked()
            received.append(message["body"])

    async def revoked_between_reads():
        yield handle.stream.read(2)
        async with case.factory(binding=case.binding) as rival:
            await rival.execute(update(RolePermission).where(
                RolePermission.role_id == case.role_id, RolePermission.module == "capa"
            ).values(permission_level=0))
            await rival.commit()
        yield handle.stream.read()

    response.body_iterator = revoked_between_reads()
    with pytest.raises(PermissionError):
        await response.stream_response(send)
    assert received == [b"cl"]
    assert handle.stream.closed
    assert response.headers["content-length"] == "5"
