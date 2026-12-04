from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.models.erp import ERPConnection, ERPSyncJob
from app.models.factory import Factory
from app.models.mes import MESConnection, MESSyncJob
from app.models.plm import PLMConnection, PLMSyncJob


@pytest.mark.asyncio
@pytest.mark.parametrize(("system", "connection_model", "job_model"), [
    ("erp", ERPConnection, ERPSyncJob),
    ("mes", MESConnection, MESSyncJob),
    ("plm", PLMConnection, PLMSyncJob),
])
async def test_connection_health_uses_scoped_sync_outcomes(
    admin_client, db, admin_user, default_factory, system, connection_model, job_model,
):
    def connection(name, factory_id=default_factory.id):
        return connection_model(
            name=name, connector_type="mock", product_line_code="DC-DC-100",
            created_by=admin_user.user_id, factory_id=factory_id,
        )

    other_factory = Factory(code=uuid4().hex[:12], name="Unscoped factory")
    db.add(other_factory)
    await db.flush()
    unknown, healthy, mixed = (connection(name) for name in ("Unknown", "Healthy", "Mixed"))
    hidden = connection("Other factory", other_factory.id)
    db.add_all([unknown, healthy, mixed, hidden])
    await db.flush()

    now = datetime.now(UTC)
    db.add_all([
        job_model(connection_id=healthy.connection_id, factory_id=default_factory.id,
                  data_type="first", status="completed", completed_at=now),
        job_model(connection_id=mixed.connection_id, factory_id=default_factory.id,
                  data_type="first", status="completed", completed_at=now),
        job_model(connection_id=mixed.connection_id, factory_id=default_factory.id,
                  data_type="second", status="failed", error_message="Timed out at example.test?token=private"),
        job_model(connection_id=unknown.connection_id, factory_id=other_factory.id,
                  data_type="first", status="failed", error_message="Out-of-scope"),
    ])
    await db.flush()

    response = await admin_client.get(f"/api/{system}/connections")
    assert response.status_code == 200
    assert "token=private" not in response.text
    by_name = {item["name"]: item["health"] for item in response.json()["items"]}
    assert by_name["Unknown"] == {"status": "unverified", "failure_reason": None}
    assert by_name["Healthy"] == {"status": "healthy", "failure_reason": None}
    assert by_name["Mixed"] == {"status": "failed", "failure_reason": "timeout"}
    assert "Other factory" not in by_name
