"""Check MSA-09 regression across measurement scales."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api import msa

from app.models.linearity import LinearityMeasurement, LinearityStudy
from app.services.linearity_engine import compute_linearity


@pytest.mark.parametrize("scale", [1e-200, 1e-90, 1.0, 1e90, 1e200])
def test_linearity_fit_is_independent_of_the_measurement_scale(scale):
    study = LinearityStudy(study_id=uuid4(), sample_size_per_reference=2)
    readings = [
        LinearityMeasurement(reference_value=ref * scale, measured_value=(ref * 1.02 + error) * scale)
        for ref in (1, 2, 3)
        for error in (-0.01, 0.01)
    ]

    result = compute_linearity(study, readings)

    assert result.slope == pytest.approx(0.02)
    assert result.r_squared == pytest.approx(8 / 11)
    assert result.linearity / scale == pytest.approx(0.04)
    assert result.linearity_percent == pytest.approx(2)
    assert result.bias_at_lower / scale == pytest.approx(0.02)
    assert result.bias_at_upper / scale == pytest.approx(0.06)
    assert result.conclusion == "可接受"


def test_linearity_keeps_zero_r_squared_for_constant_bias():
    study = LinearityStudy(study_id=uuid4(), sample_size_per_reference=1)
    readings = [
        LinearityMeasurement(reference_value=ref, measured_value=ref + 0.125)
        for ref in (1.0, 2.0, 3.0)
    ]

    result = compute_linearity(study, readings)

    assert result.slope == 0
    assert result.r_squared == 0
    assert result.intercept == 0.125


@pytest.mark.parametrize(
    "values",
    [
        [(-1.7e308, -1.7e308), (1.7e308, 1.7e308)],
        [(1.0, 1.0), (2.0, float("inf"))],
    ],
)
def test_unrepresentable_data_returns_a_validation_error(values):
    study = LinearityStudy(study_id=uuid4(), sample_size_per_reference=1)
    readings = [
        LinearityMeasurement(reference_value=ref, measured_value=measured)
        for ref, measured in values
    ]

    with pytest.raises(ValueError, match="可计算的数值范围"):
        compute_linearity(study, readings)


@pytest.mark.asyncio
async def test_invalid_linearity_range_reports_http_400_before_saving(monkeypatch):
    study = LinearityStudy(study_id=uuid4(), sample_size_per_reference=1)
    readings = [
        LinearityMeasurement(reference_value=ref, measured_value=ref)
        for ref in (-1.7e308, 1.7e308)
    ]
    monkeypatch.setattr(msa, "_authorize_study", AsyncMock(return_value=study))
    monkeypatch.setattr(msa.linearity_service, "get_measurements", AsyncMock(return_value=readings))
    save_result = AsyncMock()
    monkeypatch.setattr(msa.linearity_service, "save_result", save_result)

    with pytest.raises(HTTPException) as raised:
        await msa.compute_linearity(study.study_id, db=AsyncMock(), scope=object())

    assert raised.value.status_code == 400
    assert "可计算的数值范围" in raised.value.detail
    save_result.assert_not_awaited()
