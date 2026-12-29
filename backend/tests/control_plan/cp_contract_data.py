"""PV-42 Control Plan fixture with factory-scoped users and real API requests."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.deps import get_db
from app.core.permissions import PermissionLevel
from app.main import app
from app.models.audit import AuditLog
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.control_plan_version import ControlPlanVersion
from app.models.factory import Factory
from app.models.product_line import ProductLine
from app.models.role import RoleDefinition, RolePermission, UserProductLine
from app.models.user import User
from app.schemas.control_plan import ControlPlanItemResponse
from app.services import control_plan_service
from app.services.version_service import create_cp_version
from tests.session_tokens import employee_token, seed_employee_session


def plan_items():
    return [
        {
            "step_no": "OP20",
            "process_name": "密封圈装配",
            "equipment": "到位检具",
            "characteristic_no": "SC-20",
            "product_characteristic": "密封圈装配到位",
            "special_class": "SC",
            "specification_tolerance": "整圈正确入槽",
            "evaluation_method": "到位检具检查",
            "sample_size": "1 件",
            "sample_frequency": "逐件",
            "control_method": "确认整圈入槽后放行",
            "reaction_plan": "不到位时暂停装配，隔离上次合格确认以来的产品，通知班组长，质量复核后恢复",
            "source_fmea_node_id": "op20",
            "sort_order": 0,
        },
        {
            "step_no": "OP20",
            "process_name": "密封圈装配",
            "equipment": "导向工装",
            "characteristic_no": "PC-20",
            "process_characteristic": "导向套定位间隙",
            "specification_tolerance": "≤ 0.10 mm",
            "evaluation_method": "塞规检查",
            "sample_size": "1 次",
            "sample_frequency": "换班及换工装后",
            "control_method": "确认间隙合格后启用工装",
            "reaction_plan": "间隙超限、过程失稳或能力不足时停用工装并隔离受影响批次，通知设备和质量，调整复核后恢复",
            "source_fmea_node_id": "op20",
            "sort_order": 1,
        },
    ]


@pytest.fixture
async def lines(db, default_factory):
    other = Factory(code=f"CPF-{uuid4().hex[:8]}", name="其他工厂")
    db.add(other)
    await db.flush()
    result = {
        scope: ProductLine(code=f"CP-{uuid4().hex[:8]}", name=scope, factory_id=factory.id)
        for scope, factory in [
            ("pump", default_factory),
            ("other_line", default_factory),
            ("other_plant", other),
        ]
    }
    db.add_all(result.values())
    await db.flush()
    return result


@pytest.fixture
async def actors(db, lines):
    result = {}
    for actor, permission, scope in [
        ("viewer", PermissionLevel.VIEW, "pump"),
        ("engineer", PermissionLevel.EDIT, "pump"),
        ("colleague", PermissionLevel.EDIT, "pump"),
        ("manager", PermissionLevel.APPROVE, "pump"),
        ("outsider", PermissionLevel.EDIT, "other_line"),
    ]:
        role = RoleDefinition(role_key=f"cp-{actor}-{uuid4().hex[:6]}", name_zh=actor, name_en=actor)
        db.add(role)
        await db.flush()
        db.add_all(
            [
                RolePermission(role_id=role.id, module=module, permission_level=permission)
                for module in ("planning", "fmea")
            ]
        )
        user = User(
            username=role.role_key,
            role_id=role.id,
            legacy_role="viewer",
            password_hash="unused",
            factory_id=lines[scope].factory_id,
        )
        db.add(user)
        await db.flush()
        await seed_employee_session(db, user)
        db.add(UserProductLine(user_id=user.user_id, product_line_code=lines[scope].code))
        result[actor] = user
    await db.flush()
    return result


@pytest.fixture
async def request_as(db, actors, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)

    async def suppress_detached_validation(*_args, **_kwargs):
        # Detached jobs open their own database session. Tests call manual validation
        # through the API when needed and roll back all their data in one session.
        return None

    monkeypatch.setattr(control_plan_service, "_run_validation_background", suppress_detached_validation)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:

        async def send(actor, method, path, *, claims=None, headers=None, **kwargs):
            token = employee_token({"sub": str(actors[actor].user_id), **(claims or {})})
            return await client.request(
                method,
                f"/api{path}",
                headers={"Authorization": f"Bearer {token}", **(headers or {})},
                **kwargs,
            )

        yield send


@pytest.fixture
async def make_plan(db, lines, actors):
    async def create(
        scope="pump",
        status="draft",
        *,
        items=None,
        fmea_ref_id=None,
        source_fmea_version_id=None,
        **header_overrides,
    ):
        line = lines[scope]
        header = {
            "title": "PV-42 泵体装配",
            "document_no": f"CP-PV42-{uuid4().hex[:8]}",
            "part_no": "PV-42",
            "part_name": "泵体",
            "drawing_rev": "B",
            "phase": "production",
            "org_factory": "苏州工厂",
            "core_group": "工艺、质量、生产",
            "contact_info": "工艺质量负责人 林艳",
            **header_overrides,
        }
        plan = ControlPlan(
            **header,
            status=status,
            factory_id=line.factory_id,
            product_line_code=line.code,
            created_by=actors["engineer"].user_id,
            fmea_ref_id=fmea_ref_id,
            source_fmea_version_id=source_fmea_version_id,
        )
        plan.items = [
            ControlPlanItem(factory_id=line.factory_id, **item) for item in (plan_items() if items is None else items)
        ]
        if status == "approved":
            plan.approved_by = actors["manager"].user_id
            plan.approved_at = datetime.now(UTC)
        db.add(plan)
        await db.flush()
        if status == "approved":
            await create_cp_version(db, plan, "approve", "批准 V1", plan.approved_by)
        return plan

    return create


def body(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


async def saved_state(db, plan):
    await db.refresh(plan)
    items = await db.scalars(
        select(ControlPlanItem).where(ControlPlanItem.cp_id == plan.cp_id).order_by(ControlPlanItem.item_id),
    )
    versions = await db.scalars(
        select(ControlPlanVersion.version_id).where(ControlPlanVersion.cp_id == plan.cp_id),
    )
    audit_ids = await db.scalars(select(AuditLog.log_id).where(AuditLog.record_id == plan.cp_id))
    return (
        plan.status,
        plan.title,
        plan.lock_version,
        plan.version,
        plan.approved_by,
        plan.approved_at,
        plan.fmea_ref_id,
        plan.source_fmea_version_id,
        plan.sync_pending,
        [ControlPlanItemResponse.model_validate(item).model_dump() for item in items],
        set(versions),
        set(audit_ids),
    )
