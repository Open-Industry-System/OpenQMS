"""Exercise the standalone Markdown reader with known-good and damaged results."""

import subprocess
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).parent
REPORT = (TEST_DIR / "fixtures/pfmea-result-example.md").read_text(encoding="utf-8")
BANDS = """| S | O | D | RPN | AP | 企业风险等级 |
|---|---|---|---|---|---|
| 7 | 5 | 2 | 70 | M | 第一档 |
| 9 | 8 | 1 | 72 | H | 第二档 |
| 3 | 8 | 3 | 72 | L | 第二档 |
| 5 | 5 | 3 | 75 | L | 第二档 |
"""


def check(tmp_path, case, text):
    export = tmp_path / "export.md"
    export.write_text(text, encoding="utf-8")
    return subprocess.run(  # noqa: S603 -- Fixed Python and local script, with no shell.
        [sys.executable, str(TEST_DIR / "pfmea_report_gate.py"), case, str(export)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_pf10_reader_accepts_reference_report(tmp_path):
    result = check(tmp_path, "pump", REPORT)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("original", "damaged"),
    [
        ("OP20 | 密封圈装配", "OP99 | 密封圈装配"),
        ("设备的导向套磨损使密封圈偏斜", "人员返工时密封圈受力不均"),
        ("失去泵的辅助功能，S=6", "失去泵的辅助功能，S=8"),
        ("预防控制 · 换班点检", "预防控制 · 返工压装标准作业"),
        ("8 | 4 | 5 | M | 160", "8 | 4 | 5 | M | 64"),
        ("8 | 2 | 3 | L | 48", "8 | 2 | 3 | M | 48"),
        ("密封圈装配到位（SC）", "密封圈装配到位"),
        ("PV-017", "PV-099"),
    ],
    ids=["operation", "cause", "impact", "control", "initial", "revised", "special-characteristic", "evidence"],
)
def test_pf10_reader_rejects_changed_values(tmp_path, original, damaged):
    assert original in REPORT
    result = check(tmp_path, "pump", REPORT.replace(original, damaged, 1))
    assert result.returncode == 1
    assert "AssertionError" in result.stderr


def test_pf18_reader_accepts_same_rpn_different_ap_with_and_without_policy(tmp_path):
    configured = check(tmp_path, "bands", BANDS)
    assert configured.returncode == 0, configured.stderr
    unconfigured = check(tmp_path, "no-bands", BANDS.replace("第一档", "待定").replace("第二档", "待定"))
    assert unconfigured.returncode == 0, unconfigured.stderr


@pytest.mark.parametrize(
    ("case", "text"),
    [
        ("bands", BANDS.replace("72 | H", "72 | L")),
        ("bands", BANDS.replace("72 | H | 第二档", "72 | H | 第一档")),
        ("bands", BANDS.replace("75 | L", "70 | L")),
        ("no-bands", BANDS),
    ],
    ids=["wrong-ap", "wrong-boundary", "wrong-rpn", "fallback"],
)
def test_pf18_reader_rejects_bad_scores_or_bands(tmp_path, case, text):
    result = check(tmp_path, case, text)
    assert result.returncode == 1
    assert "AssertionError" in result.stderr
