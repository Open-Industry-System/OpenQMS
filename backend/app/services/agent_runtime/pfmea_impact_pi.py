"""Run an assessment in Pi with source reauthorization on the server."""
from datetime import UTC, datetime
from uuid import UUID

from app.schemas.pfmea_impact_runtime import Result
from app.services.agent.delivery import task_delivery
from app.services.agent.pi_agent import run_agent
from app.services.agent_runtime import pfmea_impact_inference as inference
from app.services.agent_runtime import pfmea_impact_projections as projection
from app.services.agent_runtime.pfmea_impact_fence import authorize_runtime_publication
from app.services.agent_runtime.pfmea_impact_release import ProjectionBudgetExceeded
from app.services.agent_runtime.pfmea_impact_results import PublicationScope, publish_pfmea_impact_result
from app.services.agent_runtime.pfmea_impact_runtime import lock_runtime
from app.services.fmea_impact_projection import IncompleteImpactScope


async def _read_projection(db, current, action):
    try:
        if action["kind"] == "search":
            await projection.search_projection(db, current, term=action["term"], cursor=action["cursor"])
            return
        page = await projection.page_projection(db, current, scope_ref=action["scope_ref"], cursor=action["cursor"])
    except (IncompleteImpactScope, ProjectionBudgetExceeded) as exc:
        reason = "scope_incomplete" if isinstance(exc, IncompleteImpactScope) else "budget_exhausted"
        await projection.query_gap(db, current, reason, scope_ref=action.get("scope_ref"))
        return

    # Only the trusted side consumes projection bytes. Recheck live grants
    # before acknowledging a page and counting it toward coverage.
    return page


async def run_assessment(db, token, tenant, expiry):
    saved = False

    async def recheck():
        return await lock_runtime(db, token, tenant)

    async def infer(turn):
        if turn == 0:
            return [{"name": "read_material"}]
        if saved:
            return task_delivery(None, saved=True)
        _, action = await inference.infer_action(db, await recheck(), recheck)
        await db.commit()
        if action["kind"] == "fail":
            return task_delivery(
                '{"kind":"no_result","message":"本次未生成可审阅的影响建议，请核对证据后重试。"}', saved=False,
            )
        return [{"name": action["kind"], "action": action}]

    async def execute(call):
        nonlocal saved
        current = await recheck()
        name = call["name"]
        if name == "read_material":
            await projection.material_projection(db, current)
        elif name == "complete":
            scope = PublicationScope(current.task.task_id, current.run.run_id, current.run.installation_id,
                                     current.epoch, current.binding_digest)
            args = {key: value for key, value in call["action"].items() if key != "kind"}
            args["operation_key"] = f"pfmea-impact:{scope.run_id}:{scope.lease_epoch}"

            async def authorize(session, context):
                return await authorize_runtime_publication(session, context, current=await recheck())

            await publish_pfmea_impact_result(db, scope, Result.model_validate(args).submission(), authorize=authorize)
            await db.commit()
            saved = True
        else:
            page = await _read_projection(db, current, call["action"])
            if page is not None:
                # The provider can only see data from confirmed pages.
                await projection.confirm_projection(db, await recheck(), release_id=UUID(page["receipt_id"]),
                    page_key=page["page_key"], payload_digest=page["payload_digest"], token=page["confirmation_token"])
        return False

    return await run_agent(
        ["read_material", "search", "page", "complete"], infer, execute,
        max_turns=inference.MAX_TURNS + 2, timeout=min(120, (expiry - datetime.now(UTC)).total_seconds()),
    )
