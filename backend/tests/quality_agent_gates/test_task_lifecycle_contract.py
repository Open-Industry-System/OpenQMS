"""Product gates for a live read-only quality Agent task and its handoffs.

Run against isolated PostgreSQL. The existing delivery fixture registers a
synthetic trusted plugin and grants the internal D4 projection for this test.
Employee requests and plugin operations go through the real ASGI routes.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, select, update

from app import database
from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.agent_plugin import AgentPluginInstallation
from app.models.agent_task import AgentRun, AgentTask, AgentTaskGrant, AgentTaskMessage
from app.models.capa import CAPAEightD
from app.models.factory import UserFactory
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from app.services import permission_service
from app.services.agent_runtime.run_dispatch import claim_run
from tests.services.agent_runtime.conftest import committed_runtime  # noqa: F401
from tests.services.agent_runtime.test_readonly_delivery import context_delivery  # noqa: F401
from tests.services.agent_runtime.test_runtime_access import direct_caps, ready_owned  # noqa: F401
from tests.services.agent_runtime.test_runtime_messages import delivery  # noqa: F401
from tests.session_tokens import employee_token, seed_employee_session

pytestmark = pytest.mark.requires_db

TASKS = "/api/agent/tasks"
RUNTIME = "/api/agent/runtime"
PLUGINS = "/api/admin/agent-plugins"
SUMMARY = "capa.d4.summary.masked.v1"


def response_data(response: Response, status: int = 200):
    assert response.status_code == status, f"HTTP {response.status_code}: {response.text}"
    return response.json()


@dataclass
class AgentTaskCase:
    owned: SimpleNamespace
    api: AsyncClient

    @property
    def path(self):
        return f"{TASKS}/{self.owned.task_id}"

    def employee(self, user_id: UUID | None = None):
        token = employee_token({
            "sub": str(user_id or self.owned.user_id),
            "tenant_id": str(self.owned.binding.tenant_id),
        })
        return {"Authorization": f"Bearer {token}"}

    async def run(self, method, path, *, token=None, **kwargs):
        return await self.api.request(
            method, RUNTIME + path, headers={"Authorization": "Bearer " + (token or self.owned.token)}, **kwargs,
        )

    async def instruction(self, content, key):
        return await self.api.post(
            self.path + "/messages", headers=self.employee(), json={"content": content, "idempotency_key": key},
        )

    async def control(self, action, epoch, **kwargs):
        request = {
            "action": action, "run_id": str(self.owned.run_id), "expected_epoch": epoch,
            "idempotency_key": f"gate-{action}", **kwargs,
        }
        return response_data(await self.api.post(self.path + "/control", headers=self.employee(), json=request))

    async def checkpoint(self):
        response_data(await self.instruction("核对 L1120 检验记录", "checkpoint-instruction"), 202)
        batch = response_data(await self.run("POST", "/messages/claim", json={"limit": 1}))
        response_data(await self.run("POST", "/messages/ack", json={
            "batch_id": batch["batch_id"], "through_sequence": 1,
        }))
        receipt = response_data(await self.run("GET", "/capa/context"))["receipt_id"]
        return response_data(await self.run(
            "POST", "/checkpoints", json={"idempotency_key": "gate-checkpoint", "receipt_ids": [receipt]},
        ))


@pytest_asyncio.fixture
async def agent_task_case(context_delivery, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "AGENT_TASK_RUNTIME_ENABLED", True)
    monkeypatch.setattr(database, "tenant_async_session", context_delivery.factory)
    assert not app.dependency_overrides
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://quality-agent-test") as api:
        yield AgentTaskCase(context_delivery, api)


async def add_employee(case, role_key):
    owned = case.owned
    async with owned.factory(binding=owned.binding) as db:
        source = await db.get(CAPAEightD, owned.report_id)
        role = await db.scalar(select(RoleDefinition).where(RoleDefinition.role_key == role_key))
        assert role is not None
        employee = User(
            username=f"gate-{role_key}", email=f"{role_key}@example.test", display_name=role_key,
            role_id=role.id, legacy_role=role_key, password_hash="fixture",
            factory_id=source.factory_id,
        )
        db.add(employee)
        await db.flush()
        await seed_employee_session(db, employee)
        db.add_all([
            UserFactory(user_id=employee.user_id, factory_id=source.factory_id),
            UserProductLine(user_id=employee.user_id, product_line_code=source.product_line_code),
        ])
        await db.commit()
        return employee.user_id


def create_fields(owned, *, request_key, installation_id=None):
    return {
        "report_id": str(owned.report_id), "installation_id": str(installation_id or owned.plugin_id),
        "request_key": request_key, "initial_text": "调查 L1120 装配泄漏",
    }


async def test_ag_02_engineer_can_start_but_viewer_has_no_task_creation_right(agent_task_case):
    case = agent_task_case
    engineer = await add_employee(case, "field_qe")
    viewer = await add_employee(case, "viewer")
    fields = create_fields(case.owned, request_key="quality-role-engineer")
    task = response_data(await case.api.post(TASKS, headers=case.employee(engineer), json=fields), 201)
    assert task["target_capa_id"] == str(case.owned.report_id)
    task_path = f"{TASKS}/{task['task_id']}"
    assert response_data(await case.api.get(task_path, headers=case.employee(engineer))) == task
    assert (await case.api.get(task_path, headers=case.employee(viewer))).status_code in {403, 404}
    assert (await case.api.post(
        task_path + "/messages", headers=case.employee(viewer),
        json={"content": "补充检验记录", "idempotency_key": "read-only-viewer"},
    )).status_code in {403, 404}
    blocked = await case.api.post(
        TASKS, headers=case.employee(viewer), json=fields | {"request_key": "quality-role-viewer"},
    )
    assert blocked.status_code in {403, 404}, "Viewer 尚未获得发起 Agent 调查的角色权限"


@pytest.mark.parametrize("role", ["manager", "admin"])
async def test_ag_02_management_role_requires_separate_task_start_permission(agent_task_case, role):
    case = agent_task_case
    user = (await add_employee(case, "manager")) if role == "manager" else case.owned.user_id
    response = await case.api.post(
        TASKS, headers=case.employee(user), json=create_fields(case.owned, request_key=f"role-{role}"),
    )
    assert response.status_code in {403, 404}, f"{role} 的管理或审批职责不包含发起 Agent 任务"


@pytest.mark.parametrize("role", ["manager", "admin"])
async def test_ag_02_admin_can_grant_only_task_start_and_revoke_new_requests(agent_task_case, role):
    case = agent_task_case
    actor = await add_employee(case, role) if role == "manager" else case.owned.user_id
    role_url = f"/api/admin/roles/{role}/permissions"
    fields = create_fields(case.owned, request_key="explicit-task-start")
    async with case.owned.factory(binding=case.owned.binding) as db:
        employee = await db.get(User, actor)
        with pytest.raises(PermissionError, match="委派管理员不能修改"):
            await permission_service.update_role_permissions(
                db, role, [{"module": Module.AGENT_TASK, "level": PermissionLevel.CREATE}],
                acting_role_id=employee.role_id, scoped_manager=True,
            )
    if role == "admin":
        assert (await case.api.put(role_url, headers=case.employee(), json={
            "permissions": [{"module": "capa", "level": 0}],
        })).status_code == 400
    response_data(await case.api.put(role_url, headers=case.employee(), json={
        "permissions": [{"module": "agent_task", "level": 2}],
    }))
    new_task = response_data(await case.api.post(TASKS, headers=case.employee(actor), json=fields), 201)
    assert new_task["target_capa_id"] == fields["report_id"]

    response_data(await case.api.put(role_url, headers=case.employee(), json={
        "permissions": [{"module": "agent_task", "level": 0}],
    }))
    assert (await case.api.post(TASKS, headers=case.employee(actor), json=fields)).status_code == 403
    current = response_data(await case.api.get(f"{TASKS}/{new_task['task_id']}", headers=case.employee(actor)))
    assert current == new_task


async def test_ag_02_task_activity_exposes_an_explicit_share_scope_to_owner(agent_task_case):
    case = agent_task_case
    activity = response_data(await case.api.get(case.path + "/activity", headers=case.employee()))
    assert activity["task_id"] == str(case.owned.task_id)
    assert activity["visibility"] == "private"
    receipt = response_data(await case.run("GET", "/capa/context"))
    saved = response_data(await case.run("POST", "/results", json={
        "idempotency_key": "visible-result", "receipt_ids": [receipt["receipt_id"]],
        "payload": {"support": ["授权来源可见"]},
    }))
    viewer = await add_employee(case, "viewer")
    other = await add_employee(case, "field_qe")
    endpoint = case.path + f"/results/{saved['result_id']}/shares"
    grant = response_data(await case.api.post(endpoint, headers=case.employee(),
        json={"recipient_id": str(viewer)}), 201)
    link = f"{TASKS}/shared-results/{grant['share_id']}"
    assert response_data(await case.api.get(link, headers=case.employee(viewer))) == saved
    assert (await case.api.get(case.path + "/activity", headers=case.employee(viewer))).status_code == 404
    assert (await case.api.get(link, headers=case.employee(other))).status_code == 404
    assert response_data(await case.api.get(case.path + "/activity", headers=case.employee()))["visibility"] == "shared"
    async with case.owned.factory(binding=case.owned.binding) as db:
        await db.execute(delete(UserProductLine).where(UserProductLine.user_id == viewer))
        await db.commit()
    assert (await case.api.get(link, headers=case.employee(viewer))).status_code == 404
    assert (await case.api.delete(f"{endpoint}/{grant['share_id']}", headers=case.employee())).status_code == 204
    assert response_data(await case.api.get(case.path + "/activity", headers=case.employee()))["visibility"] == "private"


async def test_ag_05_catalog_requires_current_task_authority_and_delivery(agent_task_case):
    case = agent_task_case
    owned = case.owned
    endpoint = case.path + "/capabilities"
    other = await add_employee(case, "field_qe")
    assert (await case.api.get(endpoint, headers=case.employee(other))).status_code in {403, 404}
    async with owned.factory(binding=owned.binding) as db:
        source = await db.get(CAPAEightD, owned.report_id)
        expected = [{
            "id": SUMMARY, "module": "capa", "kind": "context", "required_permission": "VIEW",
            "projection": "masked", "approval_floor": "DIRECT", "report_id": str(source.report_id),
            "factory_id": str(source.factory_id), "product_line_code": source.product_line_code,
        }]
    assert response_data(await case.api.get(endpoint, headers=case.employee())) == {"items": expected}
    async with owned.factory(binding=owned.binding) as db:
        installation = await db.get(AgentPluginInstallation, owned.plugin_id)
        installation.enabled = False
        await db.commit()
    assert response_data(await case.api.get(endpoint, headers=case.employee())) == {"items": []}


async def test_ag_03_opening_a_different_report_does_not_change_task_or_followups(agent_task_case):
    case = agent_task_case
    owned = case.owned
    async with owned.factory(binding=owned.binding) as db:
        initial = await db.get(CAPAEightD, owned.report_id)
        different = CAPAEightD(
            document_no="8D-AG-CONTEXT-OTHER", title="第二个调查对象",
            factory_id=initial.factory_id, product_line_code=initial.product_line_code,
            created_by=owned.user_id,
        )
        db.add(different)
        await db.commit()
        different_id = different.report_id
    # The same employee is free to open the second report's own Agent choices.
    response_data(await case.api.get(TASKS + "/installations", headers=case.employee(),
                                    params={"report_id": str(different_id)}))
    task = response_data(await case.api.get(case.path, headers=case.employee()))
    assert task["target_capa_id"] == str(owned.report_id)
    accepted = response_data(await case.instruction("核对当前调查的 PFMEA 版本", "stay-with-target"), 202)
    packet = response_data(await case.run("GET", "/capa/context"))
    assert packet["report_id"] == str(owned.report_id)
    async with owned.factory(binding=owned.binding) as db:
        message = await db.get(AgentTaskMessage, UUID(accepted["message_id"]))
        assert message.task_id == owned.task_id
        assert (await db.get(AgentTask, owned.task_id)).target_capa_id == owned.report_id


async def test_ag_04_followup_order_reconnect_and_visible_delivery_states(agent_task_case):
    case = agent_task_case
    first = response_data(await case.instruction("查 L1120 来料异常", "investigation"), 202)
    running = response_data(await case.run("POST", "/messages/claim", json={"limit": 1}))
    assert [item["message_id"] for item in running["messages"]] == [first["message_id"]]

    followups = [("查生产时有效的图纸", "revision"), ("核对工装压伤线索", "fixture")]
    later = [response_data(await case.instruction(content, key), 202) for content, key in followups]
    for (content, key), previous in zip(followups, later, strict=True):
        replay = response_data(await case.instruction(content, key), 202)
        assert replay == previous
    queued = response_data(await case.api.get(case.path + "/activity", headers=case.employee()))["items"]
    queue_rows = [item["data"] for item in queued if item["kind"] == "message"]
    assert [item["state"] for item in sorted(queue_rows, key=lambda item: item["sequence"])] == [
        "claimed", "queued", "queued",
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://quality-agent-test") as reconnected:
        runtime_headers = {"Authorization": "Bearer " + case.owned.token}
        retry = await reconnected.post(RUNTIME + "/messages/claim", headers=runtime_headers, json={"limit": 20})
        assert response_data(retry) == running
        response_data(await reconnected.post(RUNTIME + "/messages/ack", headers=runtime_headers, json={
            "batch_id": running["batch_id"], "through_sequence": first["sequence"],
        }))
        tail = response_data(await reconnected.post(
            RUNTIME + "/messages/claim", headers=runtime_headers, json={"limit": 20},
        ))
        assert [item["message_id"] for item in tail["messages"]] == [item["message_id"] for item in later]
        response_data(await reconnected.post(RUNTIME + "/messages/ack", headers=runtime_headers, json={
            "batch_id": tail["batch_id"], "through_sequence": later[-1]["sequence"],
        }))
    received = response_data(await case.api.get(case.path + "/activity", headers=case.employee()))["items"]
    rows = [item["data"] for item in received if item["kind"] == "message"]
    assert {item["message_id"]: item["state"] for item in rows} == {
        item["message_id"]: "received" for item in [first, *later]
    }


@pytest.mark.parametrize("restriction", ["product_line", "employee", "permission", "plugin", "task_grant", "lease"])
async def test_ag_11_live_runtime_and_owner_views_recheck_current_grants(agent_task_case, restriction):
    case = agent_task_case
    owned = case.owned
    if restriction == "product_line":
        async with owned.factory(binding=owned.binding) as db:
            capa = await db.get(CAPAEightD, owned.report_id)
            role = await db.get(RoleDefinition, owned.role_id)
            role.bypass_row_level_security = False
            assert await db.scalar(select(UserProductLine).where(
                UserProductLine.user_id == owned.user_id, UserProductLine.product_line_code == capa.product_line_code,
            ))
            await db.commit()
    assert response_data(await case.run("GET", "/capabilities"))["capabilities"]
    assert response_data(await case.api.get(case.path, headers=case.employee()))["task_id"] == str(owned.task_id)
    async with owned.factory(binding=owned.binding) as db:
        restriction_query = {
            "product_line": delete(UserProductLine).where(UserProductLine.user_id == owned.user_id),
            "employee": update(User).where(User.user_id == owned.user_id).values(is_active=False),
            "permission": update(RolePermission).where(
                RolePermission.role_id == owned.role_id, RolePermission.module == "capa",
            ).values(permission_level=0),
            "plugin": update(AgentPluginInstallation).where(
                AgentPluginInstallation.installation_id == owned.plugin_id,
            ).values(enabled=False),
            "task_grant": update(AgentTaskGrant).where(AgentTaskGrant.task_id == owned.task_id).values(
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            ),
            "lease": update(AgentRun).where(AgentRun.run_id == owned.run_id).values(
                lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
            ),
        }[restriction]
        await db.execute(restriction_query)
        await db.commit()
    assert (await case.run("GET", "/capa/context")).status_code in {401, 403, 404}
    if restriction in {"product_line", "employee", "permission"}:
        assert (await case.api.get(case.path + "/activity", headers=case.employee())).status_code in {401, 403, 404}
        assert (await case.instruction("补充取证", "revoked-followup")).status_code in {401, 403, 404}


async def test_ag_20_background_runtime_pauses_and_resumes_with_fresh_lease(agent_task_case):
    case = agent_task_case
    owned = case.owned
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://quality-agent-test") as foreground:
        response_data(await foreground.get(case.path, headers=case.employee()))
    receipt = response_data(await case.run("GET", "/capa/context"))["receipt_id"]
    assert UUID(receipt)
    paused = await case.control("pause", 1)
    assert (paused["task_status"], paused["run_status"]) == ("paused", "paused")
    assert (await case.run("GET", "/capa/context")).status_code in {401, 403}
    assert (await case.run("POST", "/messages/claim", json={"limit": 1})).status_code in {401, 403}
    resumed = await case.control("resume", paused["lease_epoch"])
    assert (resumed["run_id"], resumed["run_status"]) == (str(owned.run_id), "pending")
    async with owned.factory(binding=owned.binding) as db:
        claimed = await claim_run(db, owned.binding, owned.plugin_id, owned.secret, "gate-resume")
    assert claimed.run_id == owned.run_id and claimed.lease_epoch > resumed["lease_epoch"]
    assert (await case.run("GET", "/capabilities")).status_code in {401, 403}
    assert response_data(await case.run("GET", "/capabilities", token=claimed.token))["capabilities"]


async def test_ag_22_restart_preserves_human_changes_and_fences_old_run(agent_task_case):
    case = agent_task_case
    owned = case.owned
    checkpoint = await case.checkpoint()
    paused = await case.control("pause", 1)
    async with owned.factory(binding=owned.binding) as db:
        capa = await db.get(CAPAEightD, owned.report_id)
        capa.title = "林艳复核后保留的人工作业"
        capa.severity = "serious"
        await db.commit()
    restarted = await case.control("restart", paused["lease_epoch"], checkpoint_id=checkpoint["checkpoint_id"])
    assert restarted["task_id"] == str(owned.task_id)
    assert restarted["run_id"] != str(owned.run_id)
    assert (await case.run("GET", "/capabilities")).status_code in {401, 403}
    async with owned.factory(binding=owned.binding) as db:
        old_run = await db.get(AgentRun, owned.run_id)
        new_run = await db.get(AgentRun, UUID(restarted["run_id"]))
        capa = await db.get(CAPAEightD, owned.report_id)
        assert old_run.status == "stopped"
        assert new_run.accepted_message_seq == 1
        assert capa.title == "林艳复核后保留的人工作业"
        claimed = await claim_run(db, owned.binding, owned.plugin_id, owned.secret, "gate-restart")
    assert str(claimed.run_id) == restarted["run_id"]
    fresh = response_data(await case.run("GET", "/capa/context", token=claimed.token))
    assert fresh["report_id"] == str(owned.report_id) and fresh["severity"] == "serious"


async def test_ag_22_checkpoint_includes_business_compensation_preview(agent_task_case):
    case = agent_task_case
    checkpoint = await case.checkpoint()
    result = response_data(await case.api.get(
        f"{case.path}/checkpoints/{checkpoint['checkpoint_id']}", headers=case.employee(),
    ))
    assert result["checkpoint_id"] == checkpoint["checkpoint_id"]
    assert result["business_compensation"] == []


async def test_ag_23_old_version_stays_bound_and_disable_stops_its_future_calls(agent_task_case):
    case = agent_task_case
    owned = case.owned
    first = response_data(await case.run("GET", "/capabilities"))
    assert first["capabilities"]
    headers = case.employee()
    current = response_data(await case.api.get(f"{PLUGINS}/{owned.plugin_id}", headers=headers))
    installed = response_data(await case.api.post(PLUGINS, headers=headers, json={
        "plugin_key": current["plugin_key"], "plugin_version": "2.0.0",
        "manifest": {"protocol_versions": ["1"], "required_capabilities": [SUMMARY]},
    }), 201)
    newer = installed["plugin"]["installation_id"]
    response_data(await case.api.patch(f"{PLUGINS}/{newer}", headers=headers, json={"enabled": True}))
    async with owned.factory(binding=owned.binding) as db:
        source = await db.get(CAPAEightD, owned.report_id)
    response_data(await case.api.post(f"{PLUGINS}/{newer}/grants", headers=headers, json={
        "capability_id": SUMMARY, "factory_ids": [str(source.factory_id)],
        "product_line_codes": [source.product_line_code], "object_ids": [str(owned.report_id)], "enabled": True,
    }), 201)
    choices = response_data(await case.api.get(TASKS + "/installations", headers=headers,
                                               params={"report_id": str(owned.report_id)}))
    assert {item["plugin_version"] for item in choices["items"]} == {"1.0.0", "2.0.0"}
    engineer = await add_employee(case, "field_qe")
    next_task = response_data(await case.api.post(TASKS, headers=case.employee(engineer), json=create_fields(
        owned, request_key="choose-v2", installation_id=newer,
    )), 201)
    async with owned.factory(binding=owned.binding) as db:
        assert (await db.get(AgentRun, owned.run_id)).plugin_version == "1.0.0"
        run = await db.scalar(select(AgentRun).where(AgentRun.task_id == UUID(next_task["task_id"])))
        assert run is not None and run.plugin_version == "2.0.0"
    assert response_data(await case.run("GET", "/capabilities")) == first
    response_data(await case.api.patch(f"{PLUGINS}/{owned.plugin_id}", headers=headers, json={"enabled": False}))
    assert (await case.run("GET", "/capa/context")).status_code in {401, 403}
    choices = response_data(await case.api.get(TASKS + "/installations", headers=headers,
                                               params={"report_id": str(owned.report_id)}))
    assert [item["installation_id"] for item in choices["items"]] == [newer]
