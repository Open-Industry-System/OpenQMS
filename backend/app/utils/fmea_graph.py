"""Read-only FMEA risk calculations shared by lists, statistics and SPC."""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from app.state_machines.fmea_state import compute_ap


def require_rating(value: Any, field: str, location: str) -> int:
    if type(value) is not int or not 1 <= value <= 10:
        raise ValueError(f"{location}：{field}必须为 1 到 10 的整数")
    return value


def effect_severity(effect: dict, location: str, process_fmea: bool) -> int:
    if not process_fmea:
        return require_rating(effect.get("severity"), "严重度 S", location)

    assessments = effect.get("effect_assessments") or {}
    scores = []
    for key, label in (("plant", "本厂"), ("customer", "发运至工厂（客户）"), ("user", "终端用户")):
        decision = assessments.get(key) or {}
        status = decision.get("status")
        if status == "pending_verification":
            raise ValueError(f"{location}：{label}影响待核实")
        if status in ("not_applicable", "no_impact"):
            evidence = decision.get("evidence")
            if not isinstance(evidence, str) or not evidence.strip():
                raise ValueError(f"{location}：{label}影响判定缺少依据")
            continue
        scores.append(require_rating(effect.get(f"severity_{key}"), f"{label}严重度 S", location))
    if not scores:
        raise ValueError(f"{location}：缺少可用于评估的严重度 S")
    return max(scores)


def read_effect_severity(effect: dict, fmea_type: str) -> int:
    """Only historical scalar-only effects may use S without audience ratings on read."""
    detailed = bool(effect.get("effect_assessments")) or any(
        effect.get(key) is not None for key in ("severity_plant", "severity_customer", "severity_user")
    )
    try:
        return effect_severity(effect, "", fmea_type == "PFMEA" and detailed)
    except ValueError:
        return 0


def mode_severity(scores: Iterable[int]) -> int:
    highest = 0
    for score in scores:
        if type(score) is not int or not 1 <= score <= 10:
            return 0
        highest = max(highest, score)
    return highest


def rating_or_zero(value: Any) -> int:
    return value if type(value) is int and 1 <= value <= 10 else 0


def best_risk(severity: int, pairs: Iterable[tuple[int, int]]) -> dict:
    """Keep O and D on the same cause. Equal risks retain graph edge order."""
    o, d = max(pairs, key=lambda pair: pair[0] * pair[1], default=(0, 0))
    ap = compute_ap(severity, o, d)
    return dict(severity=severity, occurrence=o, detection=d,
                rpn=severity * o * d if ap else 0, ap=ap)


class GraphRisk:
    """Index the relevant edges once per graph, including shared effects and controls."""

    def __init__(self, nodes: list[dict], edges: list[dict], fmea_type: str):
        self.nodes = {n["id"]: n for n in nodes}
        self.fmea_type = fmea_type
        self.effects = defaultdict(list)
        self.causes = defaultdict(list)
        self.detections = {}
        for edge in edges:
            src, dst = edge.get("source"), edge.get("target")
            if edge.get("type") == "EFFECT_OF":
                self.effects[src].append(dst)
            elif edge.get("type") == "CAUSE_OF":
                self.causes[dst].append(src)
            elif edge.get("type") == "DETECTED_BY":
                self.detections.setdefault(src, dst)

    def severity(self, mode_id: str, change: tuple[str, str, int] | None = None) -> int:
        return mode_severity(
            change[2] if change and change[:2] == (eid, "severity")
            else read_effect_severity(self.nodes.get(eid, {}), self.fmea_type)
            for eid in self.effects.get(mode_id, ())
        )

    def pairs(self, mode_id: str, change: tuple[str, str, int] | None = None):
        for cause_id in self.causes.get(mode_id) or [None]:
            control_id = self.detections.get(cause_id, self.detections.get(mode_id))
            o = self.nodes.get(cause_id, {}).get("occurrence")
            d = self.nodes.get(control_id, {}).get("detection")
            if change and change[:2] == (cause_id, "occurrence"):
                o = change[2]
            if change and change[1] == "detection" and change[0] in (cause_id, control_id):
                d = change[2]
            yield rating_or_zero(o), rating_or_zero(d)

    def metrics(self, mode_id: str, change: tuple[str, str, int] | None = None) -> dict:
        if self.nodes.get(mode_id, {}).get("type") != "FailureMode":
            return best_risk(0, ())
        return best_risk(self.severity(mode_id, change), self.pairs(mode_id, change))


def build_rpn_rows(nodes: list[dict], edges: list[dict], fmea_type: str = "PFMEA") -> list[dict]:
    graph = GraphRisk(nodes, edges, fmea_type)
    rows = []
    for node in nodes:
        if node.get("type") == "FailureMode":
            severity = graph.severity(node["id"])
            for o, d in graph.pairs(node["id"]):
                rows.append({"severity": severity, "occurrence": o, "detection": d})
    return rows
