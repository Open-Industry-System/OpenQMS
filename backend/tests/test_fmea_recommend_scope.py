import os

os.environ.setdefault("SECRET_KEY", "test-secret-key")

import uuid
from unittest.mock import patch

import pytest

from app.core.permissions import PermissionLevel
from app.models.fmea import FMEADocument
from app.schemas.recommendation import RecommendRequest
from app.services.product_line_service import create_product_line
from app.services.product_type_service import create_product_type
from app.services.recommendation_service import RecommendationService


@pytest.mark.asyncio
async def test_recommend_current_product_type_passes_sibling_codes(db, default_factory, admin_user, request_scope_all):
    """current_product_type scope must pass the sibling product line codes of the same product type through to the graph repo.

    Uses unique PT-* codes (the admin_user fixture pre-creates DC-DC-100)
    and a fake graph_repo capturing kwargs to assert the product_line_codes set.
    """
    # Seed a product type + two sibling product lines under POWER
    await create_product_type(db, "POWER", "Power supplies", None, admin_user.user_id)
    await create_product_line(db, "PT-DC-100", "DC-DC 100W", factory_id=default_factory.id, product_type_code="POWER")
    await create_product_line(db, "PT-AC-200", "AC-DC 200W", factory_id=default_factory.id, product_type_code="POWER")

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(),
        document_no="PFMEA-PT-1",
        title="PT test",
        fmea_type="PFMEA",
        product_line_code="PT-DC-100",
        status="draft",
        version=1,
        graph_data={"nodes": [], "edges": []},
        lock_version=1,
        factory_id=default_factory.id,
        created_by=admin_user.user_id,
    )
    db.add(fmea)
    await db.commit()

    captured: dict = {}

    class _FakeRepo:
        async def find_similar_nodes_advanced(self, **kwargs):
            captured.update(kwargs)
            return []

    fake_repo = _FakeRepo()

    service = RecommendationService(db=db, graph_repo=fake_repo)
    req = RecommendRequest(
        trigger_type="failure_mode",
        context={"function_description": "Acquire cell voltage"},
        scope="current_product_type",
    )
    # Admin's KG VIEW permission is normally migration-seeded (029_knowledge_graph_permissions);
    # destructive tests that drop_all+create_all wipe that row, so establish the precondition
    # explicitly rather than depend on seed data surviving.
    with patch("app.core.permissions.get_user_permission", return_value=PermissionLevel.VIEW):
        await service.recommend(fmea.fmea_id, req, admin_user, request_scope_all, tenant_schema="public")

    assert set(captured["product_line_codes"]) == {"PT-DC-100", "PT-AC-200"}
    # scope/product_line_code kwargs must NOT be passed (unified signature)
    assert "scope" not in captured
    assert "product_line_code" not in captured


@pytest.mark.asyncio
async def test_recommend_no_kg_current_product_type_downgrades_to_current_product_line(db, default_factory, admin_user, request_scope_all):
    """No KG VIEW permission + scope=current_product_type -> forced downgrade to current_product_line.

    A fake graph_repo captures the product_line_codes passed to find_similar_nodes_advanced;
    it must contain only the current product line PT-DC-100 (not the sibling PT-AC-200).
    """
    await create_product_type(db, "POWER", "Power supplies", None, admin_user.user_id)
    await create_product_line(db, "PT-DC-100", "DC-DC 100W", factory_id=default_factory.id, product_type_code="POWER")
    await create_product_line(db, "PT-AC-200", "AC-DC 200W", factory_id=default_factory.id, product_type_code="POWER")

    fmea = FMEADocument(
        fmea_id=uuid.uuid4(),
        document_no="PFMEA-PT-2",
        title="PT no-KG test",
        fmea_type="PFMEA",
        product_line_code="PT-DC-100",
        status="draft",
        version=1,
        graph_data={"nodes": [], "edges": []},
        lock_version=1,
        factory_id=default_factory.id,
        created_by=admin_user.user_id,
    )
    db.add(fmea)
    await db.commit()

    captured: dict = {}

    class _FakeRepo:
        async def find_similar_nodes_advanced(self, **kwargs):
            captured.update(kwargs)
            return []

    fake_repo = _FakeRepo()
    service = RecommendationService(db=db, graph_repo=fake_repo)
    req = RecommendRequest(
        trigger_type="failure_mode",
        context={"function_description": "Acquire cell voltage"},
        scope="current_product_type",
    )

    with patch("app.core.permissions.get_user_permission", return_value=PermissionLevel.NONE):
        await service.recommend(fmea.fmea_id, req, admin_user, request_scope_all, tenant_schema="public")

    assert captured.get("product_line_codes") == ["PT-DC-100"]
    assert "scope" not in captured
    assert "product_line_code" not in captured