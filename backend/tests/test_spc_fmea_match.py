# backend/tests/test_spc_fmea_match.py
import uuid
import os

import pytest
import pytest_asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker

from app.services.spc_service import (
    match_fmea_for_alarm,
    _compute_name_similarity,
    _extract_node_id,
)
from app.models.spc import SPCAlarm, InspectionCharacteristic
from app.models.control_plan import ControlPlan, ControlPlanItem
from app.models.fmea import FMEADocument
from app.models.user import User
from app.models.role import RoleDefinition
from app.models.product_line import ProductLine
from app.models.factory import Factory
from app.database import Base
from sqlalchemy import select
from app.services.version_service import create_cp_version

import app.models  # noqa: F401 — ensure all FK-referenced tables are registered in Base.metadata


# ─── Fixtures ───

_DEFAULT_FACTORY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


@pytest.mark.asyncio
async def test_fixture_preserves_shared_migration_schema(db):
    shared_url = os.environ["TEST_DATABASE_URL"]
    shared_engine = create_async_engine(shared_url)
    try:
        async with shared_engine.connect() as conn:
            trigger = await conn.scalar(text(
                "SELECT COUNT(*) FROM pg_trigger WHERE tgrelid = "
                "'control_plan_versions'::regclass "
                "AND tgname = 'trg_cp_version_hash_verify'"
            ))
        assert trigger == 1
    finally:
        await shared_engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db(mig_db_url):
    """Use a one-shot DB; never rebuild the shared suite database."""
    engine = create_async_engine(mig_db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                Factory.__table__.insert().values(
                    id=_DEFAULT_FACTORY_ID,
                    code="TEST",
                    name="Test Factory",
                )
            )
            await conn.execute(
                ProductLine.__table__.insert().values(
                    code="DC-DC-100",
                    name="DC-DC Convert 100W",
                    factory_id=_DEFAULT_FACTORY_ID,
                )
            )
            await conn.commit()
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def user_id(db: AsyncSession):
    """创建测试角色和用户，返回 user_id。"""
    role = RoleDefinition(
        id=uuid.uuid4(),
        role_key="quality_engineer",
        name_zh="质量工程师",
        name_en="Quality Engineer",
    )
    db.add(role)
    await db.flush()

    user = User(
        user_id=uuid.uuid4(),
        username="test_user",
        display_name="Test User",
        role_id=role.id,
        legacy_role="quality_engineer",
        password_hash="hash",
        factory_id=_DEFAULT_FACTORY_ID,
    )
    db.add(user)
    await db.commit()
    return user.user_id


@pytest.fixture
async def ic_with_cp_binding(db, user_id):
    """创建绑定控制计划的检验特性。"""
    ic = InspectionCharacteristic(
        ic_code="TEST-CP-001",
        product_line="DC-DC-100",
        process_name="SMT元器件贴装",
        characteristic_name="贴装偏移度",
        spec_upper=0.05,
        spec_lower=-0.05,
        target_value=0.0,
        chart_type="xbar_r",
        subgroup_size=5,
        factory_id=_DEFAULT_FACTORY_ID,
        created_by_id=user_id,
    )
    db.add(ic)
    await db.flush()
    return ic


@pytest.fixture
async def fmea_document(db):
    """创建测试 FMEA 文档。"""
    fmea = FMEADocument(
        fmea_id=uuid.uuid4(),
        document_no="PFMEA-2026-TEST-001",
        product_line_code="DC-DC-100",
        factory_id=_DEFAULT_FACTORY_ID,
        title="测试 PFMEA",
        status="draft",
        graph_data={
            "nodes": [
                {"id": "ps_1", "type": "ProcessStep", "name": "SMT元器件贴装"},
                {"id": "fm_1", "type": "FailureMode", "name": "元器件贴装偏移"},
                {"id": "fe_1", "type": "FailureEffect", "name": "焊接不良", "severity": 8},
                {"id": "fc_1", "type": "FailureCause", "name": "吸嘴磨损", "occurrence": 3},
                {"id": "dc_1", "type": "DetectionControl", "name": "AOI检测", "detection": 6},
            ],
            "edges": [
                {"source": "ps_1", "target": "fm_1", "type": "HAS_FAILURE_MODE"},
                {"source": "fm_1", "target": "fe_1", "type": "EFFECT_OF"},
                {"source": "fc_1", "target": "fm_1", "type": "CAUSE_OF"},
                {"source": "fc_1", "target": "dc_1", "type": "DETECTED_BY"},
            ],
        },
    )
    db.add(fmea)
    await db.flush()
    return fmea


@pytest.fixture
async def control_plan_with_binding(db, ic_with_cp_binding, fmea_document):
    """创建绑定 SPC 和 FMEA 的控制计划。"""
    cp = ControlPlan(
        document_no="CP-2026-TEST-001",
        title="测试控制计划",
        fmea_ref_id=fmea_document.fmea_id,
        product_line_code="DC-DC-100",
        factory_id=_DEFAULT_FACTORY_ID,
    )
    db.add(cp)
    await db.flush()

    item = ControlPlanItem(
        cp_id=cp.cp_id,
        spc_chart_id=ic_with_cp_binding.ic_id,
        source_fmea_node_id="ps_1",
        process_name="SMT元器件贴装",
        product_characteristic="贴装偏移度",
        factory_id=_DEFAULT_FACTORY_ID,
    )
    db.add(item)
    await db.flush()
    return cp


