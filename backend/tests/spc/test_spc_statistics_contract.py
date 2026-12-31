"""SPC-05, -06, and -08 through -11 statistical business gates."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.services.spc_calculation_engine import (
    calculate_c_limits,
    calculate_np_limits,
    calculate_p_limits,
    calculate_u_limits,
    evaluate_western_electric,
)

CHARACTERISTICS = "/api/spc/inspection-characteristics"
SAMPLED_AT = datetime(2026, 11, 20, 8, tzinfo=UTC)
# Tolerate four-place display rounding in measurements and proportion limits.
DISPLAY_TOLERANCE = 0.00005
PUMP_BASELINE = (
    (0.044, 0.050, 0.056),
    (0.041, 0.050, 0.059),
    (0.047, 0.050, 0.053),
)
PUMP_LIMITS = {
    "cl": 0.050,
    "lcl": 0.037724,
    "ucl": 0.062276,
    "r_cl": 0.012,
    "r_lcl": 0,
    "r_ucl": 0.030888,
}
# Subgroup means are exactly .056 mm. The pooled subgroup standard deviation
# and Rbar/d2 both round to .010 mm with these three ranges.
STABLE_CPU_SAMPLES = (
    (0.0543, 0.056, 0.0577),
    (0.047, 0.056, 0.065),
    (0.0413, 0.056, 0.0707),
)


def chart_rules(*enabled):
    return {f"rule_{rule}": rule in enabled for rule in range(1, 9)}


def accepted(response):
    assert response.status_code in {200, 201}, response.text
    return response.json()


async def open_chart(client, *, chart_type="xbar_r", subgroup_size=3, spec_lower=0.0, rules=(1,), **extra):
    data = accepted(
        await client.post(
            CHARACTERISTICS,
            json={
                "product_line": "DC-DC-100",
                "process_name": f"OP20{uuid4().hex[:8]}",
                "characteristic_name": "PC-20",
                "chart_type": chart_type,
                "subgroup_size": subgroup_size,
                "spec_lower": spec_lower,
                "spec_upper": 0.100,
                "rules_config": chart_rules(*rules),
                **extra,
            },
        )
    )
    return f"{CHARACTERISTICS}/{data['ic_id']}"


async def sample(client, url, number, *, values=(), count_pair=None):
    payload = {
        "batch_no": f"PV42-{number:03d}",
        "sampled_at": (SAMPLED_AT + timedelta(minutes=number)).isoformat(),
        "values": values,
    }
    if count_pair is not None:
        payload["inspected_count"], payload["defect_count"] = count_pair
    return accepted(await client.post(url + "/samples", json=payload))


async def write_subgroups(client, url, subgroups):
    for number, values in enumerate(subgroups, start=1):
        await sample(client, url, number, values=values)


async def freeze_limits(client, url):
    accepted(await client.post(url + "/lock-limits", json={"locked": True}))
    snapshots = accepted(await client.get(url + "/snapshots"))
    active = [version for version in snapshots if version["is_active"]]
    assert len(active) == 1, snapshots
    return active[0]


async def alarms(client, url):
    return accepted(await client.get(url + "/alarms"))["items"]


def describe_reason(payload, *expected_terms):
    return any(term in json.dumps(payload, ensure_ascii=False).lower() for term in expected_terms)


def assert_pending(result, *reason_terms):
    assert (result.get("status") or result.get("grade")) in {
        "pending_evaluation",
        "待评估",
    }, f"缺少正式判定依据时能力应标待评估，实际为 {result!r}"
    assert describe_reason(result, *reason_terms), f"应说明暂缓判定的具体原因，实际为 {result!r}"


@pytest.mark.parametrize(
    "engine,pairs,expected,point_limits",
    [
        pytest.param(
            calculate_p_limits,
            ((100, 2), (200, 8)),
            {"cl": 1 / 30},
            ((0.0871849814, 0.0714121989), (0.0, 0.0)),
            id="p-weighted-proportion",
        ),
        pytest.param(
            calculate_np_limits,
            ((100, 2), (100, 8)),
            {"cl": 5.0, "ucl": 11.5383484153, "lcl": 0},
            None,
            id="np-fixed-count",
        ),
        pytest.param(
            calculate_c_limits,
            ((1, 2), (1, 8)),
            {"cl": 5.0, "ucl": 11.7082039325, "lcl": 0},
            None,
            id="c-multiple-defects-per-unit",
        ),
        pytest.param(
            calculate_u_limits,
            ((20, 3), (40, 11)),
            {"cl": 7 / 30},
            ((0.5573703683, 0.4624621181), (0.0, 0.0042045486)),
            id="u-weighted-rate",
        ),
    ],
)
def test_spc06_count_chart_limit_formulas(engine, pairs, expected, point_limits):
    limits = engine([{"inspected_count": n, "defect_count": k} for n, k in pairs])
    assert {key: limits[key] for key in expected} == pytest.approx(expected, abs=DISPLAY_TOLERANCE)
    if point_limits is not None:
        upper, lower = point_limits
        assert limits["ucl_list"] == pytest.approx(upper, abs=DISPLAY_TOLERANCE)
        assert limits["lcl_list"] == pytest.approx(lower, abs=DISPLAY_TOLERANCE)


def test_spc06_probability_upper_limit_is_clipped_at_100_percent():
    limits = calculate_p_limits(
        [
            {"inspected_count": 2, "defect_count": 2},
            {"inspected_count": 2, "defect_count": 1},
        ]
    )
    assert limits["cl"] == pytest.approx(0.75)
    assert limits["ucl_list"] == [1.0, 1.0]
    assert limits["lcl_list"] == [0.0, 0.0]


def test_spc06_defects_per_unit_can_exceed_one():
    limits = calculate_u_limits(
        [
            {"inspected_count": 2, "defect_count": 5},
            {"inspected_count": 2, "defect_count": 3},
        ]
    )
    assert limits["cl"] == pytest.approx(2.0)
    assert limits["ucl_list"] == pytest.approx([5.0, 5.0])
    assert limits["lcl_list"] == [0.0, 0.0]


RULE_CASES = [
    pytest.param(1, [13.01], [12.99], [13, 7], id="rule1-control-limit"),
    pytest.param(2, [10.5] * 9, [10.5] * 8, [10.5] * 8 + [10], id="rule2-same-side"),
    pytest.param(
        3,
        [8, 9, 9.5, 10, 11, 12],
        [8, 9, 9.5, 10, 11],
        [8, 9, 9.5, 10, 11, 11],
        id="rule3-strict-trend",
    ),
    pytest.param(
        4,
        [9.5, 10.5] * 7,
        [9.5, 10.5] * 6 + [9.5],
        [10.5, 9.5] * 6 + [10.5, 10.5],
        id="rule4-strict-alternation",
    ),
    pytest.param(5, [12.1, 10, 12.2], [12.1, 10, 7.9], [12.0, 10, 12.2], id="rule5-two-of-three"),
    pytest.param(
        6,
        [11.1, 11.2, 10, 11.3, 11.4],
        [11.1, 11.2, 10, 8.7, 8.6],
        [11.0, 11.2, 10, 11.3, 11.4],
        id="rule6-four-of-five",
    ),
    pytest.param(7, [10] * 14 + [11], [10] * 14, [10] * 14 + [11.01], id="rule7-near-center"),
    pytest.param(
        8,
        [11.5, 8.5] * 4,
        [11.5] * 8,
        [11.5, 8.5] * 3 + [11.0, 8.5],
        id="rule8-both-sides-outside",
    ),
]


@pytest.mark.parametrize("rule,hit,miss,boundary", RULE_CASES)
def test_spc08_each_rule_has_a_match_nonmatch_and_boundary(rule, hit, miss, boundary):
    control_limits = {"cl": 10, "ucl": 13, "lcl": 7}
    assert [
        (alarm["rule_no"], alarm["batch_index"])
        for alarm in evaluate_western_electric(hit, control_limits, chart_rules(rule))
    ] == [(rule, len(hit) - 1)]
    assert evaluate_western_electric(miss, control_limits, chart_rules(rule)) == []
    assert evaluate_western_electric(boundary, control_limits, chart_rules(rule)) == []
    assert evaluate_western_electric(hit, control_limits, chart_rules()) == []


@pytest.mark.asyncio
@pytest.mark.requires_db
class TestSpcStatistics:
    async def test_spc05_xbar_r_control_limits_and_plotted_points(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, PUMP_BASELINE)
        chart = accepted(await admin_client.get(url + "/chart-data"))
        assert {name: chart["limits"][name] for name in PUMP_LIMITS} == pytest.approx(
            PUMP_LIMITS,
            abs=DISPLAY_TOLERANCE,
        )
        assert [p["x_value"] for p in chart["data_points"]] == pytest.approx([0.050] * 3)
        assert [p["r_value"] for p in chart["data_points"]] == pytest.approx([0.012, 0.018, 0.006])

    async def test_spc05_imr_uses_adjacent_measurements_and_no_first_range(self, admin_client):
        url = await open_chart(admin_client, chart_type="imr", subgroup_size=1)
        await write_subgroups(admin_client, url, ((4.0,), (6.0,), (5.0,), (8.0,)))
        chart = accepted(await admin_client.get(url + "/chart-data"))
        points = chart["data_points"]
        assert [point["x_value"] for point in points] == [4, 6, 5, 8]
        assert points[0]["r_value"] is None
        assert [point["r_value"] for point in points[1:]] == [2, 1, 3]
        assert chart["limits"] == pytest.approx(
            {
                "cl": 5.75,
                "ucl": 11.07,
                "lcl": 0.43,
                "r_cl": 2,
                "r_ucl": 6.534,
                "r_lcl": 0,
            }
        )

    @pytest.mark.parametrize(
        "chart_type,pairs,expected",
        [
            ("p", ((100, 2), (200, 8)), (0.02, 0.04)),
            ("np", ((100, 2), (100, 8)), (2, 8)),
            ("c", ((100, 2), (100, 8)), (2, 8)),
            ("u", ((20, 3), (40, 11)), (0.15, 0.275)),
        ],
    )
    async def test_spc06_each_count_chart_plots_the_right_statistic(self, admin_client, chart_type, pairs, expected):
        url = await open_chart(admin_client, chart_type=chart_type, subgroup_size=1)
        for number, pair in enumerate(pairs, start=1):
            await sample(admin_client, url, number, count_pair=pair)
        chart = accepted(await admin_client.get(url + "/chart-data"))
        assert [p["x_value"] for p in chart["data_points"]] == pytest.approx(expected)

    @pytest.mark.parametrize(
        "counts,reason",
        [
            pytest.param([0], ("insufficient", "不足"), id="insufficient-subgroups"),
            pytest.param([0, 0, 0], ("zero_variation", "全零", "均为零", "全为零", "变差为零"), id="all-zero"),
        ],
    )
    async def test_spc06_degenerate_count_limits_explain_the_limitation(self, admin_client, counts, reason):
        url = await open_chart(admin_client, chart_type="p", subgroup_size=1)
        for number, defects in enumerate(counts, start=1):
            await sample(admin_client, url, number, count_pair=(100, defects))
        chart = accepted(await admin_client.get(url + "/chart-data"))
        assert len(chart["data_points"]) == len(counts)
        assert describe_reason(chart, *reason), f"计数图控制限估计应说明限制，实际为 {chart!r}"

    @pytest.mark.parametrize("chart_type", ["p", "np", "c", "u"])
    async def test_spc08_count_charts_raise_only_the_configured_point_limit_alarm(self, admin_client, chart_type):
        url = await open_chart(admin_client, chart_type=chart_type, subgroup_size=1, rules=(1, 2))
        await sample(admin_client, url, 1, count_pair=(100, 5))
        await sample(admin_client, url, 2, count_pair=(100, 5))
        await freeze_limits(admin_client, url)
        for number in range(3, 12):
            await sample(admin_client, url, number, count_pair=(100, 4))
        assert await alarms(admin_client, url) == []
        outlier = await sample(admin_client, url, 12, count_pair=(100, 50))
        assert {(alarm["batch_id"], alarm["rule_no"]) for alarm in await alarms(admin_client, url)} == {
            (outlier["batch_id"], 1),
        }

    async def test_spc08_imr_persists_an_mr_alarm_when_individual_readings_stay_in_control(self, admin_client):
        url = await open_chart(admin_client, chart_type="imr", subgroup_size=1)
        await write_subgroups(admin_client, url, ((0.050,), (0.051,), (0.050,), (0.051,), (0.050,)))
        await freeze_limits(admin_client, url)
        await sample(admin_client, url, 6, values=(0.0484,))
        jump = await sample(admin_client, url, 7, values=(0.0526,))
        chart = accepted(await admin_client.get(url + "/chart-data"))
        point, limits = chart["data_points"][-1], chart["limits"]
        assert limits["lcl"] < point["x_value"] < limits["ucl"]
        assert point["r_value"] > limits["r_ucl"]
        observed = await alarms(admin_client, url)
        assert any(a["batch_id"] == jump["batch_id"] and a["rule_no"] == 1 for a in observed), (
            f"I 点仍在控制限内，MR 超限应产生独立告警，实际告警为 {observed!r}"
        )

    async def test_spc08_imr_persists_an_individual_alarm_when_moving_range_stays_in_control(self, admin_client):
        url = await open_chart(admin_client, chart_type="imr", subgroup_size=1)
        await write_subgroups(admin_client, url, ((0.050,), (0.051,), (0.050,), (0.051,), (0.050,)))
        await freeze_limits(admin_client, url)
        await sample(admin_client, url, 6, values=(0.052,))
        outlier = await sample(admin_client, url, 7, values=(0.0532,))
        chart = accepted(await admin_client.get(url + "/chart-data"))
        point, limits = chart["data_points"][-1], chart["limits"]
        assert point["x_value"] > limits["ucl"] and point["r_value"] < limits["r_ucl"]
        assert [(a["batch_id"], a["rule_no"]) for a in await alarms(admin_client, url)] == [
            (outlier["batch_id"], 1),
        ]

    async def test_spc08_disabling_a_rule_changes_future_alarms_without_erasing_previous_ones(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, PUMP_BASELINE)
        await freeze_limits(admin_client, url)
        before = await sample(admin_client, url, 4, values=(0.064, 0.065, 0.066))
        (previous,) = await alarms(admin_client, url)
        assert previous["batch_id"] == before["batch_id"]
        accepted(await admin_client.put(url, json={"rules_config": chart_rules()}))
        await sample(admin_client, url, 5, values=(0.066, 0.067, 0.068))
        assert [a["alarm_id"] for a in await alarms(admin_client, url)] == [previous["alarm_id"]]

    async def test_spc08_persisted_alarm_keeps_the_rule_and_control_limit_identity(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, PUMP_BASELINE)
        version = await freeze_limits(admin_client, url)
        outlier = await sample(admin_client, url, 4, values=(0.064, 0.065, 0.066))
        (previous,) = await alarms(admin_client, url)
        assert (previous["batch_id"], previous["rule_no"], previous["severity"]) == (
            outlier["batch_id"],
            1,
            "critical",
        )
        accepted(await admin_client.put(url, json={"rules_config": chart_rules(2)}))
        (alarm,) = await alarms(admin_client, url)
        assert alarm == previous
        assert alarm.get("limit_snapshot_id") == version["snapshot_id"], (
            f"告警应携带触发时的控制限版本 {version['snapshot_id']}，实际为 {alarm!r}"
        )
        assert alarm.get("rule_version"), f"告警应携带触发时的规则版本，实际为 {alarm!r}"
        assert alarm.get("sampled_at") and datetime.fromisoformat(alarm["sampled_at"]) == datetime.fromisoformat(
            outlier["sampled_at"]
        )

    async def test_spc09_out_of_control_mean_can_have_zero_nonconforming_measurements(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, PUMP_BASELINE)
        version = await freeze_limits(admin_client, url)
        outlier = await sample(admin_client, url, 4, values=(0.064, 0.065, 0.066))
        chart = accepted(await admin_client.get(url + "/chart-data"))
        assert chart["limits"]["ucl"] == version["ucl"] == pytest.approx(0.062276, abs=DISPLAY_TOLERANCE)
        assert chart["data_points"][-1]["x_value"] == pytest.approx(0.065)
        assert all(value <= 0.100 for value in outlier["values"])
        assert [(a["batch_id"], a["rule_no"]) for a in await alarms(admin_client, url)] == [
            (outlier["batch_id"], 1),
        ]
        assert accepted(await admin_client.get(url + "/capability"))["actual_ppm"] == 0

    async def test_spc09_single_nonconformance_keeps_the_independent_range_alarm(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, PUMP_BASELINE)
        await freeze_limits(admin_client, url)
        outlier = await sample(admin_client, url, 4, values=(0.021, 0.025, 0.104))
        chart = accepted(await admin_client.get(url + "/chart-data"))
        point, limits = chart["data_points"][-1], chart["limits"]
        assert limits["lcl"] < point["x_value"] < limits["ucl"]
        assert point["r_value"] == pytest.approx(0.083) and point["r_value"] > limits["r_ucl"]
        assert accepted(await admin_client.get(url + "/capability"))["actual_ppm"] == pytest.approx(
            83_333.33,
            abs=0.01,
        )
        observed = await alarms(admin_client, url)
        assert any(a["batch_id"] == outlier["batch_id"] and a["rule_no"] == 1 for a in observed), (
            f"均值仍在控制限内，极差超限应产生独立告警，实际告警为 {observed!r}"
        )

    async def test_spc10_two_sided_capability_preserves_distinct_within_and_overall_variation(self, admin_client):
        url = await open_chart(admin_client, spec_lower=0.010)
        # The subgroup means are .040, .056 and .072 mm, all inside the X̄ limits.
        # The within sigma is .010 mm; the overall sample sigma is .0163399816 mm.
        await write_subgroups(
            admin_client,
            url,
            (
                (0.0383, 0.040, 0.0417),
                (0.047, 0.056, 0.065),
                (0.0573, 0.072, 0.0867),
            ),
        )
        result = accepted(await admin_client.get(url + "/capability"))
        assert {metric: result[metric] for metric in ("cp", "cpk", "pp", "ppk")} == pytest.approx(
            {
                "cp": 1.500,
                "cpk": 1.467,
                "pp": 0.918,
                "ppk": 0.898,
            },
            abs=0.001,
        )

    async def test_spc10_upper_only_spec_gives_cpu_and_ppu_without_two_sided_indices(self, admin_client):
        url = await open_chart(admin_client, spec_lower=None)
        await write_subgroups(admin_client, url, STABLE_CPU_SAMPLES)
        result = accepted(await admin_client.get(url + "/capability"))
        assert result["cpu"] == pytest.approx(1.467, abs=0.001)
        assert result["ppu"] == pytest.approx(1.694, abs=0.001)
        for metric in ("cp", "cpk", "cpl", "pp", "ppk", "ppl"):
            assert result.get(metric) is None, f"单侧上规格不适用 {metric}，实际为 {result!r}"
        assert describe_reason(result, "one_sided", "single_sided", "单侧", "未设置下规格"), result

    async def test_spc10_report_records_which_specification_version_it_used(self, admin_client):
        url = await open_chart(admin_client, spec_lower=0.010)
        await write_subgroups(admin_client, url, STABLE_CPU_SAMPLES)
        first = accepted(await admin_client.get(url + "/capability"))
        accepted(await admin_client.put(url, json={"spec_upper": 0.075}))
        second = accepted(await admin_client.get(url + "/capability"))
        assert second["cpu"] < first["cpu"], "规格上限收紧应降低 CPU"
        assert first.get("spec_version") and second.get("spec_version"), "能力报告应给出所用规格版本"
        assert first["spec_version"] != second["spec_version"]

    async def test_spc10_zero_sigma_has_a_reason_and_no_valid_capability_index(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, [(0.05, 0.05, 0.05)] * 3)
        result = accepted(await admin_client.get(url + "/capability"))
        assert_pending(result, "zero_variation", "zero_sigma", "变差为零", "标准差为零")
        assert all(result.get(name) is None for name in ("cp", "cpk", "pp", "ppk"))

    async def test_spc10_invalid_specification_cannot_produce_a_formal_result(self, admin_client):
        url = await open_chart(admin_client, spec_lower=0.010)
        await write_subgroups(admin_client, url, STABLE_CPU_SAMPLES)
        update = await admin_client.put(url, json={"spec_upper": 0.005})
        if update.status_code in {400, 409, 422}:
            current = accepted(await admin_client.get(url))
            assert current["spec_upper"] == 0.100 and current["spec_lower"] == 0.010
            assert describe_reason(update.json(), "spec_upper", "specification", "规格"), update.text
        else:
            accepted(update)
            report = accepted(await admin_client.get(url + "/capability"))
            assert_pending(report, "invalid_spec", "无有效规格", "规格不合法", "上限小于")
            assert all(report.get(name) is None for name in ("cp", "cpk", "pp", "ppk"))

    async def test_spc10_observed_nonconformance_preserves_the_sample_denominator(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, (*PUMP_BASELINE, (0.021, 0.025, 0.104)))
        result = accepted(await admin_client.get(url + "/capability"))
        assert result["actual_ppm"] == pytest.approx(83_333.33, abs=0.01)
        assert (result.get("observed_nonconforming_count"), result.get("observed_sample_count")) == (1, 12), (
            f"实测不合格率应能追溯到 1 件不合格和 12 件实际测量，实际为 {result!r}"
        )

    @pytest.mark.parametrize("threshold,expected_status", [(1.33, "达标"), (1.67, "未达标")])
    async def test_spc11_project_threshold_and_version_explain_the_formal_decision(
        self, admin_client, threshold, expected_status
    ):
        # This project selects the upper-side index for its decision. The
        # absence of a lower specification is exercised separately under SPC-10.
        criterion = {
            "version": f"PV42-PC20-{threshold}",
            "index": "cpu",
            "threshold": threshold,
            "minimum_sample_count": 9,
        }
        url = await open_chart(admin_client, capability_criterion=criterion)
        await write_subgroups(admin_client, url, STABLE_CPU_SAMPLES)
        result = accepted(await admin_client.get(url + "/capability"))
        actual_criterion = result.get("criterion") or {}
        assert {key: actual_criterion.get(key) for key in criterion} == criterion, (
            f"应返回项目准则及版本，实际为 {result!r}"
        )
        assert result["cpu"] == pytest.approx(1.467, abs=0.001)
        assert result.get("status") == expected_status

    async def test_spc11_an_unstable_process_stays_pending_despite_high_indices(self, admin_client):
        url = await open_chart(admin_client)
        await write_subgroups(admin_client, url, PUMP_BASELINE)
        await freeze_limits(admin_client, url)
        await sample(admin_client, url, 4, values=(0.064, 0.065, 0.066))
        assert await alarms(admin_client, url)
        result = accepted(await admin_client.get(url + "/capability"))
        assert result["cpu"] > 1.33, "验收数据应达示例数值门槛，以检验失控条件是否独立校验"
        assert_pending(result, "unstable", "out_of_control", "失控", "不稳定")

    async def test_spc11_below_the_project_sample_minimum_stays_pending(self, admin_client):
        url = await open_chart(
            admin_client,
            capability_criterion={
                "version": "PV42-PC20-MIN30",
                "index": "cpu",
                "threshold": 1.33,
                "minimum_sample_count": 30,
            },
        )
        await write_subgroups(admin_client, url, STABLE_CPU_SAMPLES)
        result = accepted(await admin_client.get(url + "/capability"))
        assert_pending(result, "insufficient_samples", "样本不足", "样本量不足", "样本量未达到")

    async def test_spc11_count_chart_can_return_the_selected_alternative_batch_evidence(self, admin_client):
        url = await open_chart(
            admin_client,
            chart_type="p",
            subgroup_size=1,
            capability_criterion={
                "version": "PV42-SC20-BATCH-V1",
                "method": "batch_conformance",
                "minimum_sample_count": 2,
            },
        )
        await sample(admin_client, url, 1, count_pair=(100, 0))
        await sample(admin_client, url, 2, count_pair=(200, 0))
        response = await admin_client.get(url + "/capability")
        assert response.status_code == 200, f"计数场景应能返回配置的批次符合性证据及适用范围，实际为 {response.text}"
        result = response.json()
        assert all(result.get(metric) is None for metric in ("cp", "cpk", "pp", "ppk")), result
        evidence = result.get("alternative_evidence") or {}
        assert evidence.get("method") == "batch_conformance"
        assert evidence.get("criterion_version") == "PV42-SC20-BATCH-V1"
        assert (evidence.get("inspected_count"), evidence.get("nonconforming_count")) == (300, 0)

    async def test_spc11_capability_source_evidence_can_be_carried_into_ppap(self, admin_client):
        url = await open_chart(
            admin_client,
            product_no="PV-42",
            capability_criterion={
                "version": "PV42-PC20-PPAP-V1",
                "index": "cpu",
                "threshold": 1.33,
                "minimum_sample_count": 9,
            },
        )
        await write_subgroups(admin_client, url, STABLE_CPU_SAMPLES)
        snapshot = await freeze_limits(admin_client, url)
        chart = accepted(await admin_client.get(url))
        result = accepted(await admin_client.get(url + "/capability"))
        source = result.get("source") or {}
        expected_source = {
            "product_no": "PV-42",
            "product_line": chart["product_line"],
            "process_name": chart["process_name"],
            "characteristic_name": chart["characteristic_name"],
            "limit_snapshot_id": snapshot["snapshot_id"],
            "criterion_version": "PV42-PC20-PPAP-V1",
        }
        assert {key: source.get(key) for key in expected_source} == expected_source, (
            f"供 PPAP 使用的能力证据应能回查产品、工序、特性、控制限和准则，实际为 {result!r}"
        )
        assert source.get("spec_version")
        assert datetime.fromisoformat(source["sampled_from"]) == SAMPLED_AT + timedelta(minutes=1)
        assert datetime.fromisoformat(source["sampled_through"]) == SAMPLED_AT + timedelta(minutes=3)


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_spc08_bounded_trial_and_frozen_alerts_preserve_history(db, admin_client):
    """Historical outliers must not turn a single write into a replay of all alerts."""
    from uuid import UUID

    from sqlalchemy import event, insert

    from app.models.spc import InspectionCharacteristic, SampleBatch, SampleValue

    url = await open_chart(admin_client)
    ic = await db.get(InspectionCharacteristic, UUID(url.rsplit("/", 1)[1]))
    keys = [uuid4() for _ in range(420)]
    extreme = (0.080, 0.081, 0.082)

    async def seed(first, stop):
        await db.execute(insert(SampleBatch), [
            dict(batch_id=keys[i], ic_id=ic.ic_id, factory_id=ic.factory_id, batch_no=f"B{i}",
                 sampled_at=SAMPLED_AT + timedelta(minutes=2 * i), subgroup_size=3)
            for i in range(first, stop)
        ])
        await db.execute(insert(SampleValue), [
            dict(batch_id=keys[i], factory_id=ic.factory_id, sequence_no=j, value=v)
            for i in range(first, stop)
            for j, v in enumerate(PUMP_BASELINE[0] if 44 <= i < 300 else extreme, start=1)
        ])

    await seed(0, 300)
    snapshot = await freeze_limits(admin_client, url)
    assert snapshot["baseline_evidence"]["sample_ids"] == [str(k) for k in keys[44:300]]
    assert float(snapshot["cl"]) == pytest.approx(0.05)
    await seed(300, 420)
    reads = []

    def record_queries(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and "FROM spc_alarms" in statement:
            reads.append(statement)

    connection = (await db.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", record_queries)
    try:
        appended = await sample(admin_client, url, 841, values=extreme)
        assert 1 <= len(reads) <= 2
        reads.clear()
        late = await sample(admin_client, url, 701, values=extreme)
        assert 1 <= len(reads) <= 2
    finally:
        event.remove(connection, "before_cursor_execute", record_queries)
    affected = {appended["batch_id"], late["batch_id"], *(str(k) for k in keys[351:365])}
    assert {a["batch_id"] for a in await alarms(admin_client, url)} == affected
    chart = accepted(await admin_client.get(url + "/chart-data"))
    assert chart["total_batches"] == 422
    assert chart["limits"]["cl"] == pytest.approx(0.05)


@pytest.mark.asyncio
@pytest.mark.requires_db
async def test_spc08_incremental_rule_seven_keeps_fourteen_predecessors(admin_client):
    url = await open_chart(admin_client, rules=(7,))
    await write_subgroups(admin_client, url, PUMP_BASELINE)
    await freeze_limits(admin_client, url)
    for number in range(4, 15):
        await sample(admin_client, url, number, values=PUMP_BASELINE[0])
    assert not await alarms(admin_client, url)
    point = await sample(admin_client, url, 15, values=PUMP_BASELINE[0])
    assert [(alarm["batch_id"], alarm["rule_no"]) for alarm in await alarms(admin_client, url)] == [
        (point["batch_id"], 7),
    ]


@pytest.mark.asyncio
async def test_spc_report_rejects_incomplete_history_and_excessive_output(admin_client, monkeypatch):
    from app.services import spc_report_service as reports

    url = await open_chart(admin_client)
    await write_subgroups(admin_client, url, PUMP_BASELINE)
    await freeze_limits(admin_client, url)
    await sample(admin_client, url, 4, values=(0.064, 0.065, 0.066))
    good = await admin_client.get(url + "/report")
    assert good.status_code == 200 and "过程能力" in good.text and "判异" in good.text
    for key in ("MAX_BATCHES", "MAX_READINGS", "MAX_SNAPSHOTS", "MAX_ALARMS", "MAX_MARKDOWN"):
        with monkeypatch.context() as patch:
            patch.setattr(reports, key, 0)
            denied = await admin_client.get(url + "/report")
            assert denied.status_code == 422 and denied.json()["detail"] == "REPORT_LIMIT", (key, denied.text)
