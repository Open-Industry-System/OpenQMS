"""IQC-02–08 through real review, measurement and sampling entry points.

The approved business scenarios govern the assertions. Additional HTTP fields for
plan provenance, sample identity and evidence illustrate the still-missing wire
contract. The field names can move with a future implementation of the behavior.
"""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.models.audit import AuditLog
from app.models.gauge import Gauge, GaugeCalibration
from app.models.iqc_aql_profile import IqcAqlProfile
from app.models.iqc_aql_recommendation import IqcAqlRecommendation
from app.models.iqc_inspection_item import IqcInspectionItem, IqcItemMeasurement
from app.models.iqc_inspection_template import IqcInspectionTemplate, IqcTemplateItem
from app.models.iqc_material import IqcMaterial
from app.models.supplier import SupplierSCAR

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

IQC = "/api/iqc"
INSPECTIONS = f"{IQC}/inspections"
RECOMMENDATIONS = f"{IQC}/aql-recommendations"
BLOCKED = {400, 403, 409, 412, 422}
SAMPLE_SIZE = 80
REVIEW_REASON = "按已批准的 B 版来料规范核对逐件检验记录"
AQL_STANDARD = "GB/T 2828.1-2012"


def json_ok(reply):
    assert reply.is_success, (reply.status_code, reply.text)
    return reply.json()


def id_of(row):
    return str(row.inspection_id)


async def detail(case, row):
    return json_ok(await case.api.get(f"{INSPECTIONS}/{id_of(row)}", headers=case.viewer))


async def create(case, **values):
    payload = case.create_payload(**({
        "part_revision": "B",
        "lot_no": f"PV42-{uuid4().hex[:9]}",
        "inspection_mode": "detailed",
    } | values))
    return await case.api.post(INSPECTIONS, headers=case.inspector, json=payload)


async def seed_template(case, *, version=2, active=True, material_id=None, upper=20.10):
    material_id = material_id or UUID(case.material_id)
    template = IqcInspectionTemplate(
        template_name=f"{case.part_no} 来料规范",
        material_id=material_id,
        version=version,
        is_active=active,
        factory_id=UUID(case.factory_id),
        created_by=case.manager_id,
    )
    case.db.add(template)
    await case.db.flush()
    spec = IqcTemplateItem(
        template_id=template.template_id,
        factory_id=UUID(case.factory_id),
        category="尺寸",
        item_name="内径",
        inspection_method="经校准量具逐件测量",
        inspect_type="variable",
        spec_lower=19.90,
        spec_upper=upper,
        unit="mm",
        sample_size=1,
    )
    case.db.add(spec)
    await case.db.flush()
    return template, spec


async def seed_item(
    case,
    row,
    *,
    category="外观",
    sample_size=SAMPLE_SIZE,
    template_item_id=None,
    result="pending",
    defect_qty=0,
):
    variable = category == "尺寸"
    item = IqcInspectionItem(
        inspection_id=row.inspection_id,
        template_item_id=template_item_id,
        factory_id=UUID(case.factory_id),
        sort_order=int(variable),
        category=category,
        item_name="内径" if variable else "划伤与毛刺",
        inspect_type="variable" if variable else "attribute",
        spec_lower=19.90 if variable else None,
        spec_upper=20.10 if variable else None,
        sample_size=sample_size,
        accept_no=0,
        reject_no=1,
        result=result,
        defect_qty=defect_qty,
    )
    case.db.add(item)
    await case.db.flush()
    return item


async def seed_measurements(case, item, records):
    for index, (value, result) in enumerate(records, start=1):
        case.db.add(IqcItemMeasurement(
            item_id=item.item_id,
            factory_id=UUID(case.factory_id),
            sequence_no=index,
            measured_value=value,
            attribute_result=result,
        ))
    await case.db.flush()


def sample_entry(sequence, **fields):
    return {"sequence_no": sequence, "sample_id": f"PV42-S{sequence:02}", "position": f"箱-{sequence:02}"} | fields


def visual_samples(total=SAMPLE_SIZE, rejected=0):
    return [
        sample_entry(i, attribute_result="fail" if i <= rejected else "pass")
        for i in range(1, total + 1)
    ]


