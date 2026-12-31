import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from app.api import agent as agent_api
from app.api.capa_d4_text_preview import router as capa_d4_text_preview_router
from app.api.agent_tasks import router as agent_tasks_router
from app.api.agent_task_attachments import router as agent_task_attachments_router
from app.api.agent_runtime import router as agent_runtime_router
from app.api.pfmea_impact_tasks import router as pfmea_impact_tasks_router
from app.api.admin.agent_plugins import router as admin_agent_plugins_router
from app.api.admin import ai_config as admin_ai_config_api
from app.api.admin import logs as admin_logs_api
from app.api.admin import permissions as admin_permissions_api
from app.api.admin import review_skills as admin_review_skills_api
from app.api.apqp import router as apqp_router
from app.api.audit_finding import router as audit_finding_router
from app.api.audit_plan import router as audit_plan_router
from app.api.audit_program import router as audit_program_router
from app.api.auditor import router as auditor_router
from app.api.auth import router as auth_router
from app.api.capa import router as capa_router
from app.api.capa_r6 import router as capa_r6_router
from app.api.capa_review_errors import register_capa_review_errors
from app.api.change_impact import router as change_impact_router
from app.api.collaboration import router as collaboration_router
from app.api.control_plan import router as control_plan_router
from app.api.cp_validation import router as cp_validation_router
from app.api.customer_quality import router as customer_quality_router
from app.api.dashboard import router as dashboard_router
from app.api.erp import router as erp_router
from app.api.fmea import router as fmea_router
from app.api.gauge import router as gauge_router
from app.api.graph import router as graph_router
from app.api.group import router as group_router
from app.api.iqc import router as iqc_router
from app.api.knowledge import router as knowledge_router
from app.api.management_review import router as management_review_router
from app.api.mes import router as mes_router
from app.api.msa import (
    attribute_router,
    bias_router,
    grr_router,
    linearity_router,
    overview_router,
    stability_router,
)
from app.api.platform import router as platform_router
from app.api.plm import router as plm_router
from app.api.ppap import router as ppap_router
from app.api.product_line import router as product_line_router
from app.api.product_type import router as product_type_router
from app.api.quality_goal import router as quality_goal_router
from app.api.scar import router as scar_router
from app.api.search import router as search_router
from app.api.shipment import router as shipment_router
from app.api.spc import router as spc_router
from app.api.special_characteristic import router as sc_router
from app.api.supplier import router as supplier_router
from app.api.supplier_risk import router as supplier_risk_router
from app.api.supply_chain_risk_map import router as supply_chain_risk_map_router
from app.api.version import router as version_router
from app.config import settings
from app.core.import_body_limit import ImportBodyLimitMiddleware, bounded_validation_error
from app.core.logging_handler import DBLogHandler, start_log_drainer
from app.core.tenant_context import TenantContextMiddleware
from app.database import async_session, get_tenant_aware_session, run_for_each_tenant, tenant_async_session

logger = logging.getLogger(__name__)

_log_queue: asyncio.Queue | None = None
_log_drainer: asyncio.Task | None = None
_log_handler: logging.Handler | None = None


