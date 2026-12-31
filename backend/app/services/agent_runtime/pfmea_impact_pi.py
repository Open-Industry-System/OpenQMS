"""Run an assessment in Pi with source reauthorization on the server."""
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.schemas.pfmea_impact_runtime import Result
from app.services.agent.delivery import task_delivery
from app.services.agent.pi_agent import run_agent
from app.services.agent_runtime import pfmea_impact_inference as inference
from app.services.agent_runtime import pfmea_impact_projections as projection
from app.services.agent_runtime.pfmea_impact_completion import (
    Analysis,
    Assessment,
    Conclusion,
    NoImpactEvidenceMissing,
)
from app.services.agent_runtime.pfmea_impact_fence import authorize_runtime_publication
from app.services.agent_runtime.pfmea_impact_release import ProjectionBudgetExceeded
from app.services.agent_runtime.pfmea_impact_results import (
    ImpactResultSubmission,
    PublicationScope,
    publish_pfmea_impact_result,
)
from app.services.agent_runtime.pfmea_impact_runtime import lock_runtime
from app.services.fmea_impact_projection import IncompleteImpactScope, initial_search_term


def _record_gaps(submission: ImpactResultSubmission, error: NoImpactEvidenceMissing) -> ImpactResultSubmission:
    gap = "缺少能将本措施与本次 FMEA 批准版、已核查范围相对应的正式排除依据。"
    gap_ref = str(uuid4())
    rejected, retained = set(), set()
    assessments = []
    for item in submission.assessments:
        if item.measure_key in error.measures:
            rejected.add(item.analysis_ref)
            assessments.append(Assessment(item.measure_id, item.formal_revision, gap_ref,
                Conclusion.INSUFFICIENT_EVIDENCE, missing_information=(gap,)))
        else:
            retained.add(item.analysis_ref)
            assessments.append(item)
    # A negative claim can appear in rationale shared with another measure.
    # Keep its authenticated fact references but remove both free-text fields.
    analyses = [
        replace(item, reason="请按本措施的证据、建议和待核信息审阅。", inference="")
        if item.analysis_ref in rejected else item
        for item in submission.analyses if item.analysis_ref in retained
    ]
    analyses.append(Analysis(gap_ref, gap))
    return replace(submission, analyses=tuple(analyses), assessments=tuple(assessments))


async def _read_projection(db, current, action):
    try:
        if action["kind"] == "search":
            return await projection.search_projection(db, current, term=action["term"], cursor=action["cursor"])
        return await projection.page_projection(db, current, scope_ref=action["scope_ref"], cursor=action["cursor"])
    except (IncompleteImpactScope, ProjectionBudgetExceeded) as exc:
        reason = "scope_incomplete" if isinstance(exc, IncompleteImpactScope) else "budget_exhausted"
        await projection.query_gap(db, current, reason, scope_ref=action.get("scope_ref"))
        return


async def run_assessment(db, token, tenant, expiry):
    saved = False
    history = None
    pending_action = None

    async def recheck():
        return await lock_runtime(db, token, tenant)

    async def infer(turn):
        nonlocal pending_action
        if turn == 0:
            return [{"name": "read_material"}]
        if saved:
            return task_delivery(None, saved=True)
        if pending_action is not None:
            action, pending_action = pending_action, None
        else:
            _, action = await inference.infer_action(db, await recheck(), recheck, history=history)
            await db.commit()
        if action["kind"] == "fail":
            return task_delivery(
                '{"kind":"no_result","message":"本次未生成可审阅的影响建议，请核对证据后重试。"}', saved=False,
            )
        return [{"name": action["kind"], "action": action}]

    async def execute(call):
        nonlocal saved, history, pending_action
        current = await recheck()
        name = call["name"]
        if name == "read_material":
            if current.binding.applicable_root_indices:
                history = inference.ReadHistory()
                term = initial_search_term(current.snapshot, [
                    *inference.applicable_roots(current), *(m.text for m in current.material.measures),
                ])
                if term:
                    pending_action = {"kind": "search", "term": term, "cursor": None}
            await projection.material_projection(db, current)
        elif name == "complete":
            scope = PublicationScope(current.task.task_id, current.run.run_id, current.run.installation_id,
                                     current.epoch, current.binding_digest)
            args = {key: value for key, value in call["action"].items() if key != "kind"}
            args["operation_key"] = f"pfmea-impact:{scope.run_id}:{scope.lease_epoch}"

            async def authorize(session, context):
                return await authorize_runtime_publication(session, context, current=await recheck())

            submission = Result.model_validate(args).submission()
            try:
                await publish_pfmea_impact_result(db, scope, submission, authorize=authorize)
            except NoImpactEvidenceMissing as exc:
                # Re-authorize once in this same Pi tool call before any result is written.
                await publish_pfmea_impact_result(db, scope, _record_gaps(submission, exc), authorize=authorize)
            await db.commit()
            saved = True
        else:
            if history is not None:
                was_repeat = history.repeated
                if not history.accept(call["action"]):
                    # Do not charge a second release. Give Pi one corrective turn.
                    await db.rollback()
                    if was_repeat:
                        pending_action = {"kind": "fail"}
                    return False
            page = await _read_projection(db, current, call["action"])
            if page is not None and name == "search":
                if history is not None and page.get("single_scope_ref"):
                    pending_action = {"kind": "page", "scope_ref": page["single_scope_ref"], "cursor": None}
            elif page is not None:
                # The provider can only see data from confirmed pages.
                await projection.confirm_projection(db, await recheck(), release_id=UUID(page["receipt_id"]),
                    page_key=page["page_key"], payload_digest=page["payload_digest"], token=page["confirmation_token"])
        return False

    return await run_agent(
        ["read_material", "search", "page", "complete"], infer, execute,
        max_turns=inference.MAX_TURNS + 2, timeout=min(120, (expiry - datetime.now(UTC)).total_seconds()),
    )