async def item_result(case, row, item, measurements, **fields):
    return await case.api.put(
        f"{INSPECTIONS}/{id_of(row)}/items",
        headers=case.inspector,
        json={"items": [{"item_id": str(item.item_id), "measurements": measurements, **fields}]},
    )


async def judge(case, row, result, defects, *, sample_qty=SAMPLE_SIZE, **fields):
    return await case.api.post(
        f"{INSPECTIONS}/{id_of(row)}/judge",
        headers=case.manager,
        json={
            "inspection_result": result,
            "defect_qty": defects,
            "sample_qty": sample_qty,
            "decision_reason": REVIEW_REASON,
            **fields,
        },
    )


async def assert_judgment_blocked(case, row, reply):
    current = await detail(case, row)
    assert reply.status_code in BLOCKED and current["inspection_result"] == "pending", (
        reply.status_code, reply.text, current["inspection_result"],
    )


async def test_iqc02_b_version_receipt_binds_the_active_approved_plan(iqc_case):
    case = iqc_case
    old, _ = await seed_template(case, version=1, active=False)
    approved, _ = await seed_template(case)
    draft = json_ok(await create(case))
    assert draft["template_id"] == str(approved.template_id)
    assert draft["template_id"] != str(old.template_id)
    snapshot = draft.get("inspection_plan")
    assert snapshot and snapshot["template_version"] == 2 and snapshot["part_revision"] == "B"
    assert snapshot["product_line_code"] == case.product_line_code
    assert snapshot["approved_reference"], "The report must name the approved plan or incoming specification"


@pytest.mark.parametrize("mismatch", ["inactive-plan", "different-material-and-line"])
async def test_iqc02_ineligible_plan_cannot_support_formal_acceptance(iqc_case, mismatch):
    case = iqc_case
    material_id = None
    if mismatch == "different-material-and-line":
        other = IqcMaterial(
            part_no=f"OLD-{case.part_no}",
            part_name="异线密封圈 A 版",
            product_line_code=case.other_line_code,
            factory_id=UUID(case.factory_id),
            created_by=case.manager_id,
        )
        case.db.add(other)
        await case.db.flush()
        material_id = other.material_id
    plan, plan_item = await seed_template(case, active=material_id is not None, material_id=material_id)
    row = await case.add_inspection(template_id=plan.template_id, inspection_mode="detailed")
    item = await seed_item(
        case, row, category="尺寸", sample_size=1, result="pass", template_item_id=plan_item.item_id,
    )
    await seed_measurements(case, item, [(20.00, None)])
    await assert_judgment_blocked(case, row, await judge(case, row, "accepted", 0))


async def test_iqc02_new_plan_does_not_rewrite_an_in_progress_measurement_limit(iqc_case):
    case = iqc_case
    first, spec = await seed_template(case, version=1)
    old = await case.add_inspection(template_id=first.template_id, inspection_mode="detailed")
    await seed_item(case, old, category="尺寸", sample_size=1, template_item_id=spec.item_id)
    baseline = await detail(case, old)
    first.is_active = False
    await seed_template(case, version=2, upper=20.08)
    current = await detail(case, old)
    assert current["template_id"] == baseline["template_id"]
    assert current["items"][0]["spec_upper"] == baseline["items"][0]["spec_upper"] == 20.10


async def calc_aql(case, lot_size, inspection_level, aql, regime):
    return json_ok(await case.api.post(
        f"{IQC}/calculate-aql",
        headers=case.inspector,
        json={
            "lot_qty": lot_size,
            "inspection_level": inspection_level,
            "aql_level": aql,
            "inspection_regime": regime,
            "sampling_standard": AQL_STANDARD,
        },
    ))


