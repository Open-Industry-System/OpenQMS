"""Quality Agent browser gates on the owned, normal-policy runtime."""

import asyncio
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, Request
from sqlalchemy import select, update

from app.api import agent, dashboard, erp, fmea, knowledge, mes, plm, product_line, search
from app.core.permissions import Module, PermissionLevel
from app.database import TenantBase
from app.models.capa import CAPAEightD, CapaRootCauseVerification
from app.models.erp import ERPConnection, ERPSyncJob
from app.models.iqc_inspection import IqcInspection
from app.models.mes import MESConnection, MESSyncJob
from app.models.role import RoleDefinition, RolePermission
from app.models.supplier import Supplier
from app.models.user import User
from app.services.agent import provider_adapter
from app.services.mes_service import MESSyncService
from tests.ci.browser_runtime import browser_environment, resolve_browser

pytest_plugins = ["tests.e2e.agent_local_trial_harness"]

LOT_CAPABILITIES = ("iqc.read_inspection", "supplier.read_quality", "fmea.read_failure_chain",
                    "cp.read_characteristics", "scar.save_draft", "fmea.save_revision_draft")


@pytest.fixture
async def owned_local_trial(monkeypatch, tmp_path):
    from tests.e2e import agent_local_trial_harness as harness

    trial = harness.owned_local_trial.__wrapped__(monkeypatch, tmp_path, optional_capabilities=LOT_CAPABILITIES)
    try:
        yield await anext(trial)
    finally:
        await trial.aclose()


async def prepare_lot_sources(owned, db, inspection):
    from app.models.control_plan import ControlPlan, ControlPlanItem
    from app.models.fmea import FMEADocument
    from app.services.version_service import create_fmea_version
    from tests.fmea.pfmea_contract_data import accepted_control, structured_pump_graph

    owner = owned.admin_user_id
    coords = dict(factory_id=owned.factory_id, product_line_code=owned.line)
    supplier = await db.get(Supplier, inspection.supplier_id)
    supplier.status = "approved"
    inspection.linked_capa_id = owned.report_id
    report = await db.get(CAPAEightD, owned.report_id)
    fmea = FMEADocument(**coords, document_no="PFMEA-PV42", title="泵体装配", status="approved",
                        graph_data=structured_pump_graph(), approved_by=owner, approved_at=datetime.now(UTC))
    db.add(fmea)
    await db.flush()
    report.fmea_ref_id, report.supplier_id = fmea.fmea_id, supplier.supplier_id
    version = await create_fmea_version(db, fmea, "approve", "初始批准版", owner)
    plan = ControlPlan(**coords, document_no="CP-PV42", title="装配控制", status="approved", version=6,
                       part_no=inspection.part_no, fmea_ref_id=fmea.fmea_id, source_fmea_version_id=version.version_id)
    db.add(plan)
    await db.flush()
    db.add(ControlPlanItem(cp_id=plan.cp_id, factory_id=plan.factory_id, control_method="确认后放行",
                           reaction_plan="停线隔离，质量复核后恢复", **accepted_control(version, "op20", "op20-function")))
    await db.commit()
    keys = [inspection.inspection_id, supplier.supplier_id, fmea.fmea_id, plan.cp_id, supplier.supplier_id, fmea.fmea_id]
    for capability, key in zip(LOT_CAPABILITIES, keys, strict=True):
        response = await owned.admin.post(f"/api/admin/agent-plugins/{owned.installation_id}/grants",
            json=owned.grant_body(capability_id=capability, object_ids=[str(key)]))
        assert response.status_code == 201, response.text


