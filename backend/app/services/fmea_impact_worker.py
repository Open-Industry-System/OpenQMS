"""Reconcile committed business state with durable R7 tasks. Only Pi runs inference."""
import asyncio
import logging
from datetime import UTC, datetime
from itertools import zip_longest
from types import SimpleNamespace

from sqlalchemy import select

from app import database
from app.models.agent_task import AgentRun, AgentTask
from app.models.audit import AuditLog
from app.services.agent.assistant_capacity import AssistantBusy, impact_batch_slots
from app.services.agent_runtime import pfmea_impact_tasks as tasks
from app.services.agent_runtime.pfmea_impact_runtime import launch_impact_task
from app.services.capa_impact_material import read_material
from app.services.fmea_impact_mapping import require_mapping
from app.services.fmea_impact_projection import read_approved_target
from app.services.fmea_impact_routing import classify, request_key
from app.state_machines.eightd_state import is_capa_open_value

logger = logging.getLogger(__name__)


async def _prepare(db, actor, pilot, material, target):
    auto = pilot.automation
    report = await tasks._report_scope(db, actor, material.binding.report_id)
    mapping_id = await require_mapping(db, actor, report, target)
    for attempt in range(2):
        key = request_key(material, target, auto, attempt, mapping_id)
        prior = (await db.execute(select(AgentTask.task_id, AgentTask.status).where(
            AgentTask.initiator_id == auto.actor_id, AgentTask.request_key == key,
        ))).one_or_none()
        if prior is None:
            request = tasks.ImpactTaskRequest(
                report_id=material.binding.report_id, fmea_id=target.fmea_id,
                approved_version_id=target.version_id, installation_id=pilot.installation_id,
                model_deployment_id=auto.deployment_id, request_key=key,
            )
            task_id = (await tasks.create_task(db, actor, request)).task_id
            await db.commit()
        elif prior.status == "failed" and not attempt:
            transient = await db.scalar(select(AuditLog.log_id).join(
                AgentRun, AgentRun.run_id == AuditLog.record_id,
            ).where(AgentRun.task_id == prior.task_id, AuditLog.action == "FINISH_AGENT_RUN",
                    AuditLog.changed_fields["failure_code"].astext == "impact_retryable"))
            if transient:
                continue
            return
        elif prior.status in ("blocked_capability", "ready"):
            task_id = prior.task_id
        else:
            return
        return task_id


async def _run_file(engine, tenant, actor, state, task_id):
    # Each Pi run owns a fresh tenant-bound session, including on cancellation.
    try:
        async with database.tenant_async_session(bind=engine, binding=tenant) as session:
            session.info.update(r7_impact_pilot=state.r7_impact_pilot,
                                r5_credential_resolver=state.r5_credential_resolver)
            await launch_impact_task(session, actor, task_id)
    except (LookupError, ValueError, PermissionError):
        # The task may have lost authority or failed. Reconcile it independently.
        pass
    except Exception as exc:
        logger.warning("FMEA impact assessment unavailable (%s)", type(exc).__name__)


async def _dispatch(engine, tenant, actor, state, pending):
    # Pair only distinct types from this report. A second document of the
    # same type waits its turn. Never share a run, source set or publication.
    for pair in zip_longest(pending["DFMEA"], pending["PFMEA"]):
        batch = [identifier for identifier in pair if identifier is not None]
        try:
            async with impact_batch_slots(
                engine, tenant.schema_name, actor.user.user_id, paired=len(batch) == 2,
            ) as release_extra:
                if release_extra is None:
                    for task_id in batch:
                        await _run_file(engine, tenant, actor, state, task_id)
                else:
                    async with asyncio.TaskGroup() as group:
                        runs = [group.create_task(_run_file(engine, tenant, actor, state, task_id))
                                for task_id in batch]
                        await asyncio.wait(runs, return_when=asyncio.FIRST_COMPLETED)
                        # The remaining file keeps the user and primary shared slots.
                        await release_extra()
        except AssistantBusy:
            # Nothing claimed. The next scan picks up outstanding tasks.
            return


async def reconcile(db, state):
    pilot = state.r7_impact_pilot
    tenant = tasks._namespace(db)
    if (not pilot or not pilot.automation or pilot.expires_at <= datetime.now(UTC)
            or (pilot.tenant_id, pilot.tenant_generation) != (tenant.tenant_id, tenant.generation)):
        return
    db.info.update(r7_impact_pilot=pilot, r5_credential_resolver=state.r5_credential_resolver)
    actor = SimpleNamespace(user=SimpleNamespace(user_id=pilot.automation.actor_id))
    for entry in pilot.automation.reports:
        try:
            report = await tasks._report_scope(db, actor, entry.report_id)
            if not is_capa_open_value(report.status):
                continue
            material = await read_material(db, actor, entry.report_id)
            routes = classify(material.root_cause)
        except (LookupError, ValueError, PermissionError):
            continue
        finally:
            await db.rollback()
        pending = {"DFMEA": [], "PFMEA": []}
        for identifier in entry.fmea_ids:
            try:
                target = await read_approved_target(db, actor, identifier,
                    factory_id=material.binding.factory_id, product_line_code=material.binding.product_line_code)
                if target.fmea_type in routes:
                    task_id = await _prepare(db, actor, pilot, material, target)
                    if task_id is not None:
                        pending[target.fmea_type].append(task_id)
            except (LookupError, ValueError, PermissionError):
                # Missing inputs and capacity are reconsidered on the next pass.
                pass
            except Exception as exc:
                logger.warning("FMEA impact target unavailable (%s)", type(exc).__name__)
            finally:
                await db.rollback()
        await _dispatch(db.bind, tenant, actor, state, pending)


async def worker(state):
    while state.r7_impact_pilot.expires_at > datetime.now(UTC):
        try:
            async for tenant, db in database.run_for_each_tenant():
                if tenant.id == state.r7_impact_pilot.tenant_id:
                    await reconcile(db, state)
        except Exception as exc:
            logger.warning("FMEA impact reconciliation interrupted (%s)", type(exc).__name__)
        await asyncio.sleep(5)
