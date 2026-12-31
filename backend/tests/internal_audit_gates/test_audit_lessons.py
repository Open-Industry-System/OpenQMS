"""Audit lesson access through real HTTP, pgvector and retained cache entries."""
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, text, update

from app.config import settings
from app.core.permissions import Module, PermissionLevel
from app.main import app
from app.models.fmea import FMEADocument
from app.models.role import RolePermission
from app.models.user import User
from app.services.retriever_executions import run_retrievers

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


class Embedding:
    async def embed(self, texts):
        return [[0.01] * settings.EMBEDDING_DIMENSIONS for _ in texts]


async def seed(case, marker, **kwargs):
    plan = await case.add_plan(**kwargs)
    finding = await case.add_finding(plan, status="closed", corrective_action=marker)
    await case.db.execute(text("""
        INSERT INTO document_embeddings
          (id, entity_type, entity_id, entity_field, chunk_text, product_line_code, factory_id, embedding_model, embedding)
        VALUES (:id, 'audit_finding', :finding, 'corrective_action', :marker, :line, :factory, 'test', CAST(:v AS vector))
    """), dict(id=uuid4(), finding=finding.finding_id, marker=marker, line=plan.product_line_code,
               factory=plan.factory_id, v=str((await Embedding().embed([""]))[0])))
    return finding


async def grant_target(case):
    user = await case.db.get(User, case.engineer_id)
    case.db.add(RolePermission(role_id=user.role_id, module=Module.FMEA, permission_level=PermissionLevel.VIEW))
    target = FMEADocument(fmea_id=uuid4(), document_no=f"PF-{uuid4().hex[:8]}", title="assembly",
        product_line_code=case.product_line_code, factory_id=UUID(case.factory_id), fmea_type="PFMEA",
        status="draft", graph_data={"nodes": [], "edges": []}, version=1, created_by=user.user_id)
    case.db.add(target)
    await case.db.flush()
    return user, target


@pytest.mark.parametrize("kind", ["fmea", "capa"])
async def test_audit_lessons_check_category_role_and_cached_source(ia_case, monkeypatch, kind):
    case = ia_case
    user, target = await grant_target(case)
    monkeypatch.setattr(app.state, "embedding_provider", Embedding(), raising=False)
    finding = await seed(case, "ALLOWED-AUDIT")
    await seed(case, "CUSTOMER-ONLY", audit_category="customer")
    await seed(case, "OTHER-LINE", product_line_code=case.other_line_code)
    await seed(case, "OTHER-FACTORY", factory_id=UUID(case.other_factory_id),
               product_line_code=case.other_factory_line_code)
    doc_id = target.fmea_id if kind == "fmea" else (await case.add_capa()).report_id
    url = f"/api/{kind}/{doc_id}/lessons-learned"

    async def lessons():
        result = await case.api.post(url, headers=case.engineer, json={"problem_description": "assembly"})
        assert result.status_code == 200, result.text
        return result

    initial = await lessons()
    assert "ALLOWED-AUDIT" in initial.text
    assert all(item not in initial.text for item in ("CUSTOMER-ONLY", "OTHER-LINE", "OTHER-FACTORY"))
    cached = await lessons()
    assert cached.json()["cached"] and "ALLOWED-AUDIT" in cached.text
    assert "_audit_binding" not in cached.text
    role = update(RolePermission).where(RolePermission.role_id == user.role_id, RolePermission.module == Module.AUDIT)
    await case.db.execute(role.values(permission_level=0))
    assert "ALLOWED-AUDIT" not in (await lessons()).text
    await case.db.execute(role.values(permission_level=PermissionLevel.VIEW))
    assert "ALLOWED-AUDIT" in (await lessons()).text
    finding.status = "open"
    await case.db.flush()
    assert "ALLOWED-AUDIT" not in (await lessons()).text
    finding.status = "closed"
    await case.db.execute(delete(RolePermission).where(
        RolePermission.role_id == user.role_id, RolePermission.module == Module.AUDIT))
    await case.db.flush()
    denied = await lessons()
    assert "ALLOWED-AUDIT" not in denied.text and str(finding.finding_id) not in denied.text


async def test_retriever_binds_audit_source_until_delivery(ia_case):
    from app.services.capa_d4_material import require_legacy_candidate_bindings

    case = ia_case
    actor, target = await grant_target(case)
    await seed(case, "RETRIEVER-AUDIT")
    await seed(case, "OTHER-FACTORY", factory_id=UUID(case.other_factory_id),
               product_line_code=case.other_factory_line_code)
    params = dict(query_text="assembly", user_product_lines=None, fmea_id=target.fmea_id,
                  fmea_type="PFMEA", product_line_code=case.product_line_code, user=actor)
    parents = []
    _, suggestions = await run_retrievers(case.db, Embedding(), **params, source_bindings=parents)
    assert "RETRIEVER-AUDIT" in str(suggestions) and "OTHER-FACTORY" not in str(suggestions)
    await case.db.execute(update(RolePermission).where(RolePermission.role_id == actor.role_id,
        RolePermission.module == Module.AUDIT).values(permission_level=0))
    with pytest.raises(PermissionError):
        await require_legacy_candidate_bindings(case.db, parents, actor=actor)
    _, denied = await run_retrievers(case.db, Embedding(), **params)
    assert "RETRIEVER-AUDIT" not in str(denied)