async def seed_browser_data(owned):
    now = datetime.now(UTC)
    next_run = now + timedelta(days=1)
    async with owned.session() as db:
        executor = await db.get(User, owned.user_id)
        engineer = (await db.scalars(select(RoleDefinition).where(RoleDefinition.role_key == "field_qe"))).one()
        executor.role_id = engineer.id
        executor.legacy_role = engineer.role_key
        owned.role_id = engineer.id
        supplier = Supplier(supplier_no="SUP-0028", factory_id=owned.factory_id, product_scope=owned.line,
                            name="门禁供应商", short_name="门禁", created_by=owned.admin_user_id)
        db.add(supplier)
        await db.flush()
        db.add(IqcInspection(
            inspection_no="IQC-2026-0118", supplier_id=supplier.supplier_id, factory_id=owned.factory_id,
            product_line_code=owned.line, part_no="SEAL-42", lot_no="L1120", sample_qty=32, defect_qty=3,
            status="judged", inspection_result="rejected", judged_at=now,
        ))
        report_b = CAPAEightD(
            document_no="8D-AGENT-GATE-B", title="Second approved-scope 8D report",
            status="D4_ROOT_CAUSE", factory_id=owned.factory_id,
            product_line_code=owned.line, created_by=owned.admin_user_id,
        )
        connection_data = {
            "factory_id": owned.factory_id,
            "product_line_code": owned.line,
            "connector_type": "mock",
            "created_by": owned.admin_user_id,
        }
        healthy_erp = ERPConnection(name="Gate ERP", **connection_data)
        failing_mes = MESConnection(name="Gate MES", **connection_data)
        db.add_all([report_b, healthy_erp, failing_mes])
        await db.flush()
        db.add_all([
            ERPSyncJob(
                connection_id=healthy_erp.connection_id, factory_id=owned.factory_id,
                data_type="purchase_orders", status="completed", completed_at=now, checkpoint=now,
                next_run_at=next_run,
            ),
            MESSyncJob(
                connection_id=failing_mes.connection_id, factory_id=owned.factory_id,
                data_type="production_orders", status="failed", completed_at=now,
                consecutive_failures=1, error_message="同步超时", next_run_at=next_run,
            ),
        ])
        await db.commit()
        return report_b.report_id


async def login_for_browser(owned, username):
    from tests.e2e.agent_local_trial_harness import PASSWORD

    response = await owned.client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, f"Login failed for owned fixture role, HTTP {response.status_code}"
    login = response.json()
    return {"access_token": login["access_token"], "refresh_token": login["refresh_token"]}


async def quality_business_snapshot(owned):
    sources = (
        "capa_eightd", "capa_root_cause_verification", "control_plans", "fmea_documents",
        "iqc_inspections", "supplier_scars",
    )
    async with owned.session() as db:
        snapshot = {}
        for source in sources:
            table = TenantBase.metadata.tables[source]
            rows = await db.execute(select(table).order_by(*table.primary_key.columns))
            snapshot[source] = rows.mappings().all()
        return snapshot


def unused_loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def stop_vite(process):
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 10)
    except TimeoutError:
        process.kill()
        await process.wait()


async def wait_for_vite(process, address):
    async with httpx.AsyncClient(trust_env=False) as client:
        for _ in range(240):
            if process.returncode is not None:
                pytest.fail("Owned Vite exited during setup")
            try:
                response = await client.get(address, timeout=1)
                if response.status_code == 200:
                    assert '/assets/index-' in response.text, "Owned Vite must serve the built app"
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.05)
    pytest.fail("Owned Vite did not become ready")


