"""Bind Pi callbacks to the existing, source-checked CAPA provider and tools."""
import asyncio
import time

from sqlalchemy.exc import DBAPIError

from app.services.agent.delivery import task_delivery
from app.services.agent.pi_agent import PiUnavailable, run_agent
from app.services.agent_runtime import d4_candidate_workflow, model_egress, model_workflow, runtime_access


async def run(db, identity):
    state = model_workflow._round(identity)
    if state.pi_started or state.turns or state.calls:
        raise PermissionError(model_workflow.UNAVAILABLE)
    state.pi_started = True
    # The launcher lives in a different request and must retain its slot if
    # the controlled worker disconnects while Pi is still running.
    state.pi_finished = asyncio.Event()
    try:
        return await _drive(db, identity, state)
    finally:
        state.pi_finished.set()


async def _drive(db, identity, state):
    d4 = identity.trial.profile == model_egress.D4_PROFILE
    provider = d4_candidate_workflow if d4 else model_workflow
    specs = d4_candidate_workflow.specs() if d4 else model_workflow._specs()
    tools = [spec['function']['name'] for spec in specs]
    token, binding = identity._token, identity.binding

    saved = False

    async def infer(turn):
        current = await runtime_access.verify_runtime_identity(db, token, binding)
        response = await provider.next_turn(db, current, turn)
        await db.rollback()  # release post-delivery read locks between callbacks
        if not response['tool_calls']:
            return task_delivery(response.get('content'), saved=saved)
        return response['tool_calls']

    async def execute(call):
        nonlocal saved
        request = model_workflow.ToolRequest(call_id=call['id'])
        # A lost write receipt can only be retried with the same issued ID.
        for attempt in range(2):
            try:
                current = await runtime_access.verify_runtime_identity(db, token, binding)
                result = await model_workflow.execute_tool(db, current, request)
                await db.rollback()  # never hold the task lock while waiting for an employee
                if result['status'] == 'saved':
                    saved = True
                return result['status'] == 'waiting'
            except PermissionError:
                raise
            except (DBAPIError, OSError):
                await db.rollback()
                if attempt:
                    raise PermissionError(model_workflow.UNAVAILABLE) from None

    await db.rollback()
    try:
        outcome = await run_agent(tools, infer, execute, max_turns=model_workflow.LIMIT + 1,
                                  timeout=state.deadline - time.monotonic())
    except PiUnavailable:
        raise PermissionError(model_workflow.UNAVAILABLE) from None
    # Pi stopping is only a transport fact. Keep text on the trusted side.
    state.delivery = outcome
    return {'status': 'completed'}
