"""
Tests for IQC inspection service - critical workflow paths.
Run: pytest tests/test_iqc_inspection_service.py -v

Uses mock DB pattern consistent with existing test_audit.py / test_msa_service.py.
"""
import pytest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import date

from app.models.iqc_inspection import IqcInspection
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_material import IqcMaterial
from app.models.iqc_inspection_template import IqcInspectionTemplate, IqcTemplateItem
from app.services import iqc_inspection_service
from app.services.iqc_inspection_service import _transition


def _make_inspection(**overrides) -> IqcInspection:
    defaults = {
        "inspection_id": uuid.uuid4(),
        "inspection_no": "IQC-260526-001",
        "supplier_id": uuid.uuid4(),
        "inspection_mode": "quick",
        "status": "pending",
        "inspection_result": "pending",
        "defect_qty": 0,
        "re_inspection": False,
        "lot_qty": 100,
        "aql_level": "1.0",
        "inspection_level": "II",
        "items": [],
    }
    defaults.update(overrides)
    return IqcInspection(**defaults)


def _make_template_item(**overrides) -> IqcTemplateItem:
    defaults = {
        "item_id": uuid.uuid4(),
        "template_id": uuid.uuid4(),
        "sort_order": 0,
        "category": "Appearance",
        "item_name": "Visual check",
        "inspect_type": "attribute",
        "sample_size": 5,
    }
    defaults.update(overrides)
    return IqcTemplateItem(**defaults)


def create_mock_db():
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.add = MagicMock()
    db.delete = AsyncMock()
    return db


# ─── State machine ───


class TestStateMachine:
    def test_transition_pending_start(self):
        assert _transition("pending", "start") == "inspecting"

    def test_transition_inspecting_judge(self):
        assert _transition("inspecting", "judge") == "judged"

    def test_transition_judged_close(self):
        assert _transition("judged", "close") == "closed"

    def test_transition_judged_request_reinspect(self):
        assert _transition("judged", "request_reinspect") == "pending"

    def test_transition_invalid_action(self):
        with pytest.raises(ValueError, match="invalid action"):
            _transition("pending", "judge")

    def test_transition_invalid_status(self):
        with pytest.raises(ValueError, match="invalid action"):
            _transition("closed", "start")


# ─── start_inspection ───


@pytest.mark.asyncio
async def test_start_inspection_success():
    db = create_mock_db()
    user_id = uuid.uuid4()
    inspection = _make_inspection()

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.start_inspection(
            db, inspection.inspection_id, user_id
        )

    assert result.status == "inspecting"
    assert result.inspected_by == user_id
    db.add.assert_called()
    db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_start_inspection_not_found():
    db = create_mock_db()
    with patch.object(iqc_inspection_service, "get_inspection", return_value=None):
        with pytest.raises(ValueError, match="Inspection does not exist"):
            await iqc_inspection_service.start_inspection(db, uuid.uuid4(), uuid.uuid4())


# ─── judge_inspection ───


@pytest.mark.asyncio
async def test_judge_inspection_accepted():
    db = create_mock_db()
    user_id = uuid.uuid4()
    inspection = _make_inspection(status="inspecting")

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.judge_inspection(
            db,
            inspection.inspection_id,
            inspection_result="accepted",
            defect_qty=0,
            defect_description=None,
            sample_qty=20,
            user_id=user_id,
        )

    assert result.status == "judged"
    assert result.inspection_result == "accepted"
    assert result.defect_qty == 0
    assert result.judged_by == user_id
    assert result.judged_at is not None


@pytest.mark.asyncio
async def test_judge_inspection_rejected():
    db = create_mock_db()
    user_id = uuid.uuid4()
    inspection = _make_inspection(status="inspecting")

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.judge_inspection(
            db,
            inspection.inspection_id,
            inspection_result="rejected",
            defect_qty=3,
            defect_description="3 visual defects found",
            sample_qty=20,
            user_id=user_id,
        )

    assert result.inspection_result == "rejected"
    assert result.defect_qty == 3
    assert result.defect_description == "3 visual defects found"


# ─── close_inspection ───


@pytest.mark.asyncio
async def test_close_inspection():
    db = create_mock_db()
    user_id = uuid.uuid4()
    inspection = _make_inspection(status="judged")

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.close_inspection(
            db, inspection.inspection_id, user_id
        )

    assert result.status == "closed"
    db.commit.assert_called_once()


# ─── request_reinspect ───