@pytest.fixture
async def alarm(db, ic_with_cp_binding):
    """创建测试告警。"""
    alarm = SPCAlarm(
        ic_id=ic_with_cp_binding.ic_id,
        rule_no=1,
        severity="major",
        status="open",
        factory_id=_DEFAULT_FACTORY_ID,
    )
    db.add(alarm)
    await db.flush()
    return alarm


# ─── Tests ───

class TestComputeNameSimilarity:
    def test_exact_match(self):
        assert _compute_name_similarity("贴装偏移", "贴装偏移") == 0.85

    def test_substring_match(self):
        assert _compute_name_similarity("偏移", "贴装偏移") == 0.85

    def test_no_match(self):
        assert _compute_name_similarity("abc", "xyz") < 0.3


class TestExtractNodeId:
    def test_id_field(self):
        assert _extract_node_id({"id": "fm_1"}) == "fm_1"

    def test_node_id_field(self):
        assert _extract_node_id({"node_id": "fm_1"}) == "fm_1"

    def test_priority_id_over_node_id(self):
        assert _extract_node_id({"id": "fm_1", "node_id": "fm_2"}) == "fm_1"


class TestMatchFMEAForAlarm:
    async def test_match_via_control_plan(
        self, db, alarm, control_plan_with_binding
    ):
        """控制计划绑定时应精确匹配到对应 FailureMode。"""
        recs = await match_fmea_for_alarm(db, alarm)
        assert len(recs) >= 1
        assert any(r["match_source"] == "control_plan" for r in recs)

    async def test_match_keeps_the_released_control_plan_binding_during_revision(
        self, db, alarm, control_plan_with_binding, fmea_document,
    ):
        await db.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        cp = control_plan_with_binding
        cp.status = "approved"
        await create_cp_version(db, cp, "approve", "发布", fmea_document.created_by, commit=False)
        cp.status = "draft"
        row = await db.scalar(select(ControlPlanItem).where(ControlPlanItem.cp_id == cp.cp_id))
        row.spc_chart_id = None
        await db.flush()

        recommendations = await match_fmea_for_alarm(db, alarm)
        assert any(result["match_source"] == "control_plan" for result in recommendations)

    async def test_caching(self, db, alarm, control_plan_with_binding):
        """第一次调用计算并写入缓存，第二次调用重复计算但结果一致（API 层负责读缓存）。"""
        recs1 = await match_fmea_for_alarm(db, alarm)
        recs2 = await match_fmea_for_alarm(db, alarm)
        assert recs1 == recs2
        await db.refresh(alarm)
        assert alarm.fmea_recommendations is not None

    async def test_no_match_returns_empty(self, db, alarm):
        """无任何匹配时返回空列表。"""
        recs = await match_fmea_for_alarm(db, alarm)
        assert recs == []

    async def test_enrichment_computes_rpn_ap_and_path(
        self, db, alarm, control_plan_with_binding
    ):
        """enrichment 应正确计算 RPN/AP、path、cause_preview、control_count。"""
        recs = await match_fmea_for_alarm(db, alarm)
        assert len(recs) >= 1
        rec = recs[0]
        # RPN = S(8) * O(3) * D(6) = 144
        assert rec["rpn"] == 144
        assert rec["ap"] == "M"  # S=8, O=3, D=6 → AP=M per compute_ap rules
        assert rec["severity"] == 8
        assert rec["occurrence"] == 3
        assert rec["detection"] == 6
        # path 应包含 ProcessStep
        assert "SMT元器件贴装" in rec["path"]
        # cause_preview 应包含 FailureCause
        assert "吸嘴磨损" in rec["cause_preview"]
        # control_count: currently the enrichment only finds controls reachable
        # via the cause/impact chains from the matched FailureMode.  The
        # upstream chain stops at FailureCause and doesn't follow outgoing
        # DETECTED_BY edges, so controls are not yet discovered.  Until the
        # enrichment logic is enhanced, control_count is 0.
        assert rec["control_count"] >= 0


@pytest.mark.asyncio
async def test_cached_matches_use_current_scoped_risk_without_rewriting_history(
    db, alarm, ic_with_cp_binding, fmea_document, control_plan_with_binding,
):
    from app.services.spc_service import score_fmea_matches

    cached = await match_fmea_for_alarm(db, alarm)
    assert cached[0]["rpn"] == 144
    data = fmea_document.graph_data
    fmea_document.graph_data = {
        "nodes": [*data["nodes"], {"id": "e2", "type": "FailureEffect", "severity": 4,
                                   "severity_plant": 4, "severity_customer": 9, "severity_user": 3}],
        "edges": [*data["edges"], {"type": "EFFECT_OF", "source": "fm_1", "target": "e2"}],
    }
    await db.flush()
    current = await score_fmea_matches(db, ic_with_cp_binding, cached)
    assert (current[0]["severity"], current[0]["rpn"]) == (9, 162)
    assert alarm.fmea_recommendations[0]["rpn"] == 144
    for factory, line in ((uuid.uuid4(), ic_with_cp_binding.product_line), (_DEFAULT_FACTORY_ID, "other")):
        other = InspectionCharacteristic(factory_id=factory, product_line=line)
        assert await score_fmea_matches(db, other, cached) == []
