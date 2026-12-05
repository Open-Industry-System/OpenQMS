"""API contract tests for lateral diffusion decide/rerun (US-E2E-01.9 Task 5)."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_current_user, get_db, get_request_scope
from app.core.factory_scope import FactoryScope, ProductLineScope
from app.core.deps import RequestScope
from app.main import app
from app.models.capa_lateral_diffusion import CapaLateralDiffusionCheck
from app.schemas.capa_lateral_diffusion import LateralDecisionRequest
from app.services.capa_lateral_diffusion_service import _check_id_for
from tests.capa.test_lateral_diffusion_match import _make_capa, _make_pl, _seed_base

pytestmark = pytest.mark.requires_db


async def _auth_client(db, user, factory):
    async def _override_db():
        yield db

    async def _override_user():
        return user

    async def _override_scope():
        return RequestScope(
            user=user,
            factory_scope=FactoryScope(
                accessible_factory_ids=[factory.id],
                default_factory_id=factory.id,
            ),
            pl_scope=ProductLineScope(mode="ALL", codes=None),
            effective_factory_id=factory.id,
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_request_scope] = _override_scope
    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")
    return client


@pytest.mark.asyncio
async def test_decide_api_notify_and_409(db):
    factory, user = await _seed_base(db, "api1")
    # elevate role for EDIT if needed — admin-like role_key manager
    from app.models.role import RoleDefinition
    from app.core.permissions import Module, PermissionLevel
    from unittest.mock import AsyncMock, patch as _patch

    await _make_pl(db, "PL-SRC-API1", factory.id, product_type_code="TYPE-API1")
    await _make_pl(db, "PL-A-API1", factory.id, product_type_code="TYPE-API1")
    capa = await _make_capa(db, factory.id, user.user_id, "PL-SRC-API1")
    db.add(
        CapaLateralDiffusionCheck(
            check_id=_check_id_for(capa.report_id),
            capa_id=capa.report_id,
            factory_id=factory.id,
            source_product_line_code="PL-SRC-API1",
            source_product_type_code="TYPE-API1",
            similar_products=[
                {
                    "product_type_code": "TYPE-API1",
                    "hit_criteria": ["same_product_type"],
                    "suggestion_direction": "x",
                    "product_lines": [
                        {"code": "PL-A-API1", "factory_id": str(factory.id)}
                    ],
                    "evidence": {},
                }
            ],
            status="done",
            llm_status="done",
            truncated=False,
        )
    )
    await db.flush()

    client = await _auth_client(db, user, factory)
    try:
        with _patch(
            "app.api.capa.get_user_permission",
            new=AsyncMock(return_value=PermissionLevel.EDIT),
        ):
            r1 = await client.post(
                f"/api/capa/{capa.report_id}/lateral-diffusion/decide",
                json={"decision": "notify"},
            )
            assert r1.status_code == 200, r1.text
            body = r1.json()
            assert body["decision"] == "notified"

            r2 = await client.post(
                f"/api/capa/{capa.report_id}/lateral-diffusion/decide",
                json={"decision": "skip", "skip_reason": "x"},
            )
            assert r2.status_code == 409
    finally:
        app.dependency_overrides.clear()
        await client.aclose()


@pytest.mark.asyncio
async def test_decide_api_rejects_subset(db):
    factory, user = await _seed_base(db, "api2")
    client = await _auth_client(db, user, factory)
    try:
        from app.core.permissions import PermissionLevel
        from unittest.mock import AsyncMock, patch as _patch

        with _patch(
            "app.api.capa.get_user_permission",
            new=AsyncMock(return_value=PermissionLevel.EDIT),
        ):
            r = await client.post(
                f"/api/capa/{uuid.uuid4()}/lateral-diffusion/decide",
                json={"decision": "notify", "product_type_codes": ["T"]},
            )
            assert r.status_code == 422  # pydantic validation
    finally:
        app.dependency_overrides.clear()
        await client.aclose()


@pytest.mark.asyncio
async def test_decide_api_no_check_404(db):
    factory, user = await _seed_base(db, "api3")
    await _make_pl(db, "PL-SRC-API3", factory.id, product_type_code="TYPE-API3")
    capa = await _make_capa(db, factory.id, user.user_id, "PL-SRC-API3")
    client = await _auth_client(db, user, factory)
    try:
        from app.core.permissions import PermissionLevel
        from unittest.mock import AsyncMock, patch as _patch

        with _patch(
            "app.api.capa.get_user_permission",
            new=AsyncMock(return_value=PermissionLevel.EDIT),
        ):
            r = await client.post(
                f"/api/capa/{capa.report_id}/lateral-diffusion/decide",
                json={"decision": "notify"},
            )
            assert r.status_code == 404
    finally:
        app.dependency_overrides.clear()
        await client.aclose()


@pytest.mark.asyncio
async def test_advance_api_returns_422_blocked_lateral_stage(review_case, review_http_client, monkeypatch):
    """Real closure transaction: successful sink must roll back on lateral failure."""
    from app.models.product_line import ProductLine
    from app.models.knowledge_entry import KnowledgeEntry
    from app.services.agent.provider_adapter import ProviderClient, ProviderNotConfiguredError
    from tests.capa.test_capa_outcome_decision import expectation
    from sqlalchemy import delete

    async def client(db):
        return ProviderClient(provider="openai", client=object(), model="test-model")
    async def complete(pc, prompt, schema):
        assert "lesson_summary" in schema["properties"]
        return {"lesson_summary": "关闭验证摘要", "tags": ["关闭", "验证", "预防"]}
    monkeypatch.setattr("app.services.agent.provider_adapter.build_client", client)
    monkeypatch.setattr("app.services.agent.provider_adapter.complete_json", complete)
    monkeypatch.setattr("app.services.capa_lateral_diffusion_service.build_client",
        AsyncMock(side_effect=ProviderNotConfiguredError("no cfg")))
    line = "LAT" + uuid.uuid4().hex[:15]
    async with review_case.session_factory() as db:
        db.add(ProductLine(code=line, name="similar product", factory_id=review_case.factory_id,
            product_type_code=review_case.owned_ids["product_type_code"]))
        await db.commit()
    try:
        seen = await expectation(review_case)
        before = await review_case.snapshot()
        r = await review_http_client.post(f"/api/capa/{review_case.report_id}/advance",
            json={"target_state": "D8_CLOSURE", **seen})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["outcome"] == "blocked"
        assert r.json()["detail"]["stage"] == "lateral_diffusion"
        assert await review_case.snapshot() == before
        async with review_case.session_factory() as db:
            assert await db.scalar(select(KnowledgeEntry.entry_id).where(
                KnowledgeEntry.source_id == review_case.report_id)) is None
            assert await db.scalar(select(CapaLateralDiffusionCheck.check_id).where(
                CapaLateralDiffusionCheck.capa_id == review_case.report_id)) is None
    finally:
        async with review_case.session_factory() as db:
            await db.execute(delete(ProductLine).where(ProductLine.code == line))
            await db.commit()


@pytest.mark.asyncio
async def test_manual_lateral_projects_authorized_criteria_and_rechecks_after_matching(r6_case, monkeypatch):
    from sqlalchemy import update
    from app.models.audit import AuditLog
    from app.models.capa import CAPAEightD
    from app.models.role import RolePermission
    from app.services import capa_lateral_diffusion_service as lateral

    case = r6_case
    actor = case.actor('edit')
    async with case.session() as db:
        await db.execute(update(CAPAEightD).where(CAPAEightD.report_id == case.report_id)
            .values(status='D8_APPROVAL_PENDING'))
        await db.execute(update(RolePermission).where(
            RolePermission.role_id == actor.role_id, RolePermission.module == 'capa'
        ).values(permission_level=4))
        await db.commit()

    hit = {
        'product_type_code': 'visible-type',
        'product_line_code': case.source_b.product_line_code,
        'factory_id': str(case.factory_id),
        'hit_criteria': ['same_product_type', 'shared_fmea_mode', 'shared_control_plan'],
        'evidence': {'shared_fmea_mode': [{'matched_text': 'RAW-MATCHED-NODE'}]},
    }
    outside = {
        **hit, 'product_line_code': case.outside_source.product_line_code,
        'factory_id': str(case.outside_factory_id),
    }

    async def match(*_args):
        return [hit, outside]

    monkeypatch.setattr(lateral, 'match_criteria', match)
    url = f'/api/capa/{case.report_id}/lateral-diffusion/manual-assessment'
    listed = await actor.client.get(url)
    assert listed.status_code == 200, listed.text
    assert listed.json()['items'] == [{
        'product_type_code': hit['product_type_code'],
        'product_line_code': hit['product_line_code'],
        'hit_criteria': ['same_product_type', 'shared_fmea_mode'],
    }]

    async def match_then_revoke(*args):
        result = await match(*args)
        await actor.revoke('source_b')
        return result

    monkeypatch.setattr(lateral, 'match_criteria', match_then_revoke)
    submission = {
        'product_type_code': hit['product_type_code'], 'product_line_code': hit['product_line_code'],
        'hit_criteria': ['same_product_type'], 'status': 'evaluated', 'decision': 'notify',
        'reason': 'verify related products', 'responsible_user_id': str(actor.user_id),
        'follow_up_action': 'review containment documents', 'evidence_refs': ['approved-checklist'],
    }
    response = await actor.client.post(url, json={'assessments': [submission]})
    assert response.status_code == 400, response.text
    async with case.session() as db:
        report = await db.get(CAPAEightD, case.report_id)
        assert 'lateral_assessments' not in (report.gate_evidence or {})
        assert await db.scalar(select(AuditLog.log_id).where(
            AuditLog.record_id == case.report_id, AuditLog.action == 'LATERAL_MANUAL_ASSESSMENT'
        )) is None