@pytest.mark.asyncio
async def test_request_reinspect_validation():
    db = create_mock_db()

    # Not judged - should fail
    inspection_pending = _make_inspection(status="pending")
    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection_pending):
        with pytest.raises(ValueError, match="Re-inspection is only possible for rejected inspections"):
            await iqc_inspection_service.request_reinspect(db, uuid.uuid4(), uuid.uuid4())

    # Accepted (not rejected) - should fail
    inspection_accepted = _make_inspection(status="judged", inspection_result="accepted")
    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection_accepted):
        with pytest.raises(ValueError, match="Re-inspection is only possible for rejected inspections"):
            await iqc_inspection_service.request_reinspect(db, uuid.uuid4(), uuid.uuid4())


# ─── approve_concession ───


@pytest.mark.asyncio
async def test_approve_concession():
    db = create_mock_db()
    user_id = uuid.uuid4()
    inspection = _make_inspection(
        status="judged",
        inspection_result="rejected",
        defect_description="Dimension out of tolerance",
    )

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.approve_concession(
            db, inspection.inspection_id, "Customer agreed to concession", user_id
        )

    assert result.inspection_result == "concession"
    assert "Concession" in result.defect_description
    assert "Dimension out of tolerance" in result.defect_description


@pytest.mark.asyncio
async def test_approve_concession_no_existing_description():
    db = create_mock_db()
    user_id = uuid.uuid4()
    inspection = _make_inspection(
        status="judged",
        inspection_result="rejected",
        defect_description=None,
    )

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.approve_concession(
            db, inspection.inspection_id, "Urgent concession", user_id
        )

    assert result.inspection_result == "concession"
    assert result.defect_description.startswith("Concession reason::")


@pytest.mark.asyncio
async def test_approve_concession_wrong_status():
    db = create_mock_db()
    inspection = _make_inspection(status="pending")

    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        with pytest.raises(ValueError, match="Concession is only possible for rejected inspections"):
            await iqc_inspection_service.approve_concession(
                db, uuid.uuid4(), "reason", uuid.uuid4()
            )


# ─── update_inspection ───


@pytest.mark.asyncio
async def test_update_inspection_only_pending():
    db = create_mock_db()
    user_id = uuid.uuid4()

    # Pending - should work
    inspection = _make_inspection(status="pending")
    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        result = await iqc_inspection_service.update_inspection(
            db, inspection.inspection_id, user_id, part_no="NEW-PART"
        )
    assert result.part_no == "NEW-PART"

    # Inspecting - should fail
    inspection2 = _make_inspection(status="inspecting")
    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection2):
        with pytest.raises(ValueError, match="Only pending inspections can be edited"):
            await iqc_inspection_service.update_inspection(
                db, inspection2.inspection_id, user_id, part_no="NEW-PART"
            )


# ─── delete_inspection ───


@pytest.mark.asyncio
async def test_delete_inspection_only_pending():
    db = create_mock_db()
    user_id = uuid.uuid4()

    # Pending - should work
    inspection = _make_inspection(status="pending")
    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection):
        await iqc_inspection_service.delete_inspection(
            db, inspection.inspection_id, user_id
        )
    db.delete.assert_called_once()

    # Inspecting - should fail
    inspection2 = _make_inspection(status="inspecting")
    with patch.object(iqc_inspection_service, "get_inspection", return_value=inspection2):
        with pytest.raises(ValueError, match="Only pending inspections can be deleted"):
            await iqc_inspection_service.delete_inspection(
                db, inspection2.inspection_id, user_id
            )


# ─── get_stats ───


@pytest.mark.asyncio
async def test_get_stats():
    db = create_mock_db()

    # Mock 4 sequential execute calls for total, accepted, rejected, concession
    counts = [100, 80, 15, 5]
    call_idx = 0

    async def mock_execute(query):
        nonlocal call_idx
        result = MagicMock()
        result.scalar.return_value = counts[call_idx]
        call_idx += 1
        return result

    db.execute.side_effect = mock_execute

    stats = await iqc_inspection_service.get_stats(db)

    assert stats["total_inspections"] == 100
    assert stats["accepted_count"] == 80
    assert stats["rejected_count"] == 15
    assert stats["concession_count"] == 5
    assert stats["acceptance_rate"] == 80.0
    assert stats["rejection_rate"] == 15.0


@pytest.mark.asyncio
async def test_get_stats_zero_total():
    db = create_mock_db()

    async def mock_execute(query):
        result = MagicMock()
        result.scalar.return_value = 0
        return result

    db.execute.side_effect = mock_execute

    stats = await iqc_inspection_service.get_stats(db)

    assert stats["total_inspections"] == 0
    assert stats["acceptance_rate"] == 0
    assert stats["rejection_rate"] == 0
