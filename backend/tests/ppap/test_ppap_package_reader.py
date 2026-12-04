"""Exercise PPAP-15's independent file reader with intact and damaged bundles."""

from pathlib import Path
from zipfile import ZipFile

import pytest

from tests.ppap.ppap_package_gate import check_package

MANIFEST = (Path(__file__).parent / "fixtures/ppap-pv42-archive.md").read_text(encoding="utf-8")
CUSTOMER = "\n".join(
    row for row in MANIFEST.split("\n## 客户决定")[0].splitlines()
    if "留存备查" not in row and "不适用" not in row
)
OUTBOUND = {"psw.md", "control-plan.md", "dimensions.md"}
INTERNAL = OUTBOUND | {"pfmea.md", "msa.md", "spc.md"}


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "PV-42-V1.zip"

    def validate(manifest, files, audience="internal"):
        with ZipFile(path, "w") as package:
            package.writestr("manifest.md", manifest)
            for filename in sorted(files):
                package.writestr(filename, f"# PV-42 证据样例 {filename}\n")
        check_package(path, audience=audience, package_no="PPAP-PV42", factory="苏州工厂")

    return validate


def test_ppap15_reads_archived_decision_and_materials(archive):
    archive(MANIFEST, INTERNAL)


def test_ppap15_reproduces_only_the_submitted_package(archive):
    archive(CUSTOMER, OUTBOUND, "customer")


@pytest.mark.parametrize(
    ("before", "after", "error"),
    [
        ("图纸版本　B", "图纸版本　A", "图纸版本"),
        ("试生产批次　PV42-TR01", "试生产批次　PV42-DEV", "试生产批次"),
        ("客户要求版本　CSR-A-V1", "客户要求版本　CSR-B-V1", "客户要求版本"),
        ("CP-PV42 V2", "CP-PV42 V1", "控制计划"),
        ("过程 FMEA | 留存备查", "过程 FMEA | 提交", "过程 FMEA"),
        ("决定类型　临时批准", "决定类型　正式批准", "决定类型"),
        ("对应提交版本　V1", "对应提交版本　V2", "对应提交版本"),
        ("授权数量　120 件", "授权数量　121 件", "授权数量"),
    ],
)
def test_ppap15_rejects_changed_scope_version_or_decision(archive, before, after, error):
    assert before in MANIFEST
    with pytest.raises(AssertionError, match=error):
        archive(MANIFEST.replace(before, after, 1), INTERNAL)


def test_ppap15_rejects_missing_submitted_file(archive):
    with pytest.raises(AssertionError, match="附件缺失"):
        archive(CUSTOMER, OUTBOUND - {"psw.md"}, "customer")


def test_ppap15_rejects_retained_evidence_in_customer_download(archive):
    with pytest.raises(AssertionError, match="清单外文件"):
        archive(CUSTOMER, OUTBOUND | {"pfmea.md"}, "customer")
