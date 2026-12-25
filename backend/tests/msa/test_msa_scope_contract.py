"""Factory and product-line authorization for non-GR&R MSA studies."""
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from app.core.deps import get_request_scope
from app.core.factory_scope import ProductLineScope
from app.main import app
from app.models.attribute import AttributeStudy
from app.models.gauge import Gauge
from app.models.linearity import LinearityStudy
from app.models.product_line import ProductLine
from app.models.stability import StabilityStudy

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]


@pytest.mark.parametrize("kind,model", [
    ("linearity", LinearityStudy), ("stability", StabilityStudy), ("attribute", AttributeStudy),
])
async def test_study_object_scope_follows_live_row(admin_client, db, default_factory, admin_user, kind, model):
    scope = app.dependency_overrides[get_request_scope]()
    lines = [ProductLine(code=uuid4().hex[:10], factory_id=default_factory.id, name=name) for name in ("A", "B")]
    db.add_all(lines)
    await db.flush()
    a, b = (line.code for line in lines)
    gauge = Gauge(gauge_no=uuid4().hex, name="B", product_line_code=b,
                  created_by=admin_user.user_id, factory_id=default_factory.id)
    db.add(gauge)
    await db.flush()
    base = f"/api/msa/{kind}"
    body = {"title": "Scoped study", "characteristic_name": "Length"}
    scope.pl_scope = ProductLineScope("EXPLICIT", [a, b])
    assert (await admin_client.post(base, json=body)).status_code == 403
    scope.pl_scope = ProductLineScope("EXPLICIT", [a])
    assert (await admin_client.post(base, json={**body, "product_line_code": b})).status_code == 403
    assert (await admin_client.post(base, json={**body, "gauge_id": str(gauge.gauge_id)})).status_code == 403
    response = await admin_client.post(base, json=body)
    assert response.status_code == 200 and response.json()["product_line_code"] == a
    key = response.json()["study_id"]
    url = f"{base}/{key}"
    assert (await admin_client.get(url)).status_code == 200
    assert (await admin_client.put(url, json={"title": "Allowed"})).status_code == 200
    assert (await admin_client.put(url, json={"gauge_id": str(gauge.gauge_id)})).status_code == 400
    assert (await admin_client.get(url + "/measurements")).status_code == 200
    # Keep a stale in-scope identity in the session. Mutation must re-query
    # the live row under the scope predicate and row lock.
    study = await db.get(model, UUID(key))
    await db.execute(update(model).where(model.study_id == study.study_id).values(
        product_line_code=b,
    ).execution_options(synchronize_session=False))
    assert study.product_line_code == a
    for mode, codes in (("EXPLICIT", [a]), ("NONE", None)):
        scope.pl_scope = ProductLineScope(mode, codes)
        for path in (base, "/api/msa/studies"):
            assert key not in {item["study_id"] for item in (await admin_client.get(path)).json()["items"]}
        for method, suffix, data in (
            ("get", "", None), ("put", "", {"title": "Denied"}), ("get", "/measurements", None),
            ("post", "/measurements", {"measurements": []}), ("post", "/compute", None),
            ("get", "/result", None), ("post", "/complete", None), ("delete", "", None),
        ):
            denied = await admin_client.request(method, url + suffix, json=data)
            assert denied.status_code == 404, (method, suffix, denied.text)
    scope.pl_scope = ProductLineScope("EXPLICIT", [b])
    allowed = (await admin_client.get(url)).json()
    assert allowed["title"] == "Allowed" and allowed["product_line_code"] == b and allowed["gauge_id"] is None
    assert (await admin_client.delete(url)).status_code == 200
