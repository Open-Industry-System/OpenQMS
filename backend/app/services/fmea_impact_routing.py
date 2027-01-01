"""Conservative routing of the signed D4 field. Never classify from D2 or a linked file."""
import re

_RULES = {
    "DFMEA": re.compile(r"设计|结构|规格|公差|刚度|功能|选材|图纸|design|stiffness|specification", re.I),
    "PFMEA": re.compile(r"制造|工艺|设备|装配|过程控制|工序|加工|换型|程序误选|拧紧|焊接|工装|夹具|"
                        r"防错|漏检|参数设置|assembly|process|fixture|recipe|machine|torque program", re.I),
}
_OBSERVATION = re.compile(r"(?:在|于)?[^，,。；;\n]{0,16}?(?:发现|检出|检测到|排除|并非|不是)(?:设计|工艺)?(?=[，,])")
_UNCERTAIN = re.compile(r"待确认|待核实|未确定|未知|不明确|可能是|疑似|尚未|无法确认|待查|uncertain|unknown", re.I)
_NORMAL = re.compile(
    r"(?:按|依照)(?:规定|规范|标准)[^，,]{0,6}(?:装配|拧紧|加工)(?:仍|也)"
    r"|(?:设计|结构|工艺|装配|设备|过程控制)(?:无异常|未见异常|符合要求|已排除)"
)


def root_parts(text: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in re.split(r"[；;。\n]+", text) if p.strip())


def classify(text: str) -> dict[str, tuple[int, ...]]:
    grouped = {}
    for index, part in enumerate(root_parts(text)):
        cause = _NORMAL.sub("", _OBSERVATION.sub("", part))
        cause = re.sub(r"(?:在|于)?(?:装配|加工|制造|焊接|设计|工序|设备|过程)[^，,]{0,8}?(?:发现|检出|检测到)", "", cause)
        cause = re.sub(r"(?:排除|并非|不是|无关|非)(?:设计|结构|工艺|装配|设备|过程控制)", "", cause)
        kinds = [] if _UNCERTAIN.search(cause) else [key for key, rule in _RULES.items() if rule.search(cause)]
        for key in kinds or ["unknown"]:
            grouped.setdefault(key, []).append(index)
    return {key: tuple(indices) for key, indices in grouped.items()}


def request_key(material, target, automation, attempt, mapping_id):
    """A change of the report's other targets must not invalidate this one."""
    from hashlib import sha256

    identity = (material.binding.model_dump_json(), target.fmea_id, target.version_id,
                target.sha256_hash, target.scope_generation, target.fmea_type, automation.deployment_id, mapping_id)
    return "auto-v1:" + sha256(repr(identity).encode()).hexdigest() + f":{attempt}"
