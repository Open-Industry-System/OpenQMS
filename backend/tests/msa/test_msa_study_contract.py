"""Executable MSA-04–11 contracts for study inputs and statistical results."""

import math
from datetime import date, timedelta

import pytest

from app.models.grr import GrrMeasurement, GrrStudy
from app.services.grr_engine import compute_grr

REJECTION = {400, 409, 422}


def crossed_readings(*, identical=False, separation=0.01):
    """Every evaluator reads all ten parts. The trial range is 0.002 mm."""
    return [
        {
            "appraiser_name": f"Evaluator-{appraiser}",
            "part_no": f"PV-42-{part:02d}",
            "trial_no": trial,
            "value": round(0.05 if identical else part * separation + (trial - 2) * 0.001, 6),
        }
        for appraiser in range(1, 4)
        for part in range(1, 11)
        for trial in range(1, 4)
    ]


async def create_study(client, kind, **parameters):
    response = await client.post(
        f"/api/msa/{kind}",
        json={"title": "PV-42 OP20 MSA", "characteristic_name": "PC-20", **parameters},
    )
    assert response.status_code in {200, 201}, response.text
    payload = response.json()
    return f"/api/msa/{kind}/{payload['study_id']}"


async def save_readings(client, url, readings):
    response = await client.post(url + "/measurements", json={"measurements": readings})
    assert response.status_code in {200, 201}, response.text


async def compute_result(client, url):
    response = await client.post(url + "/compute")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("value", ["通过", "不通过", True, False])
