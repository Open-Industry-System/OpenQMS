"""Cause-owned PFMEA controls and their process-step review scope."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

from app.core.fmea_limits import check_graph_limits


@dataclass(frozen=True)
class Control:
    step_id: str
    step: str
    mode: str
    cause_id: str
    cause: str
    control_id: str
    kind: str
    name: str
    shared: bool
    detection_step_id: str | None
    detection_step: str | None

    @property
    def affected_steps(self):
        return {self.step_id, self.detection_step_id} - {None}


def controls(graph: dict) -> list[Control]:
    """Resolve unambiguous cause → mode → function → step paths only."""
    nodes = {node["id"]: node for node in graph["nodes"]}
    if len(nodes) != len(graph["nodes"]):
        raise ValueError("Ambiguous node")
    parents = defaultdict(list)
    incoming = Counter()
    cause_modes = defaultdict(list)
    for edge in graph["edges"]:
        if edge["source"] in nodes and edge["target"] in nodes:
            if edge.get("type") == "CAUSE_OF":
                cause_modes[edge["source"]].append(nodes[edge["target"]])
            parents[edge["target"], edge.get("type")].append(nodes[edge["source"]])
            incoming[edge["target"]] += 1

    def parent(node, relation):
        owners = parents[node["id"], relation] if node else []
        return owners[0] if len(owners) == 1 else {}

    kinds = {"PREVENTED_BY": "PreventionControl", "DETECTED_BY": "DetectionControl"}
    result = []
    for edge in graph["edges"]:
        relation = edge.get("type")
        cause, control = nodes.get(edge["source"], {}), nodes.get(edge["target"], {})
        if (relation not in kinds or cause.get("type") != "FailureCause"
                or control.get("type") != kinds[relation]):
            continue
        modes = cause_modes.get(cause["id"], [])
        if len(modes) != 1:
            continue
        mode = modes[0]
        function = parent(mode, "HAS_FAILURE_MODE")
        step = parent(function, "HAS_FUNCTION")
        if step.get("type") == "ProcessWorkElement":
            step = parent(step, "HAS_WORK_ELEMENT")
        if mode.get("type") != "FailureMode" or step.get("type") != "ProcessStep":
            continue
        detection = control.get("process_step_id") if relation == "DETECTED_BY" else None
        if detection and nodes.get(detection, {}).get("type") != "ProcessStep":
            continue
        result.append(Control(
            step["id"], _step_label(step), mode.get("name", ""), cause["id"], cause.get("name", ""),
            control["id"], control["type"], control.get("name", ""), incoming[control["id"]] > 1,
            detection, _step_label(nodes[detection]) if detection else None,
        ))
    return result


def _step_label(step):
    return f'{step.get("process_number", "")} {step.get("name", "")}'.strip()


def change_control(graph, selected: Control, proposed: str):
    """Fork shared controls, keeping ratings, detection location and other links intact."""
    if proposed == selected.name.strip():
        raise ValueError("Unchanged control")
    updated = deepcopy(graph)
    node = next(n for n in updated["nodes"] if n["id"] == selected.control_id)
    if selected.shared:
        node = {**node, "id": str(uuid4())}
        updated["nodes"].append(node)
        for edge in updated["edges"]:
            if (edge["source"] == selected.cause_id and edge["target"] == selected.control_id
                    and edge["type"] in {"PREVENTED_BY", "DETECTED_BY"}):
                edge["target"] = node["id"]
    node["name"] = proposed
    check_graph_limits(updated)
    return updated


def review_by_step(graph):
    """Controls are review inputs, never values to write to CP execution fields."""
    review = defaultdict(list)
    for item in controls(graph):
        for step_id in item.affected_steps:
            review[step_id].append((item.cause_id, item.kind, item.name, item.detection_step or ""))
    return {key: tuple(sorted(value)) for key, value in review.items()}
