"""Exercise the real IQC role, factory, product line and material boundaries."""
from uuid import UUID, uuid4

import pytest

from app.core.permissions import Module, PermissionLevel
from app.models.iqc_aql_config import IqcAqlConfig
from app.models.product_line import ProductLine
from app.models.role import RolePermission
from app.services.iqc_aql_service import AqlConfigManager
from tests.iqc_gates.conftest import add_actor, token_headers

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]
CONFIG = "/api/iqc/aql-config"
TEMPLATES = "/api/iqc/templates"


async def admin(case, code, *, group=False):
    line = await case.db.get(ProductLine, code)
    actor = await add_actor(case.db, "config-admin", PermissionLevel.ADMIN, line)
    if group:
        case.db.add(RolePermission(role_id=actor.role_id, module=Module.GROUP,
                                   permission_level=PermissionLevel.ADMIN))
        await case.db.flush()
    return token_headers(actor)


async def test_aql_config_requires_exact_line_and_group_for_global_operations(iqc_case):
    c = iqc_case
    local = await admin(c, c.product_line_code)
    group = await admin(c, c.product_line_code, group=True)
    line = {"product_line_code": c.product_line_code}
    key = "ppm_threshold_high"
    endpoint = f"{CONFIG}/{key}"
    payload = {"config_value": "6500"}
    for code in (c.other_line_code, c.other_factory_line_code):
        denied = await c.api.put(endpoint, params={"product_line_code": code}, headers=local, json=payload)
        assert denied.status_code in {403, 404}
    assert (await c.api.put(endpoint, headers=local, json=payload)).status_code == 403
    assert (await c.api.post(CONFIG + "/reset", headers=local)).status_code == 403
    assert (await c.api.put(endpoint, headers=c.manager, params=line, json=payload)).status_code == 403
    assert (await c.api.put(endpoint, headers=group, params={"factory_id": c.factory_id}, json=payload)).status_code == 403
    default = await c.api.put(endpoint, headers=group, json=payload)
    assert default.status_code == 200, default.text
    assert default.json()["factory_id"] is None and default.json()["product_line_code"] is None
    override = await c.api.put(endpoint, headers=local, params=line, json={"config_value": "6200"})
    assert override.status_code == 200, override.text
    assert override.json()["factory_id"] == c.factory_id
    assert (await c.api.get(CONFIG, headers=local)).json() == [override.json()]
    for headers in (c.other_line, c.other_factory):
        assert (await c.api.get(CONFIG, headers=headers)).json() == []
    for factory, value in ((c.factory_id, 6200), (c.other_factory_id, 6500)):
        assert await AqlConfigManager.get_float(
            c.db, key, c.product_line_code, factory_id=UUID(factory)) == value
    reset = await c.api.post(CONFIG + "/reset", headers=group)
    assert reset.status_code == 200, reset.text
    assert all(row["factory_id"] is None for row in reset.json())
    assert (await c.api.get(CONFIG, headers=local)).json() == [override.json()]


async def test_invalid_and_locked_aql_configuration_cannot_be_saved(iqc_case):
    c = iqc_case
    local = await admin(c, c.product_line_code)
    line = {"product_line_code": c.product_line_code}
    for key, value in (("unknown", "1"), ("ppm_threshold_low", "-1"), ("ppm_threshold_high", "inf"),
                       ("ppm_threshold_high", "1000001"), ("min_aql_default", "NaN"),
                       ("default_aql_fallback", "1.234"), ("recommendation_expiry_days", "0"),
                       ("safety_defect_freeze_days", "99999999999"), ("default_inspection_level", "IV")):
        reply = await c.api.put(f"{CONFIG}/{key}", headers=local, params=line, json={"config_value": value})
        assert reply.status_code == 400, reply.text
    key = "safety_defect_freeze_days"
    c.db.add(IqcAqlConfig(config_key=key, config_value="90", value_type="int", is_editable=False,
                         factory_id=UUID(c.factory_id), product_line_code=c.product_line_code))
    await c.db.flush()
    denied = await c.api.put(f"{CONFIG}/{key}", headers=local, params=line, json={"config_value": "1"})
    assert denied.status_code == 403
    assert (await c.api.get(CONFIG, headers=local)).json()[0]["config_value"] == "90"


async def test_template_lists_reads_writes_and_deletes_follow_the_material(iqc_case):
    c = iqc_case
    local = await admin(c, c.product_line_code)
    body = {"template_name": "Inspection", "material_id": c.material_id,
            "items": [{"category": "Gauge", "item_name": "Thickness"}]}
    created = await c.api.post(TEMPLATES, json=body, headers=local)
    assert created.status_code == 200, created.text
    url = TEMPLATES + "/" + created.json()["template_id"]
    for code in (c.other_line_code, c.other_factory_line_code):
        outside = await admin(c, code)
        for params in ({}, {"material_id": c.material_id}):
            listing = await c.api.get(TEMPLATES, headers=outside, params=params)
            assert listing.json()["total"] == 0 and not listing.json()["items"]
        assert (await c.api.get(url, headers=outside)).status_code == 404
        assert (await c.api.post(TEMPLATES, headers=outside, json=body)).status_code == 404
        assert (await c.api.put(url, headers=outside, json=body)).status_code == 404
        assert (await c.api.delete(url, headers=outside)).status_code == 404
    moved = await c.api.put(url, headers=local, json=dict(body, material_id=str(uuid4())))
    assert moved.status_code == 400
    assert (await c.api.get(TEMPLATES, headers=local)).json()["total"] == 1
    assert (await c.api.get(url, headers=local)).json()["is_active"]
    updated = await c.api.put(url, headers=local, json=body)
    assert updated.status_code == 200 and updated.json()["version"] == 2, updated.text
    assert (await c.api.delete(url, headers=local)).status_code == 200