@pytest.mark.ci_browser
@pytest.mark.asyncio
async def test_quality_agent_product_browser(local_trial_server, tmp_path, monkeypatch):
    from tests.e2e.agent_local_trial_harness import execute_cli
    from tests.e2e.test_agent_local_trial_process import revoke_cli

    owned = local_trial_server
    for module in (agent, dashboard, erp, fmea, knowledge, mes, plm, product_line, search):
        owned.app.include_router(module.router)

    # Exercise actual Pi, tool discovery and enforcement. Only the external
    # model is synthetic and cannot request or receive report contents.
    async def model_client(_db):
        return provider_adapter.ProviderClient("openai", None, "browser-test")

    async def choose_tools(_client, messages, tools):
        available = {tool["function"]["name"] for tool in tools}
        if available == {"investigate_lot"}:
            assert "IQC-2026-0118" not in str(messages) and "SUP-0028" not in str(messages)
            assert "P1123" not in str(messages) and "DWG-SR42" not in str(messages)
            return provider_adapter.AssistantTurn("", [{"id": "lot", "name": "investigate_lot", "arguments": {}}])
        assert {"show_history", "open_tasks"} <= available
        assert "search_knowledge" not in available
        assert "8D-AGENT-GATE-B" not in str(messages)
        return provider_adapter.AssistantTurn("", [
            {"id": name, "name": name, "arguments": {}} for name in ("show_history", "open_tasks")
        ])

    monkeypatch.setattr(provider_adapter, "build_client", model_client)
    monkeypatch.setattr(provider_adapter, "chat_with_tools", choose_tools)
    # Keep the aged MES failure available for inspection without scheduler retries.
    # The real connection endpoints and their persisted rows remain in use.
    async def hold_mes_sync(_db):
        return None

    monkeypatch.setattr(MESSyncService, "run_sync_round", staticmethod(hold_mes_sync))
    report_b = await seed_browser_data(owned)
    await owned.enable()
    nonce = uuid4().hex
    original_capa_level = None

    @owned.app.post("/__quality_agent_browser/{action}")
    async def control_fixture(action: str, request: Request):
        nonlocal expected_business, original_capa_level
        if request.headers.get("X-Acceptance-Nonce") != nonce:
            raise HTTPException(404)
        if action == "production":
            from tests.account_access_gates.production_sample import seed_trace

            # AG-08 checks the unconfigured PLM state before this sample is imported.
            assert await quality_business_snapshot(owned) == expected_business
            async with owned.session() as db:
                inspection = (await db.scalars(select(IqcInspection).where(
                    IqcInspection.inspection_no == "IQC-2026-0118"))).one()
                inspection.judged_by = owned.user_id
                for module in (Module.ERP, Module.SUPPLIER, Module.MES, Module.PLM, Module.FMEA,
                               Module.SCAR, Module.PLANNING):
                    level = PermissionLevel.EDIT if module in (Module.FMEA, Module.SCAR) else PermissionLevel.VIEW
                    permission = await db.scalar(select(RolePermission).where(
                        RolePermission.role_id == owned.role_id, RolePermission.module == module))
                    if permission is None:
                        db.add(RolePermission(role_id=owned.role_id, module=module, permission_level=level))
                    elif permission.permission_level < level:
                        permission.permission_level = level
                await seed_trace(db, owned.factory_id, owned.line, owned.admin_user_id, inspection=inspection)
                await prepare_lot_sources(owned, db, inspection)
            expected_business = await quality_business_snapshot(owned)
            return {"imported": True}
        if action in {"run", "checkpoint"}:
            code, stdout, stderr = await execute_cli(
                owned, tmp_path, checkpoint="save" if action == "checkpoint" else "off", key=uuid4().hex,
            )
            assert await quality_business_snapshot(owned) == expected_business
            return {"code": code, "output": json.loads(stdout) if stdout else None,
                    "safe_failure": stderr == "TRIAL_RUN_FAILED\n"}
        if action == "revoke":
            return await revoke_cli(owned, tmp_path)
        if action == "edit":
            async with owned.session() as db:
                result = await db.execute(update(CapaRootCauseVerification).where(
                    CapaRootCauseVerification.capa_id == owned.report_id,
                    CapaRootCauseVerification.conclusion == "pending",
                ).values(conclusion="failed"))
                assert result.rowcount == 1
                await db.commit()
            expected_business = await quality_business_snapshot(owned)
            return {"changed": True}
        if action in {"withdraw", "restore"}:
            async with owned.session() as db:
                role_permission = await db.scalar(select(RolePermission).where(
                    RolePermission.role_id == owned.role_id, RolePermission.module == Module.CAPA,
                ))
                assert role_permission is not None
                if action == "withdraw":
                    assert original_capa_level is None
                    original_capa_level = role_permission.permission_level
                    role_permission.permission_level = PermissionLevel.NONE
                elif original_capa_level is not None:
                    role_permission.permission_level = original_capa_level
                    original_capa_level = None
                await db.commit()
            return {"changed": True}
        raise HTTPException(404)

    frontend = Path(__file__).resolve().parents[3] / "frontend"
    chromium = resolve_browser(frontend, os.environ)
    port = unused_loopback_port()
    address = f"http://127.0.0.1:{port}"
    logins = {
        "engineer": await login_for_browser(owned, "trial-executor"),
        "admin": await login_for_browser(owned, owned.admin_username),
    }
    expected_business = await quality_business_snapshot(owned)
    target_contract = os.environ.get("OPENQMS_AGENT_PRODUCT_FULL") == "1"
    browser_args = [
        "--config", "playwright.agent.config.ts", "--reporter", "json",
        "--global-timeout", "180000", "quality-agent-product-gates.ts",
    ]
    if not target_contract:
        browser_args.extend(("--grep-invert", "@target"))
    env = browser_environment(os.environ, {
        "BACKEND_URL": owned.base_url,
        "AGENT_BROWSER_URL": address,
        "AGENT_BACKEND_URL": owned.base_url,
        "AGENT_HARNESS_NONCE": nonce,
        "AGENT_BROWSER_LOGIN": json.dumps(logins),
        "AGENT_BROWSER_TENANT": owned.slug,
        "AGENT_BROWSER_REPORT": str(owned.report_id),
        "AGENT_BROWSER_REPORT_B": str(report_b),
        "AGENT_BROWSER_ARTIFACTS": str(tmp_path / "playwright"),
        "OPENQMS_AGENT_BROWSER_EXECUTABLE": str(chromium),
    })

    vite_cli = str(frontend / "node_modules/vite/bin/vite.js")
    assets = str(tmp_path / "frontend")
    build = vite = browser = None
    with (tmp_path / "vite.log").open("wb") as log:
        try:
            # Bundle once so isolated browser contexts do not repeatedly load the Vite module graph.
            # Keep the dev tenant header used by the owned backend.
            # A cold bundle must not consume the time reserved for the serial browser cases.
            async with asyncio.timeout(120):
                build = await asyncio.create_subprocess_exec(
                    "node", vite_cli, "build", "--outDir", assets,
                    cwd=frontend, env={**env, "NODE_ENV": "development"}, stdout=log, stderr=log,
                )
                assert await build.wait() == 0, "Owned frontend build failed"
                vite = await asyncio.create_subprocess_exec(
                    "node", vite_cli, "preview", "--outDir", assets,
                    "--host", "127.0.0.1", "--port", str(port), "--strictPort",
                    cwd=frontend, env=env, stdout=log, stderr=log,
                )
                await wait_for_vite(vite, address)
            # Let Playwright finish its JSON report before the subprocess watchdog fires.
            async with asyncio.timeout(195):
                browser = await asyncio.create_subprocess_exec(
                    "node", str(frontend / "node_modules/@playwright/test/cli.js"),
                    "test", *browser_args,
                    cwd=frontend, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await browser.communicate()
            (tmp_path / "browser.json").write_bytes(stdout)
            (tmp_path / "browser.stderr.log").write_bytes(stderr)
            report = json.loads(stdout)
            outcomes = []
            for suite in report["suites"]:
                outcomes.extend(
                    f"{spec['title']} · {spec['tests'][0]['status']} · "
                    f"{sum(result['duration'] for result in spec['tests'][0]['results'])} ms"
                    for spec in suite["specs"]
                )
            print("\n".join(outcomes))
            assert not report["errors"], report["errors"]
            assert report["stats"]["skipped"] == 0, report["stats"]
            assert await quality_business_snapshot(owned) == expected_business
            assert outcomes, "No browser product gates executed"
            assert browser.returncode == 0, f"{report['stats']} · report {tmp_path / 'browser.json'}"
        finally:
            if browser is not None and browser.returncode is None:
                browser.kill()
                await browser.wait()
            for process in (vite, build):
                if process is not None:
                    await stop_vite(process)
            for credential in ("installation.secret", "admin.jwt"):
                (tmp_path / credential).unlink(missing_ok=True)
