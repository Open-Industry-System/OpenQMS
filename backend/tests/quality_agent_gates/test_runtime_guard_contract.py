"""Agent product policy gates used by the regular backend regression suite."""

from dataclasses import replace

import pytest
from sqlalchemy import delete, func, select, update

from app.core.permissions import Module, PermissionLevel
from app.models.agent_plugin import AgentPluginGrant
from app.models.agent_runtime_event import AgentProjectionReceipt
from app.models.agent_task import AgentTaskGrant
from app.models.capa import CAPAEightD
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.services.agent.permissions.delivery import DeliveryAttempt, can_deliver
from app.services.agent.permissions.review import route_review
from app.services.agent.permissions.types import ApprovalFloor
from tests.services.agent_runtime.conftest import committed_runtime  # noqa: F401
from tests.services.agent_runtime.test_readonly_delivery import context
from tests.services.agent_runtime.test_readonly_delivery import context_delivery as _context_delivery
from tests.services.agent_runtime.test_runtime_access import direct_caps, ready_owned  # noqa: F401
from tests.services.agent_runtime.test_runtime_messages import delivery  # noqa: F401

context_delivery = _context_delivery


@pytest.mark.requires_db
@pytest.mark.parametrize("withdrawn", ["module", "product_line", "plugin", "task"])
async def test_ag_10_each_current_grant_is_required_at_runtime(context_delivery, withdrawn):
    case = context_delivery
    async with case.factory(binding=case.binding) as db:
        await db.execute(update(RoleDefinition).where(RoleDefinition.id == case.role_id)
                         .values(bypass_row_level_security=False))
        await db.execute(update(RolePermission).where(RolePermission.role_id == case.role_id,
                         RolePermission.module == Module.CAPA).values(permission_level=PermissionLevel.EDIT))
        line = await db.scalar(select(CAPAEightD.product_line_code).where(CAPAEightD.report_id == case.report_id))
        await db.execute(delete(UserProductLine).where(UserProductLine.user_id == case.user_id))
        db.add(UserProductLine(user_id=case.user_id, product_line_code=line))
        await db.commit()

    receipt = await context(case)
    assert receipt["product_line_code"] == line
    assert receipt["report_id"] == str(case.report_id)
    removals = {
        "module": update(RolePermission).where(RolePermission.role_id == case.role_id,
                  RolePermission.module == Module.CAPA).values(permission_level=PermissionLevel.NONE),
        "product_line": delete(UserProductLine).where(UserProductLine.user_id == case.user_id),
        "plugin": update(AgentPluginGrant).where(AgentPluginGrant.installation_id == case.plugin_id)
                  .values(enabled=False),
        "task": delete(AgentTaskGrant).where(AgentTaskGrant.task_id == case.task_id),
    }
    async with case.factory(binding=case.binding) as db:
        await db.execute(removals[withdrawn])
        await db.commit()
    with pytest.raises(PermissionError):
        await context(case)
    async with case.factory(binding=case.binding) as db:
        assert await db.scalar(select(func.count()).select_from(AgentProjectionReceipt)
                               .where(AgentProjectionReceipt.task_id == case.task_id)) == 1


@pytest.mark.parametrize(("target_kind", "projection"), [("plugin", "raw"), ("model", "masked")])
def test_ag_12_platform_view_or_other_target_policy_does_not_grant_egress(target_kind, projection):
    attempt = DeliveryAttempt(
        sensitivity="restricted", projection=projection, target_id="trusted-sample",
        target_kind=target_kind, allowed=frozenset({("restricted", projection, target_kind, "trusted-sample")}),
        controlled_egress=True,
    )
    assert can_deliver(attempt)
    assert not can_deliver(replace(attempt, controlled_egress=False))
    assert not can_deliver(replace(attempt, target_id="another-target"))
    assert not can_deliver(replace(attempt, projection="masked" if projection == "raw" else "raw"))
    assert not can_deliver(replace(attempt, allowed=frozenset({("restricted", projection, "platform", "trusted-sample")})))
    assert not can_deliver(replace(attempt, allowed=frozenset()))
    for field, value in (("sensitivity", "unknown"), ("projection", "other"), ("target_kind", "other")):
        changed = replace(attempt, **{field: value})
        rule = (changed.sensitivity, changed.projection, changed.target_kind, changed.target_id)
        assert not can_deliver(replace(changed, allowed=frozenset({rule})))
    alternate_target = "model" if target_kind == "plugin" else "plugin"
    assert not can_deliver(replace(attempt, target_kind=alternate_target))


def test_ag13_review_routing_keeps_platform_and_module_requirements():
    # The existing kernel can enforce the route before a classifier is wired.
    assert route_review(ApprovalFloor.DIRECT, ApprovalFloor.MODEL_REVIEW) == ApprovalFloor.MODEL_REVIEW
    assert route_review(ApprovalFloor.MODEL_REVIEW, ApprovalFloor.HUMAN) == ApprovalFloor.HUMAN
    assert route_review(ApprovalFloor.DENY, ApprovalFloor.MODEL_REVIEW) == ApprovalFloor.DENY
    for module_floor in (ApprovalFloor.HUMAN, ApprovalFloor.DENY, ApprovalFloor.MODEL_REVIEW):
        assert route_review(module_floor, ApprovalFloor.DIRECT) == module_floor