async def initialize_attachment_runtime(app: FastAPI) -> bool:
    """Enable attachments only after private-root and real scanner capability checks."""
    app.state.agent_task_attachments_ready = False
    if not (settings.AGENT_TASK_RUNTIME_ENABLED and settings.AGENT_TASK_ATTACHMENTS_ENABLED):
        return False
    from app.services.agent_runtime import attachment_recovery, attachment_storage, clamav_scan, task_attachments
    try:
        attachment_storage.validate_root_for_app(
            __import__("pathlib", fromlist=["Path"]).Path(settings.AGENT_TASK_ATTACHMENT_STORAGE_ROOT), app
        )
        healthy = await clamav_scan.probe_health(
            host=settings.AGENT_TASK_ATTACHMENT_CLAMAV_HOST,
            port=settings.AGENT_TASK_ATTACHMENT_CLAMAV_PORT,
            timeout_seconds=settings.AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS,
        )
        if not healthy:
            raise RuntimeError("attachment scanner health probe failed")
        await attachment_recovery.reconcile_configured_storage()
    except task_attachments.AttachmentCapacityError:
        logger.warning("[agent_attachments] startup reconciliation deferred; pipeline is busy")
    except Exception:
        logger.exception("[agent_attachments] startup validation failed; attachments remain closed")
        settings.AGENT_TASK_ATTACHMENTS_ENABLED = False
        return False
    app.state.agent_task_attachments_ready = True
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.services.agent_runtime.trial_policy import load_policy
    app.state.agent_local_trial_policy = load_policy(
        settings.AGENT_LOCAL_TRIAL_POLICY_PATH, mode=settings.AGENT_LOCAL_TRIAL_MODE,
        tenant_mode=settings.TENANT_MODE, now=datetime.now(UTC),
    )
    logger.info("%s", app.state.agent_local_trial_policy.diagnostic)
    from app.services.agent_runtime.local_d4_text_policy import load_text_policy
    app.state.agent_d4_text_policy = load_text_policy(
        settings.AGENT_D4_TEXT_LOCAL_TRIAL_POLICY_FILE,
        enabled=settings.AGENT_D4_TEXT_LOCAL_TRIAL_ENABLED,
        runtime_enabled=settings.AGENT_TASK_RUNTIME_ENABLED,
        tenant_mode=settings.TENANT_MODE, now=datetime.now(UTC),
        key=settings.SECRET_KEY.encode("utf-8"),
    )
    logger.info("%s", app.state.agent_d4_text_policy.diagnostic)
    from app.services.agent_runtime.controlled_policies import load_controlled_policies
    from app.services.agent_runtime.r5_executor import resolve_credential
    app.state.r5_controlled_pilot = load_controlled_policies(settings.AGENT_R5_CONTROLLED_POLICY_FILE,
        enabled=settings.AGENT_R5_CONTROLLED_ENABLED, runtime_enabled=settings.AGENT_TASK_RUNTIME_ENABLED,
        tenant_mode=settings.TENANT_MODE)
    app.state.r5_credential_resolver = resolve_credential
    logger.info('R5_CONTROLLED_READY' if app.state.r5_controlled_pilot else 'R5_CONTROLLED_DISABLED')
    from app.services.agent_runtime.pfmea_impact_pilot import load_impact_pilot
    app.state.r7_impact_pilot = load_impact_pilot(
        settings.AGENT_R7_PFMEA_IMPACT_POLICY_FILE,
        enabled=settings.AGENT_R7_PFMEA_IMPACT_ENABLED,
        runtime_enabled=settings.AGENT_TASK_RUNTIME_ENABLED,
        tenant_mode=settings.TENANT_MODE,
    )
    attachments_ready = await initialize_attachment_runtime(app)
    # Accounts are created only by the host-invoked private bootstrap CLI or
    # explicit demo seeding. Startup must never publish an installation secret.

    if settings.TENANT_MODE == "single" and not settings.E2E_MODE:
        from app.services.user_service import disable_legacy_demo_logins

        async with async_session() as db:
            disabled = await disable_legacy_demo_logins(db)
            await db.commit()
        if disabled:
            logger.warning("Disabled %d legacy demo logins. Reset privately before reactivation.", disabled)

    # Initialize LLM + embedding providers from the persisted AI config (DB),
    # falling back to env defaults. This way a provider configured via the AI
    # config page survives restarts/reloads instead of only being (re)built when
    # an admin saves the page. Non-fatal: falls back to rule-only on failure.
    from app.services import ai_config_service
    if settings.TENANT_MODE == "single":
        try:
            async with async_session() as db:
                await ai_config_service._rebuild_providers(db, app.state)
        except Exception as e:
            logger.warning("AI provider init from DB failed: %s", e)
            app.state.llm_provider = None
            app.state.embedding_provider = None
    else:
        # Tenant-local settings cannot populate one process-global provider safely.
        app.state.llm_provider = None
        app.state.embedding_provider = None

    # Start collaboration session cleanup coroutine
    import asyncio

    from app.services.collaboration_service import delete_expired_sessions

    async def _cleanup_loop():
        while True:
            await asyncio.sleep(60)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        deleted = await delete_expired_sessions(db)
                        if deleted > 0:
                            logger.info("[collaboration] cleaned up %d expired sessions for %s", deleted, tenant.slug)
                    except Exception as e:
                        logger.error("[collaboration] cleanup error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[collaboration] cleanup error: %s", e)

    cleanup_task = asyncio.create_task(_cleanup_loop())

    # Start MES sync scheduler loop (every 30s)
    from app.services.mes_service import MESSyncService

    async def _mes_sync_loop():
        while True:
            await asyncio.sleep(30)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        await MESSyncService.run_sync_round(db)
                    except Exception as e:
                        logger.error("[mes_sync] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[mes_sync] error: %s", e)

    mes_sync_task = asyncio.create_task(_mes_sync_loop())

    # Start MES outbox processor loop (every 30s)
    from app.services.mes_service import MESPushService

    async def _mes_outbox_loop():
        while True:
            await asyncio.sleep(30)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        await MESPushService.process_outbox(db)
                    except Exception as e:
                        logger.error("[mes_outbox] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[mes_outbox] error: %s", e)

    mes_outbox_task = asyncio.create_task(_mes_outbox_loop())

    # Start MES lifecycle cleanup loop (daily)
    from app.services.mes_service import MESLifecycleService

    async def _mes_cleanup_loop():
        while True:
            await asyncio.sleep(86400)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        stats = await MESLifecycleService.cleanup(db)
                        if any(v > 0 for v in stats.values()):
                            logger.info("[mes_lifecycle] cleanup for %s: %s", tenant.slug, stats)
                    except Exception as e:
                        logger.error("[mes_lifecycle] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[mes_lifecycle] error: %s", e)

    mes_cleanup_task = asyncio.create_task(_mes_cleanup_loop())

    # Start PLM sync scheduler loop (every 30s)
    from app.services.plm_service import PLMSyncService

    async def _plm_sync_loop():
        while True:
            await asyncio.sleep(30)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        await PLMSyncService.run_sync_round(db)
                    except Exception as e:
                        logger.error("[plm_sync] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[plm_sync] error: %s", e)

    plm_sync_task = asyncio.create_task(_plm_sync_loop())

    # Start PLM change impact worker loop (every 30s)
    from app.services.plm_service import PLMChangeImpactWorker

    async def _plm_impact_loop():
        # recover_stuck_tasks and claim_tasks run in separate sessions because
        # they operate on independent state: recovery resets stuck tasks back to
        # pending, while claiming advances pending tasks to running.

        while True:
            await asyncio.sleep(30)
            try:
                # Phase 1: recover stuck + claim + process, per tenant
                async for _tenant, db in run_for_each_tenant():
                    await PLMChangeImpactWorker.recover_stuck_tasks(db)
                    await db.commit()
                    claimed = await PLMChangeImpactWorker.claim_tasks(db)
                    await db.commit()

                    # Process claimed tasks within the tenant context
                    # so get_tenant_aware_session() reads the correct schema.
                    for task in claimed:
                        try:
                            async with get_tenant_aware_session() as proc_db:
                                await PLMChangeImpactWorker.process_task(proc_db, task)
                                await proc_db.commit()
                        except Exception as e:
                            logger.error("[plm_impact] task %s error: %s", task.task_id, e)
            except Exception as e:
                logger.error("[plm_impact] error: %s", e)

    plm_impact_task = asyncio.create_task(_plm_impact_loop())

    # Start ERP sync background loop (every 60s)
    from app.services.erp_service import ERPSyncService

    async def _erp_sync_loop():
        while True:
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        await ERPSyncService.sync_all(db)
                    except Exception as e:
                        logger.error("[erp_sync] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[erp_sync] error: %s", e)
            await asyncio.sleep(60)

    erp_sync_task = asyncio.create_task(_erp_sync_loop())

    # Start AQL recommendation expiry cleanup loop (daily)
    from app.services.iqc_aql_service import AqlService

    async def _aql_expiry_loop():
        while True:
            await asyncio.sleep(86400)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        expired = await AqlService.expire_stale_recommendations(db)
                        if expired > 0:
                            logger.info("[aql_optimization] expired %d stale recommendations for %s", expired, tenant.slug)
                    except Exception as e:
                        logger.error("[aql_optimization] expiry error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[aql_optimization] expiry error: %s", e)

    aql_expiry_task = asyncio.create_task(_aql_expiry_loop())

    # Start supplier risk evaluation loop (daily)
    from app.services.supplier_risk.service import evaluate_all_suppliers

    async def _risk_eval_loop():
        # Initial evaluation 10 seconds after startup (avoids startup peak)
        await asyncio.sleep(10)
        try:
            async for tenant, db in run_for_each_tenant():
                try:
                    await evaluate_all_suppliers(db, product_line_code=None)
                except Exception as e:
                    logger.error("[risk_eval] error for tenant %s: %s", tenant.slug, e)
        except Exception as e:
            logger.error("[risk_eval_init] error: %s", e)

        # Then every 24 hours
        while True:
            await asyncio.sleep(86400)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        await evaluate_all_suppliers(db, product_line_code=None)
                    except Exception as e:
                        logger.error("[risk_eval] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[risk_eval] error: %s", e)

    risk_eval_task = asyncio.create_task(_risk_eval_loop())

    # 01.6: one-shot startup check — warn if no enabled global R11 config per tenant
    async def _check_r11_config_startup():
        try:
            from app.models.supplier_risk import SupplierRiskConfig

            async for tenant, db in run_for_each_tenant():
                try:
                    has_r11 = (
                        await db.execute(
                            select(SupplierRiskConfig.config_id).where(
                                SupplierRiskConfig.rule_id == "R11",
                                SupplierRiskConfig.enabled.is_(True),
                                SupplierRiskConfig.supplier_id.is_(None),
                                SupplierRiskConfig.product_line_code.is_(None),
                            ).limit(1)
                        )
                    ).scalar_one_or_none()
                    if has_r11 is None:
                        logger.error(
                            "[risk_config] tenant %s has no enabled global R11 config "
                            "(supplier_id IS NULL AND product_line_code IS NULL); "
                            "CAPA-triggered risk eval will fail until seed/config is fixed",
                            tenant.slug,
                        )
                except Exception as e:
                    logger.error("[risk_config] R11 startup check failed for tenant %s: %s", tenant.slug, e)
        except Exception as e:
            logger.error("[risk_config] R11 startup check error: %s", e)

    asyncio.create_task(_check_r11_config_startup())

    # 01.6: supplier risk input outbox processor loop (every 30s)
    async def _risk_input_outbox_loop():
        while True:
            await asyncio.sleep(30)
            try:
                async for tenant, db in run_for_each_tenant():
                    try:
                        from app.services.supplier_risk.risk_input_worker import (
                            claim_batch,
                            process_one,
                            recover_stale_inputs,
                        )

                        await recover_stale_inputs(db)
                        claimed = await claim_batch(db, 20)
                        for c in claimed:
                            await process_one(db, c)
                    except Exception as e:
                        logger.error("[risk_input_loop] error for tenant %s: %s", tenant.slug, e)
            except Exception as e:
                logger.error("[risk_input_loop] error: %s", e)

    risk_input_task = asyncio.create_task(_risk_input_outbox_loop())

    # 01.8: embedding_sync_outbox processor (every 5s). Standalone module still
    # supports `python -m app.services.embedding_sync_worker`; lifespan also
    # runs it so single-process e2e / docker stacks complete knowledge sink
    # embeddings without a second service.
    async def _embedding_outbox_loop():
        from app.services.embedding_sync_worker import (
            POLL_INTERVAL,
            process_batch_once,
            recover_stale_events,
        )

        while True:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                provider = getattr(app.state, "embedding_provider", None)
                if provider is None:
                    # Provider may appear after admin AI config rebuild.
                    continue
                async for tenant, db in run_for_each_tenant():
                    try:
                        await recover_stale_events(db)
                        await process_batch_once(db, provider)
                    except Exception as e:
                        logger.error(
                            "[embedding_outbox] error for tenant %s: %s",
                            tenant.slug,
                            e,
                        )
            except Exception as e:
                logger.error("[embedding_outbox] error: %s", e)

    embedding_outbox_task = asyncio.create_task(_embedding_outbox_loop())

    # Start supply chain risk map snapshot scheduler (hourly)
    from app.services.supply_chain_risk_map.scheduler import snapshot_loop

    risk_map_snapshot_task = asyncio.create_task(snapshot_loop())

    global _log_queue, _log_drainer, _log_handler
    _log_queue = asyncio.Queue()
    _log_drainer = start_log_drainer(_log_queue, async_session, tenant_async_session)
    _log_handler = DBLogHandler(_log_queue, asyncio.get_running_loop())
    logging.getLogger().addHandler(_log_handler)

    impact_worker = None
    if app.state.r7_impact_pilot and app.state.r7_impact_pilot.automation:
        from app.services.fmea_impact_worker import worker
        impact_worker = asyncio.create_task(worker(app.state), name="fmea-impact")
    retention = None
    if attachments_ready:
        from app.services.agent_runtime.attachment_recovery import retention_loop
        retention = asyncio.create_task(retention_loop(), name="agent-attachment-retention")
    try:
        yield
    finally:
        if impact_worker is not None:
            impact_worker.cancel()
            await asyncio.gather(impact_worker, return_exceptions=True)
        if retention is not None:
            retention.cancel()
            await asyncio.gather(retention, return_exceptions=True)

    if _log_handler is not None:
        logging.getLogger().removeHandler(_log_handler)
        _log_handler = None
    if _log_drainer:
        _log_drainer.cancel()
        try:
            await _log_drainer
        except asyncio.CancelledError:
            pass

    # Cancel cleanup coroutine
    cleanup_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        pass

    # Cancel MES background tasks
    for task in (mes_sync_task, mes_outbox_task, mes_cleanup_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # Cancel PLM background tasks
    for task in (plm_sync_task, plm_impact_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # Cancel ERP background tasks
    for task in (erp_sync_task,):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # Cancel AQL background tasks
    for task in (aql_expiry_task,):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # Cancel risk eval task
    risk_eval_task.cancel()
    try:
        await risk_eval_task
    except asyncio.CancelledError:
        pass

    # Cancel risk input outbox task
    risk_input_task.cancel()
    try:
        await risk_input_task
    except asyncio.CancelledError:
        pass

    # Cancel embedding outbox task
    embedding_outbox_task.cancel()
    try:
        await embedding_outbox_task
    except asyncio.CancelledError:
        pass

    # Cancel supply chain risk map snapshot task
    risk_map_snapshot_task.cancel()
    try:
        await risk_map_snapshot_task
    except asyncio.CancelledError:
        pass

    # Cleanup: close LLM provider httpx client if applicable
    provider = getattr(app.state, "llm_provider", None)
    if provider and hasattr(provider, "aclose"):
        await provider.aclose()
    embedding_provider = getattr(app.state, "embedding_provider", None)
    if embedding_provider and hasattr(embedding_provider, "aclose"):
        await embedding_provider.aclose()


app = FastAPI(title="OpenQMS API", version="0.1.0", lifespan=lifespan)
register_capa_review_errors(app)
app.add_exception_handler(RequestValidationError, bounded_validation_error)

# Expose tenant domain for subdomain-based tenant resolution
app.state.tenant_domain = settings.TENANT_DOMAIN

app.add_middleware(TenantContextMiddleware)
app.add_middleware(ImportBodyLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(fmea_router)
app.include_router(capa_r6_router)
app.include_router(pfmea_impact_tasks_router)
app.include_router(capa_router)
app.include_router(capa_d4_text_preview_router)
app.include_router(dashboard_router)
app.include_router(quality_goal_router)
app.include_router(control_plan_router)
app.include_router(cp_validation_router)
app.include_router(spc_router)
app.include_router(audit_program_router)
app.include_router(audit_plan_router)
app.include_router(audit_finding_router)
app.include_router(auditor_router)
app.include_router(supplier_router)
app.include_router(gauge_router)
app.include_router(grr_router)
app.include_router(bias_router)
app.include_router(linearity_router)
app.include_router(stability_router)
app.include_router(attribute_router)
app.include_router(overview_router)
app.include_router(sc_router)
app.include_router(product_line_router)
app.include_router(product_type_router)
app.include_router(management_review_router)
app.include_router(version_router)
app.include_router(iqc_router)
app.include_router(knowledge_router)
app.include_router(customer_quality_router)
app.include_router(scar_router)
app.include_router(apqp_router)
app.include_router(ppap_router)
app.include_router(shipment_router)
app.include_router(graph_router)
app.include_router(admin_permissions_api.router)
app.include_router(admin_ai_config_api.router)
app.include_router(admin_logs_api.router)
app.include_router(admin_review_skills_api.router)
app.include_router(agent_api.router)
app.include_router(agent_tasks_router)
app.include_router(agent_task_attachments_router)
app.include_router(agent_runtime_router)
app.include_router(admin_agent_plugins_router)
from app.api.admin.agent_models import router as agent_models_router
app.include_router(agent_models_router)
app.include_router(search_router)
app.include_router(change_impact_router)
app.include_router(collaboration_router)
app.include_router(mes_router)
app.include_router(plm_router)
app.include_router(erp_router)
app.include_router(supplier_risk_router)
app.include_router(supply_chain_risk_map_router)
app.include_router(group_router)
app.include_router(platform_router)

# E2E-only endpoints: gated so they never load in production even if E2E_MODE leaks.
if settings.OPENQMS_PROFILE == "e2e" and settings.E2E_MODE and settings.TENANT_MODE != "production":
    from app.api.e2e import router as e2e_router
    app.include_router(e2e_router)


@app.get("/api/health")
async def health():
    return {"status": "ok"}