async def test_msa04_grr_rejects_pass_fail_data_instead_of_treating_it_as_mm(admin_client, value):
    url = await create_study(admin_client, "grr", unit="mm")
    readings = crossed_readings()
    readings[0]["value"] = value
    response = await admin_client.post(url + "/measurements", json={"measurements": readings})
    assert response.status_code in REJECTION, "A pass/fail observation must not persist as a numeric reading"
    assert (await admin_client.get(url + "/measurements")).json() == []


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa04_selected_design_and_measurement_unit_round_trip(admin_client):
    url = await create_study(admin_client, "grr", unit="mm", method="average_range")
    info = (await admin_client.get(url)).json()
    assert info["method"] == "average_range" and info["unit"] == "mm"
    assert (info["appraiser_count"], info["part_count"], info["trial_count"]) == (3, 10, 3)
    await save_readings(admin_client, url, crossed_readings())
    result = await compute_result(admin_client, url)
    assert result["study_id"] == info["study_id"]
    assert (await admin_client.get(url + "/result")).json() == result


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa05_complete_crossed_design_round_trips_all_90_readings(admin_client):
    url = await create_study(admin_client, "grr", unit="mm")
    readings = crossed_readings()
    await save_readings(admin_client, url, readings)
    response = await admin_client.get(url + "/measurements")
    assert response.status_code == 200, response.text
    actual = response.json()
    assert len(actual) == 90
    keyed = {(r["appraiser_name"], r["part_no"], r["trial_no"]): r["value"] for r in actual}
    assert keyed == {(r["appraiser_name"], r["part_no"], r["trial_no"]): r["value"] for r in readings}


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("missing", ["one-reading", "whole-evaluator-part", "whole-evaluator"])
async def test_msa05_incomplete_data_can_be_saved_but_cannot_generate_a_result(admin_client, missing):
    url = await create_study(admin_client, "grr", unit="mm")
    readings = crossed_readings()
    if missing == "one-reading":
        readings = readings[1:]
    elif missing == "whole-evaluator-part":
        readings = readings[3:]
    else:
        readings = readings[30:]
    await save_readings(admin_client, url, readings)
    assert len((await admin_client.get(url + "/measurements")).json()) == len(readings)
    response = await admin_client.post(url + "/compute")
    assert response.status_code in REJECTION, f"{missing} generated a formal result: {response.text}"
    assert (await admin_client.get(url + "/result")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("conflict", ["duplicate-identity", "unit-disagreement"])
async def test_msa05_conflicting_import_does_not_replace_saved_readings(admin_client, conflict):
    url = await create_study(admin_client, "grr", unit="mm")
    original = crossed_readings()
    await save_readings(admin_client, url, original)
    before = (await admin_client.get(url + "/measurements")).json()
    changed = crossed_readings()
    if conflict == "duplicate-identity":
        changed[1] = {**changed[0], "value": 0.064}
    else:
        # Continuing to treat this row as mm would make the original 9 μm reading 9 mm.
        changed[0] = {**changed[0], "value": 9, "unit": "μm"}
    response = await admin_client.post(url + "/measurements", json={"measurements": changed})
    if conflict == "unit-disagreement" and response.is_success:
        # An explicitly recorded and traceable conversion is an allowed outcome.
        actual = (await admin_client.get(url + "/measurements")).json()
        converted = next(
            r
            for r in actual
            if r["appraiser_name"] == "Evaluator-1" and r["part_no"] == "PV-42-01" and r["trial_no"] == 1
        )
        assert converted["value"] == pytest.approx(0.009)
        assert converted.get("original_value") == 9 and converted.get("original_unit") == "μm"
        return
    assert response.status_code in REJECTION, response.text
    assert (await admin_client.get(url + "/measurements")).json() == before


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa05_edit_marks_the_old_calculation_stale_and_requires_recompute(admin_client):
    url = await create_study(admin_client, "grr", unit="mm")
    readings = crossed_readings()
    await save_readings(admin_client, url, readings)
    original = await compute_result(admin_client, url)
    readings[0]["value"] = 0.03
    await save_readings(admin_client, url, readings)
    retrieved = await admin_client.get(url + "/result")
    assert retrieved.status_code == 404 or (
        retrieved.status_code == 200 and retrieved.json().get("status") in {"stale", "invalidated", "superseded"}
    ), f"Edited readings still expose old calculation {original['result_id']} as current"


def engine_study(tolerance_width=None):
    return GrrStudy(
        appraiser_count=3,
        part_count=10,
        trial_count=3,
        tolerance_lower=0.0 if tolerance_width is not None else None,
        tolerance_upper=tolerance_width,
    )


def test_msa06_independent_average_range_reference_ratios():
    # AIAG MSA 4th ed., ch. III B, fig. 25: K1=0.5908 for three trials,
    # K3=0.3146 for ten parts. This independent matrix has equal appraiser
    # averages, a 0.002 mm trial range and 0.09 mm part-mean spread.
    # Percent TV, EV/PV and the unscaled ndc ratio cancel any common multiplier.
    observed = compute_grr(engine_study(), [GrrMeasurement(**r) for r in crossed_readings()])
    reference_ev = 0.002 * 0.5908
    reference_pv = 0.09 * 0.3146
    reference_tv = math.hypot(reference_ev, reference_pv)
    assert observed.av == pytest.approx(0)
    assert observed.grr == pytest.approx(observed.ev)
    assert observed.tv == pytest.approx(math.hypot(observed.grr, observed.pv))
    assert observed.ev / observed.pv == pytest.approx(reference_ev / reference_pv, rel=0.005)
    assert observed.grr_percent_tv == pytest.approx(100 * reference_ev / reference_tv, rel=0.005)
    assert int(observed.ndc) == int(1.41 * reference_pv / reference_ev)


@pytest.mark.parametrize("kind", ["one-sided", "zero-width"])
def test_msa06_unavailable_tolerance_percentage_is_distinguished_from_zero(kind):
    study = engine_study(0.1 if kind == "one-sided" else 0)
    if kind == "one-sided":
        study.tolerance_lower = None
    result = compute_grr(study, [GrrMeasurement(**r) for r in crossed_readings()])
    assert result.grr > 0 and result.grr_percent_tv > 0
    assert result.grr_percent_tol is None, "The denominator is unavailable, not a measured 0%"


def test_msa06_constant_readings_do_not_claim_perfect_discrimination():
    try:
        result = compute_grr(engine_study(), [GrrMeasurement(**r) for r in crossed_readings(identical=True)])
    except ValueError:
        return
    assert result.ndc is None and result.grr_percent_tv is None


@pytest.mark.parametrize(
    "percentage,conclusion",
    [(9.99, "可接受"), (10.0, "条件接受"), (30.0, "条件接受"), (30.01, "不可接受")],
)
def test_msa07_decision_at_inclusive_10_and_30_percent_boundaries(percentage, conclusion):
    measurements = [GrrMeasurement(**r) for r in crossed_readings()]
    # Hold the numerator and the high ndc constant to isolate the configured decision rule.
    grr = compute_grr(engine_study(), measurements).grr
    width = grr / (percentage / 100)
    if percentage in {10.0, 30.0}:
        # Select the adjacent float on the intended side if arithmetic introduces
        # a one-ULP deviation at an inclusive boundary.
        computed = grr / width * 100
        if percentage == 10 and computed < 10:
            width = math.nextafter(width, 0)
        if percentage == 30 and computed > 30:
            width = math.nextafter(width, math.inf)
    result = compute_grr(engine_study(width), measurements)
    assert result.grr_percent_tol == pytest.approx(percentage, abs=1e-9)
    assert result.ndc >= 5
    assert result.conclusion == conclusion


def test_msa07_total_variation_and_tolerance_percentages_support_different_decisions():
    measurements = [GrrMeasurement(**r) for r in crossed_readings()]
    process_result = compute_grr(engine_study(), measurements)
    tolerance_result = compute_grr(engine_study(0.030), measurements)
    assert process_result.grr_percent_tv < 10
    assert 10 <= tolerance_result.grr_percent_tol <= 30
    assert tolerance_result.grr_percent_tv == pytest.approx(process_result.grr_percent_tv)
    assert process_result.conclusion == "可接受"
    assert tolerance_result.conclusion == "条件接受"


def test_msa07_low_tolerance_percentage_cannot_override_insufficient_process_discrimination():
    study = engine_study(0.20)
    # K3/K1 and the ranges give 1.41 × (0.0117 × 1.62) / (0.002 × 3.05) ≈ 4.38.
    readings = crossed_readings(separation=0.0013)
    result = compute_grr(study, [GrrMeasurement(**r) for r in readings])
    assert result.grr_percent_tol < 10
    assert 4 <= result.ndc < 5
    assert result.conclusion == "不可接受"


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa08_bias_keeps_direction_reference_and_confidence_interval(admin_client):
    url = await create_study(admin_client, "bias", unit="mm", reference_value=0.050, sample_size=5)
    readings = [{"value": value, "sequence_no": i} for i, value in enumerate((0.054, 0.055, 0.055, 0.055, 0.056), 1)]
    await save_readings(admin_client, url, readings)
    result = await compute_result(admin_client, url)
    assert result["mean"] == pytest.approx(0.055)
    assert result["bias"] == pytest.approx(0.005)
    assert result["std_dev"] == pytest.approx(math.sqrt(0.0000005))
    assert 0 < result["lower_ci"] < result["bias"] < result["upper_ci"]


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa08_missing_readings_cannot_complete_the_bias_study(admin_client):
    url = await create_study(admin_client, "bias", unit="mm", reference_value=0.05, sample_size=10)
    readings = [{"value": value, "sequence_no": i} for i, value in enumerate((0.049, 0.050, 0.050, 0.051), 1)]
    await save_readings(admin_client, url, readings)
    response = await admin_client.post(url + "/compute")
    if response.status_code == 200:
        assert response.json()["conclusion"] != "可接受", response.text
    else:
        assert response.status_code in REJECTION, response.text


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa09_linearity_reports_end_biases_that_cancel_in_the_mean(admin_client):
    url = await create_study(
        admin_client,
        "linearity",
        unit="mm",
        tolerance_lower=0.02,
        tolerance_upper=0.08,
        sample_size_per_reference=3,
    )
    records = [
        {"reference_value": ref, "measured_value": ref + shift + repeat, "sequence_no": index * 3 + trial}
        for index, (ref, shift) in enumerate(((0.02, -0.006), (0.05, 0), (0.08, 0.006)))
        for trial, repeat in enumerate((-0.0001, 0, 0.0001), 1)
    ]
    await save_readings(admin_client, url, records)
    result = await compute_result(admin_client, url)
    assert result["slope"] == pytest.approx(0.20)
    assert result["bias_at_lower"] == pytest.approx(-0.006)
    assert result["bias_at_upper"] == pytest.approx(0.006)
    assert result["conclusion"] == "不可接受"


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa09_midrange_only_results_cannot_claim_whole_range_acceptance(admin_client):
    url = await create_study(
        admin_client,
        "linearity",
        unit="mm",
        tolerance_lower=0.02,
        tolerance_upper=0.08,
        sample_size_per_reference=3,
    )
    records = [
        {"reference_value": ref, "measured_value": ref + shift, "sequence_no": index * 3 + trial}
        for index, (ref, shift) in enumerate(((0.049, -0.00002), (0.050, 0.0), (0.051, 0.00002)))
        for trial in range(1, 4)
    ]
    await save_readings(admin_client, url, records)
    response = await admin_client.post(url + "/compute")
    if response.status_code == 200:
        assert response.json()["conclusion"] != "可接受", response.text
    else:
        assert response.status_code in REJECTION, response.text


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa09_small_slope_does_not_hide_large_bias_at_each_reference(admin_client):
    url = await create_study(
        admin_client, "linearity", unit="mm", tolerance_lower=0.02, tolerance_upper=0.08,
        sample_size_per_reference=3,
    )
    await save_readings(admin_client, url, [
        {"reference_value": ref, "measured_value": ref + 0.004, "sequence_no": index * 3 + run}
        for index, ref in enumerate([0.02, 0.05, 0.08]) for run in (1, 2, 3)
    ])
    result = await compute_result(admin_client, url)
    assert result["slope"] == pytest.approx(0)
    assert result["conclusion"] == "不可接受"


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("scale", [1e-90, 1e90])
async def test_msa09_linearity_returns_and_persists_results_at_different_scales(admin_client, scale):
    url = await create_study(admin_client, "linearity", sample_size_per_reference=2)
    await save_readings(admin_client, url, [
        {
            "reference_value": ref * scale,
            "measured_value": (ref * 1.02 + error) * scale,
            "sequence_no": idx * 2 + trial,
        }
        for idx, ref in enumerate((1, 2, 3))
        for trial, error in enumerate((-0.01, 0.01), 1)
    ])

    result = await compute_result(admin_client, url)

    assert result["slope"] == pytest.approx(0.02)
    assert result["r_squared"] == pytest.approx(8 / 11)
    assert result["bias_at_upper"] / scale == pytest.approx(0.06)
    saved = await admin_client.get(url + "/result")
    assert saved.status_code == 200, saved.text
    assert saved.json()["r_squared"] == result["r_squared"]


async def stability_result(client, means, ranges):
    url = await create_study(client, "stability", unit="mm", subgroup_size=3, reference_value=0.05)
    readings = [
        {
            "measurement_date": (date(2026, 11, 1) + timedelta(days=i)).isoformat(),
            "sample_mean": mean,
            "sample_range": spread,
            "sequence_no": i + 1,
        }
        for i, (mean, spread) in enumerate(zip(means, ranges, strict=True))
    ]
    await save_readings(client, url, readings[::-1])
    result = await compute_result(client, url)
    response = await client.get(url + "/measurements")
    assert response.status_code == 200, response.text
    assert response.json(), "The chart needs the original ordered sample times."
    assert [r["sequence_no"] for r in response.json()] == list(range(1, len(means) + 1))
    return result


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa10_xbar_r_limits_are_calculated_and_order_is_preserved(admin_client):
    result = await stability_result(admin_client, [0.049, 0.050, 0.051], [0.002] * 3)
    # Subgroup n=3: X̄±1.023R̄, range UCL=2.574R̄.
    assert result["cl_mean"] == pytest.approx(0.05)
    assert result["ucl_mean"] == pytest.approx(0.052046)
    assert result["lcl_mean"] == pytest.approx(0.047954)
    assert result["ucl_range"] == pytest.approx(0.005148)
    assert result["lcl_range"] == pytest.approx(0.0)


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("variation", ["mean-jump", "range-jump", "ordered-drift"])
async def test_msa10_stability_rejects_unstable_sequences(admin_client, variation):
    means = [0.050] * 8
    ranges = [0.002] * 8
    if variation == "mean-jump":
        means[-1] = 0.058
    elif variation == "range-jump":
        ranges[-1] = 0.040
    else:
        means = [0.0486 + i * 0.0004 for i in range(8)]
    result = await stability_result(admin_client, means, ranges)
    assert result["conclusion"] == "不可接受"


def attribute_record(part, reference, decision):
    return {
        "appraiser_name": "林艳",
        "part_no": f"PV-{part:03d}",
        "trial_no": 1,
        "known_standard": reference,
        "appraiser_decision": decision,
    }


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa11_agreement_and_kappa_are_distinct_statistics(admin_client):
    url = await create_study(admin_client, "attribute", characteristic_name="SC-20", sample_size=100)
    readings = []
    for i in range(100):
        reference = "接受" if i < 50 else "拒绝"
        decision = "拒绝" if i < 5 or i >= 55 else "接受"
        readings.append(attribute_record(i, reference, decision))
    await save_readings(admin_client, url, readings)
    result = await compute_result(admin_client, url)
    assert result["effectiveness"] == pytest.approx(90)
    assert result["miss_rate"] == pytest.approx(10)
    assert result["false_alarm_rate"] == pytest.approx(10)
    # Observed agreement 0.90; both margins are 50/50, so chance agreement 0.50.
    assert result["kappa_vs_standard"] == pytest.approx(0.80)


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa11_repeatability_and_between_evaluator_agreement_are_separate(admin_client):
    url = await create_study(admin_client, "attribute", characteristic_name="SC-20", sample_size=100)
    readings = []
    for i in range(100):
        reference = "接受" if i < 50 else "拒绝"
        second = "拒绝" if i < 5 or i >= 55 else "接受"
        for evaluator, decision in [("林艳", reference), ("评价员-2", second)]:
            readings.extend(
                {**attribute_record(i, reference, decision), "appraiser_name": evaluator, "trial_no": trial}
                for trial in [1, 2]
            )
    await save_readings(admin_client, url, readings)
    result = await compute_result(admin_client, url)
    assert result["kappa_within"] == pytest.approx(1.0)
    assert result["kappa_between"] == pytest.approx(0.80)


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_msa11_false_acceptance_uses_rejected_reference_population(admin_client):
    url = await create_study(admin_client, "attribute", characteristic_name="SC-20", sample_size=10)
    readings = [attribute_record(i, "接受", "接受") for i in range(8)]
    readings.extend([attribute_record(8, "拒绝", "接受"), attribute_record(9, "拒绝", "拒绝")])
    await save_readings(admin_client, url, readings)
    result = await compute_result(admin_client, url)
    assert result["effectiveness"] == pytest.approx(90)
    assert result["miss_rate"] == pytest.approx(50), "One of two known rejects was incorrectly accepted"
    assert result["false_alarm_rate"] == pytest.approx(0)


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("reference", ["", "接受"], ids=["missing-reference", "one-reference-class"])
async def test_msa11_missing_reject_population_is_not_a_zero_miss_rate(admin_client, reference):
    url = await create_study(admin_client, "attribute", characteristic_name="SC-20", sample_size=5)
    response = await admin_client.post(
        url + "/measurements",
        json={
            "measurements": [attribute_record(i, reference, "接受") for i in range(5)],
        },
    )
    if response.status_code in REJECTION:
        assert (await admin_client.get(url + "/measurements")).json() == []
        return
    assert response.status_code in {200, 201}, response.text
    response = await admin_client.post(url + "/compute")
    if response.status_code in REJECTION:
        return
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["miss_rate"] is None, "No reference reject population exists for estimating false acceptance"
    assert result["kappa_vs_standard"] is None, "Missing or constant reference does not produce a valid Kappa"


@pytest.mark.asyncio
@pytest.mark.requires_db
@pytest.mark.parametrize("kind", ["stability", "linearity", "attribute"])
async def test_msa12_completed_study_cannot_be_deleted(admin_client, kind, db, admin_user):
    if kind == "stability":
        url = await create_study(admin_client, kind, unit="mm", subgroup_size=3, reference_value=0.05)
        readings = [
            {"measurement_date": f"2026-11-0{i}", "sample_mean": mean, "sample_range": 0.002, "sequence_no": i}
            for i, mean in enumerate([0.049, 0.05, 0.051], 1)
        ]
    elif kind == "linearity":
        url = await create_study(admin_client, kind, unit="mm", tolerance_lower=0.02,
                                 tolerance_upper=0.08, sample_size_per_reference=3)
        readings = [
            {"reference_value": ref, "measured_value": ref + repeat, "sequence_no": i * 3 + trial}
            for i, ref in enumerate([0.02, 0.05, 0.08])
            for trial, repeat in enumerate([-0.0001, 0, 0.0001], 1)
        ]
    else:
        url = await create_study(admin_client, kind, sample_size=10)
        readings = [attribute_record(i, value, value) for i, value in enumerate(["接受", "拒绝"] * 5)]
    from app.core.permissions import PermissionLevel
    from tests.msa.test_msa_scope_contract import _set_msa

    await _set_msa(db, admin_user, PermissionLevel.EDIT)
    await save_readings(admin_client, url, readings)
    await compute_result(admin_client, url)
    for accepted in ("true", "false"):
        assert (await admin_client.post(url + "/complete?accepted=" + accepted)).status_code == 403
    await _set_msa(db, admin_user, PermissionLevel.APPROVE)
    completed = await admin_client.post(url + "/complete")
    assert completed.status_code == 200, completed.text
    paths = [url, url + "/measurements", url + "/result"]
    before = [await admin_client.get(p) for p in paths]
    assert all(r.is_success for r in before)
    for method, suffix, data in (
        ("put", "", {"title": "Rejected"}), ("post", "/compute", None), ("post", "/complete", None),
    ):
        assert (await admin_client.request(method, url + suffix, json=data)).status_code in REJECTION
    response = await admin_client.delete(url)
    after = [await admin_client.get(p) for p in paths]
    assert response.status_code in REJECTION, (response.status_code, [r.status_code for r in after])
    assert [r.json() for r in after] == [r.json() for r in before]