# Selected cells checked against GB/T 2828.1-2012 Tables 1, 2-A and 2-B, pp. 14–16.
# https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=C6B5F819E91CEE020AAD7BA9E872626B
# The GB/T edition uses ISO 2859-1:1999. ISO 2859-1:2026 needs its own reference cases.
@pytest.mark.parametrize(("lot_size", "level", "aql", "regime", "code", "quantity", "ac", "re"), [
    pytest.param(500, "II", 2.5, "normal", "H", 50, 3, 4, id="normal-upper-lot-boundary"),
    pytest.param(501, "II", 2.5, "normal", "J", 80, 5, 6, id="normal-lot-boundary-plus-one"),
    pytest.param(500, "S-4", 4.0, "normal", "E", 13, 1, 2, id="special-S4"),
    pytest.param(500, "II", 0.65, "normal", "J", 80, 1, 2, id="same-AQL-arrow-from-H-to-J"),
    pytest.param(500, "II", 2.5, "tightened", "H", 50, 2, 3, id="tightened-uses-its-own-table"),
])
async def test_iqc03_independent_reference_table(
    iqc_case, lot_size, level, aql, regime, code, quantity, ac, re,
):
    result = await calc_aql(iqc_case, lot_size, level, aql, regime)
    effective_code = result.get("resolved_code_letter", result["code_letter"])
    assert (effective_code, result["sample_size"], result["accept_number"], result["reject_number"]) == (
        code, quantity, ac, re,
    )


@pytest.mark.parametrize("lot_size", [49, 50, 51])
async def test_iqc03_arrow_requires_full_inspection_where_sample_meets_or_exceeds_lot(iqc_case, lot_size):
    result = await calc_aql(iqc_case, lot_size, "II", 0.25, "normal")
    # The 0.25 column resolves to H, n=50. Lots no larger than 50 are fully checked.
    assert (result["sample_size"], result.get("full_inspection")) == (min(50, lot_size), lot_size <= 50)


@pytest.mark.parametrize("payload", [
    {"lot_qty": 500, "inspection_level": "INVALID", "aql_level": 2.5},
    {"lot_qty": 500, "inspection_level": "II"},
    {"lot_qty": 500, "inspection_level": "II", "aql_level": 0.333},
    {"lot_qty": 500, "inspection_level": "II", "aql_level": 2.5, "sampling_standard": "UNKNOWN-2099"},
], ids=["unknown-level", "missing-AQL", "AQL-not-in-table", "unsupported-edition"])
async def test_iqc03_invalid_inputs_do_not_silently_select_another_plan(iqc_case, payload):
    reply = await iqc_case.api.post(f"{IQC}/calculate-aql", headers=iqc_case.inspector, json=payload)
    assert reply.status_code in {400, 422}, reply.text


async def seed_aql_profile(case):
    profile = IqcAqlProfile(
        supplier_id=UUID(case.supplier_id),
        material_id=UUID(case.material_id),
        base_aql=1.0,
        current_aql=1.0,
        state="normal",
        effective_from=date.today() - timedelta(days=14),
        product_line_code=case.product_line_code,
        factory_id=UUID(case.factory_id),
    )
    case.db.add(profile)
    await case.db.flush()
    return profile


async def seed_prior_iqc(case, history, *, other_line=False, safety_defect=False):
    now = datetime.now(UTC)
    for ago, result in enumerate(reversed(history)):
        await case.add_inspection(
            inspection_result=result,
            status="judged",
            judged_at=now - timedelta(hours=ago),
            judged_by=case.manager_id,
            has_safety_defect=safety_defect and ago == 0,
            product_line_code=case.other_line_code if other_line else case.product_line_code,
        )