@pytest.mark.requires_db
async def test_ag_11_delivery_and_terminal_writes_serialize_with_revocation(context_delivery, monkeypatch):
    """Exercise real PG row conflicts after the final check, including idempotent replies."""
    from sqlalchemy.dialects.postgresql import insert
    from sqlalchemy.exc import DBAPIError

    from app.models.factory import UserFactory
    from app.models.user import User
    from app.services.agent_runtime import readonly_delivery, runtime_access, runtime_messages, task_controls
    from tests.services.agent_runtime.test_readonly_outputs import event_body, result_body
    from tests.services.agent_runtime.test_runtime_messages import append

    case = context_delivery
    async with case.factory(binding=case.binding) as setup:
        await setup.execute(insert(UserFactory).values(
            user_id=case.user_id, factory_id=case.factory_id).on_conflict_do_nothing())
        await setup.execute(insert(UserProductLine).values(
            user_id=case.user_id, product_line_code="DC-DC-100").on_conflict_do_nothing())
        await setup.commit()
    await append(case, "private instructions")
    receipt = (await context(case))["receipt_id"]
    permissions = select(RolePermission.id).where(
        RolePermission.role_id == case.role_id, RolePermission.module == Module.CAPA)
    async with case.factory(binding=case.binding) as db, case.factory(binding=case.binding) as other:
        identity = await runtime_access.verify_runtime_identity(db, case.token, case.binding)

        async def blocked(query):
            with pytest.raises(DBAPIError) as conflict:
                await other.execute(query.with_for_update(nowait=True))
            assert conflict.value.orig.sqlstate == "55P03"
            await other.rollback()

        commits = 0
        original = db.commit

        async def check_commit():
            nonlocal commits
            await blocked(permissions)
            if not commits:
                await blocked(select(User.user_id).where(User.user_id == case.user_id))
                await blocked(select(RoleDefinition.id).where(RoleDefinition.id == case.role_id))
                await blocked(select(UserFactory.id).where(UserFactory.user_id == case.user_id))
                await blocked(select(UserProductLine.id).where(UserProductLine.user_id == case.user_id))
                await blocked(select(AgentPluginGrant.grant_id).where(
                    AgentPluginGrant.installation_id == case.plugin_id))
                await blocked(select(AgentTaskGrant.grant_id).where(AgentTaskGrant.task_id == case.task_id))
            await original()
            commits += 1

        monkeypatch.setattr(db, "commit", check_commit)
        batch = await runtime_messages.claim_messages(db, identity)
        await runtime_messages.ack_messages(db, identity, batch.batch_id, 1)
        page = await runtime_messages.get_message_history(db, identity)
        assert page.messages[0].content == "private instructions"
        await blocked(permissions)
        await original()
        for operation, body in ((readonly_delivery.save_result, result_body([receipt])),
                                (readonly_delivery.record_event, event_body([receipt]))):
            saved = await operation(db, identity, body)
            assert await operation(db, identity, body) == saved
        await task_controls.finish_run(db, identity, "completed")
        assert commits == 7
        # The competing writer can proceed once the terminal transaction ends.
        assert await other.scalar(permissions.with_for_update(nowait=True))


@pytest.mark.requires_db
async def test_ag_11_inflight_revocation_denies_message_claim_without_side_effect(context_delivery):
    from asyncio import timeout

    from app.services.agent_runtime import runtime_access, runtime_messages
    from tests.services.agent_runtime.test_runtime_messages import append, snapshot

    case = context_delivery
    await append(case, "not released")
    before = await snapshot(case)
    async with case.factory(binding=case.binding) as db, case.factory(binding=case.binding) as other:
        identity = await runtime_access.verify_runtime_identity(db, case.token, case.binding)
        await other.execute(update(RolePermission).where(
            RolePermission.role_id == case.role_id, RolePermission.module == Module.CAPA
        ).values(permission_level=PermissionLevel.NONE))
        async with timeout(5):
            with pytest.raises(PermissionError):
                await runtime_messages.claim_messages(db, identity)
        await db.commit()
    assert await snapshot(case) == before


@pytest.mark.requires_db
@pytest.mark.parametrize("revoke", [False, True])
async def test_ag_11_history_waits_for_installation_then_rechecks_grant(context_delivery, revoke):
    """A concurrent change must finish before history can leave the service."""
    import asyncio
    from sqlalchemy import text

    from app.models.agent_plugin import AgentPluginInstallation
    from app.services.agent_runtime import runtime_access, runtime_messages
    from tests.services.agent_runtime.test_runtime_messages import ack, append, claim

    case = context_delivery
    await append(case, "private instructions")
    batch = await claim(case)
    await ack(case, batch.batch_id, 1)
    async with case.factory(binding=case.binding) as db, case.factory(binding=case.binding) as writer:
        identity = await runtime_access.verify_runtime_identity(db, case.token, case.binding)
        reader_pid = await db.scalar(text("SELECT pg_backend_pid()"))
        await writer.execute(select(AgentPluginInstallation.installation_id).where(
            AgentPluginInstallation.installation_id == case.plugin_id).with_for_update())
        history = asyncio.create_task(runtime_messages.get_message_history(db, identity))
        try:
            async with asyncio.timeout(10):
                while not await writer.scalar(text(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": reader_pid}):
                    assert not history.done()
                    await asyncio.sleep(0.02)
                if revoke:
                    await writer.execute(delete(AgentTaskGrant).where(AgentTaskGrant.task_id == case.task_id))
                await writer.commit()
                if revoke:
                    with pytest.raises(PermissionError):
                        await history
                else:
                    assert (await history).messages[0].content == "private instructions"
        finally:
            history.cancel()
            await asyncio.gather(history, return_exceptions=True)
