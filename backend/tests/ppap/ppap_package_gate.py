"""Validate the readable index and attachments of the PPAP-15 pump fixture."""

import argparse
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

SUBMIT = {
    "零件提交保证书（PSW）": ("PSW-PV42 V1", "psw.md"),
    "控制计划": ("CP-PV42 V2", "control-plan.md"),
    "尺寸结果": ("DIM-PV42 V2", "dimensions.md"),
}
RETAIN = {
    "过程 FMEA": ("PFMEA-PV42 V1", "pfmea.md"),
    "MSA": ("MSA-PV42 V1", "msa.md"),
    "初始过程研究": ("SPC-PV42 V1", "spc.md"),
}


def _check_fields(source: str, expected: dict[str, str]) -> None:
    fields = dict(
        line.removeprefix("- ").split("　", 1)
        for line in source.splitlines()
        if line.startswith("- ")
    )
    for name, value in expected.items():
        assert fields.get(name) == value, f"{name}应为 {value}"


def check_package(path: Path, *, audience: str, package_no: str, factory: str) -> None:
    assert audience in {"internal", "customer"}
    with ZipFile(path) as package:
        names = [entry.filename for entry in package.infolist() if not entry.is_dir()]
        assert len(set(names)) == len(names), "资料包含同名文件"
        indexes = [name for name in names if PurePosixPath(name).name == "manifest.md"]
        assert len(indexes) == 1, "资料包应有且仅有一份 Markdown 清单 manifest.md"
        index, = indexes
        document = package.read(index).decode("utf-8").split("\n## ")
        sections = dict(section.split("\n", 1) for section in document[1:])
        _check_fields(document[0], {
            "提交编号": package_no,
            "提交版本": "V1",
            "客户": "客户 A",
            "工厂": factory,
            "零件号": "PV-42",
            "图纸版本": "B",
            "试生产批次": "PV42-TR01",
            "提交等级": "Level 3",
            "客户要求版本": "CSR-A-V1",
        })

        assert "材料清单" in sections, "缺少材料清单"
        table = [line for line in sections["材料清单"].splitlines() if line.startswith("|")]
        assert len(table) > 2, "缺少材料记录"
        expected = {name: ("提交", *evidence) for name, evidence in SUBMIT.items()}
        if audience == "internal":
            expected.update({name: ("留存备查", *evidence) for name, evidence in RETAIN.items()})
            expected["外观批准报告"] = ("不适用", "无外观批准要求，已核对", "—")
        materials = {}
        for line in table[2:]:
            name, disposition, version, filename = (cell.strip() for cell in line.strip("|").split("|"))
            assert name not in materials, f"{name}重复列入材料清单"
            materials[name] = disposition, version, filename
        for name, evidence in expected.items():
            assert materials.get(name) == evidence, f"{name}材料处理、来源版本或附件索引有误"
        assert materials.keys() == expected.keys(), "资料包含超出提交范围的材料"

        attachments = {
            str(PurePosixPath(index).parent / filename)
            for _, _, filename in materials.values() if filename != "—"
        }
        assert set(names) - {index} == attachments, "附件缺失或含清单外文件"
        for attachment in attachments:
            assert package.read(attachment).strip(), f"{attachment}内容为空"

        if audience == "internal":
            assert "客户决定" in sections, "归档缺少客户决定"
            _check_fields(sections["客户决定"], {
                "决定类型": "临时批准",
                "回执编号": "RECEIPT-PV42-V1",
                "对应提交版本": "V1",
                "适用批次": "PV42-TR01",
                "授权数量": "120 件",
                "终止时刻": "2026-12-20T18:00:00+08:00",
            })
        else:
            assert "客户决定" not in sections, "已送出的资料包含后来登记的客户决定"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--audience", choices=("internal", "customer"), required=True)
    parser.add_argument("--package-no", required=True)
    parser.add_argument("--factory", required=True)
    args = parser.parse_args()
    check_package(args.package, audience=args.audience, package_no=args.package_no, factory=args.factory)