async def seed_reduce_recommendation(case, profile):
    rec = IqcAqlRecommendation(
        profile_id=profile.profile_id,
        supplier_id=UUID(case.supplier_id),
        material_id=UUID(case.material_id),
        factory_id=UUID(case.factory_id),
        current_aql=1.0,
        recommended_aql=1.5,
        direction="reduce",
        trigger_rules=[{"rule_id": "REDUCE_LEVEL_1", "reason": "五批合格"}],
        evidence={"target_state": "reduced", "rule_id": "REDUCE_LEVEL_1", "consecutive_accepted": 5},
        approval_level="manager",
        status="pending",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    case.db.add(rec)
    await case.db.flush()
    return rec


@pytest.mark.parametrize(("history", "safety", "open_scar", "expected"), [
    pytest.param(["accepted"] * 5, False, False, "reduce", id="five-accepted"),
    pytest.param(["accepted"] * 5 + ["rejected"], False, False, "tighten", id="lot-rejected"),
    pytest.param(["accepted"] * 5 + ["rejected"], True, False, "freeze", id="safety-takes-priority"),
    pytest.param(["accepted"] * 5, False, True, "tighten", id="open-SCAR-blocks-reduction"),
])
async def test_iqc04_sampling_proposals_explain_why_and_keep_profile_until_approved(
    iqc_case, history, safety, open_scar, expected,
):
    case = iqc_case
    profile = await seed_aql_profile(case)
    await seed_prior_iqc(case, history, safety_defect=safety)
    if open_scar:
        case.db.add(SupplierSCAR(
            scar_no=f"SCAR-IQC-{uuid4().hex[:8]}",
            supplier_id=UUID(case.supplier_id),
            product_line_code=case.product_line_code,
            factory_id=UUID(case.factory_id),
            source_type="manual",
            description="待关闭的密封圈供应商纠正行动",
            status="open",
        ))
        await case.db.flush()
    preview = json_ok(await case.api.post(
        f"{RECOMMENDATIONS}/preview",
        headers=case.engineer,
        json={"supplier_id": case.supplier_id, "material_id": case.material_id},
    ))
    assert preview["direction"] == expected
    assert preview["trigger_rules"][0]["reason"] and preview["evidence"]["rule_id"] != "KEEP"
    await case.db.refresh(profile)
    assert (profile.state, profile.current_aql) == ("normal", 1.0)


async def test_iqc04_other_line_history_is_not_evidence_of_stable_current_supply(iqc_case):
    case = iqc_case
    await seed_aql_profile(case)
    await seed_prior_iqc(case, ["accepted"] * 5, other_line=True)
    preview = json_ok(await case.api.post(
        f"{RECOMMENDATIONS}/preview",
        headers=case.engineer,
        json={
            "supplier_id": case.supplier_id,
            "material_id": case.material_id,
            "product_line_code": case.product_line_code,
        },
    ))
    assert preview["direction"] != "reduce", preview


async def test_iqc04_reduction_approval_cannot_apply_after_a_new_safety_defect(iqc_case):
    case = iqc_case
    profile = await seed_aql_profile(case)
    rec = await seed_reduce_recommendation(case, profile)
    await seed_prior_iqc(case, ["rejected"], safety_defect=True)
    reply = await case.api.post(
        f"{RECOMMENDATIONS}/{rec.recommendation_id}/manager-approve",
        headers=case.manager,
        json={"reason": REVIEW_REASON},
    )
    await case.db.refresh(profile)
    await case.db.refresh(rec)
    assert profile.current_aql <= 1.0 and rec.status != "effective", (
        reply.status_code, reply.text, profile.current_aql, rec.status,
    )


async def test_iqc04_authorized_change_affects_new_batch_only(iqc_case):
    case = iqc_case
    profile = await seed_aql_profile(case)
    await seed_prior_iqc(case, ["accepted"] * 5)
    rec = await seed_reduce_recommendation(case, profile)
    old = await case.add_inspection(aql_level="1.0")
    failed = await case.api.post(
        f"{RECOMMENDATIONS}/{rec.recommendation_id}/engineer-approve", headers=case.engineer, json={},
    )
    assert failed.status_code in BLOCKED, failed.text
    before = await create(case, inspection_mode="quick")
    await case.db.refresh(profile)
    assert (profile.state, profile.current_aql) == ("normal", 1.0)
    approval = json_ok(await case.api.post(
        f"{RECOMMENDATIONS}/{rec.recommendation_id}/manager-approve",
        headers=case.manager,
        json={"reason": REVIEW_REASON},
    ))
    assert approval["status"] in {"approved", "effective"} and approval["effective_from"]
    await case.db.refresh(profile)
    assert (profile.state, profile.current_aql) == ("reduced", 1.5)
    assert float((await detail(case, old))["aql_level"]) == 1.0
    after = await create(case, inspection_mode="quick")
    assert float(json_ok(before)["aql_level"]) == 1.0
    assert float(json_ok(after)["aql_level"]) == 1.5


async def test_iqc05_two_defects_on_one_sample_count_as_one_defective_item(iqc_case):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    item = await seed_item(case, row)
    measurements = visual_samples(rejected=1)
    measurements[0]["defects"] = [{"code": "scratch"}, {"code": "burr"}]
    response = json_ok(await item_result(case, row, item, measurements))
    recorded = response["items"][0]
    assert len(recorded["measurements"]) == 80 and recorded["defect_qty"] == 1
    observed = next(value for value in recorded["measurements"] if value["sample_id"] == "PV42-S01")
    assert {value["code"] for value in observed["defects"]} == {"scratch", "burr"}
    assert observed["position"] == "箱-01" and observed["recorded_by"] == str(case.inspector_id)


@pytest.mark.parametrize("case_type", ["duplicate-sample", "other-inspection-item", "foreign-sample"])
async def test_iqc05_invalid_sample_entries_never_change_another_lot(iqc_case, case_type):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    other = await case.add_inspection(inspection_mode="detailed")
    item = await seed_item(case, row)
    other_item = await seed_item(case, other)
    payloads = {
        "duplicate-sample": [sample_entry(1, attribute_result="pass"), sample_entry(1, attribute_result="fail")],
        "other-inspection-item": [sample_entry(1, attribute_result="fail")],
        "foreign-sample": [sample_entry(1, attribute_result="fail", sample_id="FOREIGN", source_inspection_id=id_of(other))],
    }
    reply = await item_result(
        case, row, other_item if case_type == "other-inspection-item" else item, payloads[case_type],
    )
    assert (await detail(case, other))["items"][0]["measurements"] == []
    if case_type == "duplicate-sample" and reply.is_success:
        assert len((await detail(case, row))["items"][0]["measurements"]) == 1
    else:
        assert reply.status_code in BLOCKED, reply.text


async def seed_gauge(case, status):
    expiry = date.today() - timedelta(days=1) if status == "expired" else date.today() + timedelta(days=90)
    gauge = Gauge(
        gauge_no=f"PV42-MM-{uuid4().hex[:8]}",
        name="数字量规",
        resolution=0.001,
        measuring_range="0–10 mm" if status == "range" else "0–30 mm",
        status="active",
        next_calibration_date=expiry,
        product_line_code=case.product_line_code,
        factory_id=UUID(case.factory_id),
        created_by=case.manager_id,
    )
    case.db.add(gauge)
    await case.db.flush()
    case.db.add(GaugeCalibration(
        gauge_id=gauge.gauge_id,
        factory_id=UUID(case.factory_id),
        calibration_date=date.today() - timedelta(days=100),
        result="pass",
        certificate_no=f"CAL-{gauge.gauge_no}",
        next_calibration_date=expiry,
    ))
    await case.db.flush()
    return gauge


@pytest.mark.parametrize(("raw_value", "raw_unit", "expected_mm", "expected"), [
    pytest.param(19.90, "mm", 19.90, "pass", id="lower-limit"),
    pytest.param(20.10, "mm", 20.10, "pass", id="upper-limit"),
    pytest.param(20.11, "mm", 20.11, "fail", id="outside-tolerance"),
    pytest.param(2.0104, "cm", 20.104, "fail", id="converted-unrounded-value"),
])
async def test_iqc06_measurement_uses_real_value_and_inclusive_limits(iqc_case, raw_value, raw_unit, expected_mm, expected):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    item = await seed_item(case, row, category="尺寸", sample_size=1)
    gauge = await seed_gauge(case, "valid")
    response = json_ok(await item_result(case, row, item, [
        sample_entry(1, measured_value=raw_value, unit=raw_unit, gauge_id=str(gauge.gauge_id)),
    ]))
    saved = response["items"][0]
    assert saved["result"] == expected, saved
    measurement, = saved["measurements"]
    assert measurement["normalized_value"] == pytest.approx(expected_mm)
    assert measurement["measured_value"] == raw_value and measurement["unit"] == raw_unit
    assert measurement["gauge_id"] == str(gauge.gauge_id)


@pytest.mark.parametrize("reason", ["expired", "range", "required-msa-missing"])
async def test_iqc06_unsuitable_gauge_cannot_support_formal_acceptance(iqc_case, reason):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    item = await seed_item(case, row, category="尺寸", sample_size=1, result="pass")
    # Keep a numerical result so the missing/invalid equipment evidence is
    # independent of the required-item and sample-count gates.
    await seed_measurements(case, item, [(20.00, None)])
    gauge = await seed_gauge(case, reason)
    reply = await judge(case, row, "accepted", 0, measurement_evidence=[{
        "item_id": str(item.item_id),
        "gauge_id": str(gauge.gauge_id),
        "requires_msa": reason == "required-msa-missing",
        "msa_certificate_id": None,
    }])
    await assert_judgment_blocked(case, row, reply)


@pytest.mark.parametrize("reason", ["missing-item", "short-sample", "wrong-lot-certificate", "quick-bypass"])
async def test_iqc07_unfinished_required_evidence_cannot_produce_acceptance(iqc_case, reason):
    case = iqc_case
    template, _ = await seed_template(case)
    row = await case.add_inspection(
        template_id=template.template_id,
        inspection_mode="quick" if reason == "quick-bypass" else "detailed",
    )
    if reason != "quick-bypass":
        visual = await seed_item(case, row, result="pass")
        await seed_measurements(case, visual, [(None, "pass")] * (79 if reason == "short-sample" else 80))
        if reason != "missing-item":
            size = await seed_item(case, row, category="尺寸", sample_size=1, result="pass")
            await seed_measurements(case, size, [(20.00, None)])
    fields = {}
    if reason == "wrong-lot-certificate":
        other = await case.add_inspection()
        fields["required_documents"] = [{
            "document_no": "COA-PV42-X",
            "document_type": "supplier_certificate",
            "inspection_id": id_of(other),
            "lot_no": other.lot_no,
        }]
    reply = await judge(case, row, "accepted", 0, sample_qty=79 if reason == "short-sample" else 80, **fields)
    await assert_judgment_blocked(case, row, reply)


async def test_iqc07_accepts_complete_measurements_entered_through_inspection_api(iqc_case):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    visual = await seed_item(case, row, sample_size=2)
    json_ok(await item_result(case, row, visual, visual_samples(total=1)))
    await assert_judgment_blocked(case, row, await judge(case, row, "accepted", 0))

    recorded = json_ok(await item_result(case, row, visual, visual_samples(total=2)))
    assert len(recorded["items"][0]["measurements"]) == 2
    result = json_ok(await judge(case, row, "accepted", 0))
    assert (result["status"], result["inspection_result"]) == ("judged", "accepted")
    assert result["judged_by"] == str(case.manager_id)


@pytest.mark.parametrize(("defects", "expected"), [(0, "accepted"), (1, "rejected"), (2, "rejected")])
async def test_iqc08_zero_acceptance_number_preserves_the_correct_formal_decision(iqc_case, defects, expected):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    visual = await seed_item(case, row, result="pass" if defects == 0 else "fail", defect_qty=defects)
    await seed_measurements(case, visual, [(None, "fail")] * defects + [(None, "pass")] * (80 - defects))
    reply = await judge(case, row, expected, defects)
    current = await detail(case, row)
    assert (current["status"], current["inspection_result"], current["defect_qty"]) == ("judged", expected, defects)
    assert current["judged_by"] == str(case.manager_id) and current["judged_at"]
    result = json_ok(reply)
    assert result.get("decision_reason") == REVIEW_REASON


@pytest.mark.parametrize("defects", [1, 2])
async def test_iqc08_direct_acceptance_cannot_override_a_confirmed_attribute_defect(iqc_case, defects):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    visual = await seed_item(case, row, result="fail", defect_qty=defects)
    await seed_measurements(case, visual, [(None, "fail")] * defects + [(None, "pass")] * (80 - defects))
    reply = await judge(case, row, "accepted", defects)
    await assert_judgment_blocked(case, row, reply)


async def test_iqc08_zero_visual_defects_do_not_override_failing_required_dimension(iqc_case):
    case = iqc_case
    row = await case.add_inspection(inspection_mode="detailed")
    visual = await seed_item(case, row, result="pass")
    diameter = await seed_item(case, row, category="尺寸", sample_size=1, result="fail", defect_qty=1)
    await seed_measurements(case, visual, [(None, "pass")] * 80)
    await seed_measurements(case, diameter, [(20.11, None)])
    await assert_judgment_blocked(case, row, await judge(case, row, "accepted", 0))


async def test_iqc08_direct_rejudgment_preserves_original_result_and_actor(iqc_case):
    case = iqc_case
    row = await case.add_inspection(
        status="judged", inspection_result="rejected", defect_qty=2,
        judged_by=case.manager_id, judged_at=datetime.now(UTC),
    )
    before = await detail(case, row)
    reply = await judge(case, row, "accepted", 0)
    assert reply.status_code in BLOCKED, reply.text
    assert await detail(case, row) == before
    changes = await case.db.scalars(select(AuditLog).where(AuditLog.record_id == row.inspection_id))
    assert list(changes) == []
