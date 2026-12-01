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
