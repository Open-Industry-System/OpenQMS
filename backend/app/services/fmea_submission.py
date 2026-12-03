"""Validate the current analysis before a DFMEA or PFMEA enters review."""

from collections import defaultdict
from typing import Any

from app.services.action_priority import calculate_ap
from app.services.recommended_action_status import normalize_action_status

Node = dict[str, Any]


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _label(node: Node) -> str:
    return node.get("name") or node["id"]


def _score(value: Any, field: str, location: str) -> int:
    if type(value) is not int or not 1 <= value <= 10:
        raise ValueError(f"{location}：{field}必须为 1 到 10 的整数")
    return value


def _effect_severity(effect: Node, location: str, process_fmea: bool) -> int:
    if not process_fmea:
        return _score(effect.get("severity"), "严重度 S", location)

    assessments = effect.get("effect_assessments") or {}
    scores = []
    for key, label in (("plant", "本厂"), ("customer", "发运至工厂（客户）"), ("user", "终端用户")):
        decision = assessments.get(key) or {}
        status = decision.get("status")
        if status == "pending_verification":
            raise ValueError(f"{location}：{label}影响待核实")
        if status in ("not_applicable", "no_impact"):
            if not _text(decision.get("evidence")):
                raise ValueError(f"{location}：{label}影响判定缺少依据")
            continue
        scores.append(_score(effect.get(f"severity_{key}"), f"{label}严重度 S", location))
    if not scores:
        raise ValueError(f"{location}：缺少可用于评估的严重度 S")
    return max(scores)


def _check_disposition(cause: Node, actions: list[Node], location: str, s: int, o: int, d: int) -> None:
    priority = calculate_ap(s, o, d)
    if "ap" in cause:
        cause["ap"] = priority
    if s >= 9 and priority in ("H", "M") and not _text(cause.get("management_review_evidence")):
        raise ValueError(f"{location}：缺少管理层评审记录")

    verified = False
    for action in actions:
        if normalize_action_status(action.get("status")) != "completed":
            continue
        for field, label in (
            ("action_taken", "实施内容"),
            ("completion_date", "完成日期"),
            ("verification_evidence", "验证证据"),
        ):
            if not _text(action.get(field)):
                raise ValueError(f"{location}：已完成措施缺少{label}")
        revised_o = _score(action.get("revised_occurrence"), "复评频度 O", location)
        revised_d = _score(action.get("revised_detection"), "复评探测度 D", location)
        revised_s = s if action.get("revised_severity") in (None, 0) else _score(
            action["revised_severity"], "复评严重度 S", location,
        )
        action["revised_ap"] = calculate_ap(revised_s, revised_o, revised_d)
        verified = True

    has_reason = any(_text(cause.get(field)) for field in ("control_sufficiency_reason", "risk_acceptance_reason"))
    if priority in ("H", "M") and not (verified or has_reason):
        raise ValueError(f"{location}：AP={priority} 的失效链缺少已验证措施或风险处置理由")


def validate_fmea_submission(graph: dict, *, process_fmea: bool) -> None:
    """Validate a submission copy and refresh derived AP values using its actual scores."""
    if not isinstance(graph, dict):
        raise ValueError("分析图数据格式无效")
    scope = graph.get("wizardScope") or {}
    if not isinstance(scope, dict) or scope.get("wizard_completed") is not True:
        raise ValueError("wizard_not_completed")
    raw_nodes, raw_edges = graph.get("nodes"), graph.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list) or not raw_nodes or not raw_edges:
        raise ValueError("缺少完整的结构分析和功能关联")
    fields = (("scope", "范围"), ("purpose", "目的"), ("team", "团队"))
    if process_fmea:
        fields += (("timeframe", "时间"), ("task", "任务"), ("tool", "工具"))
    for field, label in fields:
        if not _text(scope.get(field)):
            raise ValueError(f"步骤 1 策划与准备缺少分析{label}")

    nodes = {}
    for node in raw_nodes:
        if (
            not isinstance(node, dict)
            or not _text(node.get("id"))
            or not _text(node.get("type"))
            or node["id"] in nodes
        ):
            raise ValueError("分析图包含无效或重复的节点")
        nodes[node["id"]] = node
    outgoing: dict[tuple[str, str], list[str]] = defaultdict(list)
    incoming: dict[tuple[str, str], list[str]] = defaultdict(list)
    for edge in raw_edges:
        if not isinstance(edge, dict) or any(not _text(edge.get(key)) for key in ("source", "target", "type")):
            raise ValueError("分析图包含无效的关联")
        source, target, relation = edge["source"], edge["target"], edge["type"]
        if source in nodes and target in nodes:
            outgoing[source, relation].append(target)
            incoming[target, relation].append(source)

    root_types = {"ProcessItem"} if process_fmea else {"System", "ProcessItem"}
    parent_types = {"ProcessStep"} if process_fmea else {"Subsystem", "ProcessStep"}
    leaf_types = {"ProcessWorkElement"} if process_fmea else {"Component", "ProcessWorkElement"}
    roots = [node for node in nodes.values() if node.get("type") in root_types]
    parents = [node for node in nodes.values() if node.get("type") in parent_types]
    leaves = [node for node in nodes.values() if node.get("type") in leaf_types]
    if not roots or not parents or not leaves:
        raise ValueError("缺少完整的结构分析：需要分析对象、下级结构和最小分析要素")

    owner_by_function: dict[str, str] = {}
    for part in roots + parents + leaves:
        part_id = part["id"]
        part_type = part["type"]
        location = _label(part)
        parent_relation = "HAS_WORK_ELEMENT" if part_type in leaf_types else "HAS_PROCESS_STEP"
        parent_group = parent_types if part_type in leaf_types else root_types
        owner_ids = [
            owner_id for owner_id in incoming[part_id, parent_relation]
            if nodes[owner_id]["type"] in parent_group
        ]
        if part_type not in root_types and not owner_ids:
            linked_causes = [
                _label(node) for node in nodes.values() if node.get("work_element_id") == part_id
            ]
            reference = " / ".join([location, *linked_causes])
            raise ValueError(f"{reference}：缺少结构父级关联")
        if process_fmea and part_type in parent_types and not _text(part.get("process_number")):
            raise ValueError(f"{location}：缺少工序号")
        if process_fmea and part_type in leaf_types and not _text(part.get("classification")):
            raise ValueError(f"{_label(nodes[owner_ids[0]])} / {location}：缺少 4M 类别")
        functions = [
            nodes[function_id] for function_id in outgoing[part_id, "HAS_FUNCTION"]
            if nodes[function_id]["type"].endswith("Function")
            or nodes[function_id]["type"] == "Function"
        ]
        heading = f"{_label(nodes[owner_ids[0]])} / {location}" if owner_ids else location
        if not functions or any(not _text(function.get("name")) for function in functions):
            raise ValueError(f"{heading}：缺少功能")
        upper_functions = {
            function_id for owner_id in owner_ids for function_id in outgoing[owner_id, "HAS_FUNCTION"]
        }
        for function in functions:
            function_id = function["id"]
            owner_by_function[function_id] = part_id
            if process_fmea and part_type in leaf_types and not _text(function.get("requirement")):
                raise ValueError(f"{heading}：功能缺少要求")
            if upper_functions and not upper_functions.intersection(incoming[function_id, "FUNCTION_MAPPED_TO"]):
                raise ValueError(f"{heading}：缺少上下级功能映射")

    order = {part["id"]: position for position, part in enumerate(parents)}
    modes = [node for node in nodes.values() if node.get("type") == "FailureMode"]
    for part in (parents if process_fmea else []):
        if not any(
            outgoing[function_id, "HAS_FAILURE_MODE"]
            for function_id in outgoing[part["id"], "HAS_FUNCTION"]
        ):
            raise ValueError(f"{_label(part)}：缺少失效模式")
    if not modes:
        raise ValueError("失效分析缺少失效模式 (failure mode)")

    for mode in modes:
        mode_id = mode["id"]
        function_ids = incoming[mode_id, "HAS_FAILURE_MODE"]
        owners = [owner_by_function[item] for item in function_ids if item in owner_by_function]
        if not owners or not _text(mode.get("name")):
            raise ValueError(f"{_label(mode)}：失效模式 (failure mode) 缺少名称或功能关联")
        owner_id = owners[0]
        owner = nodes[owner_id]
        heading = f"{owner['process_number']} {_label(owner)}" if owner.get("process_number") else _label(owner)
        location = f"{heading} / {_label(mode)}"
        effects = [nodes[item] for item in outgoing[mode_id, "EFFECT_OF"] if nodes[item]["type"] == "FailureEffect"]
        if not effects or any(not _text(effect.get("name")) for effect in effects):
            consequence = "失效影响" if process_fmea else "失效后果"
            raise ValueError(f"{location}：缺少{consequence}")
        severity = max(_effect_severity(effect, location, process_fmea) for effect in effects)
        causes = [nodes[item] for item in incoming[mode_id, "CAUSE_OF"] if nodes[item]["type"] == "FailureCause"]
        if not causes or any(not _text(cause.get("name")) for cause in causes):
            raise ValueError(f"{location}：缺少失效起因")

        for cause in causes:
            chain = f"{location} / {_label(cause)} ({cause['id']})"
            cause_id = cause["id"]
            prevention = [
                nodes[item] for item in outgoing[cause_id, "PREVENTED_BY"]
                if nodes[item]["type"] == "PreventionControl"
            ]
            detection = [
                nodes[item] for item in outgoing[cause_id, "DETECTED_BY"]
                if nodes[item]["type"] == "DetectionControl"
            ]
            if not prevention or any(not _text(control.get("name")) for control in prevention):
                raise ValueError(f"{chain}：缺少预防控制")
            if not detection or any(not _text(control.get("name")) for control in detection):
                raise ValueError(f"{chain}：缺少探测控制")
            if process_fmea and owner_id in order:
                for control in detection:
                    control_step = control.get("process_step_id")
                    if control_step is not None and order.get(control_step, -1) < order[owner_id]:
                        raise ValueError(f"{chain}：探测控制不在失效发生工序或后续工序")

            occurrence = _score(cause.get("occurrence"), "频度 O", chain)
            detection_scores = [_score(control.get("detection"), "探测度 D", chain) for control in detection]
            actions = [
                nodes[item] for item in outgoing[cause_id, "OPTIMIZED_BY"]
                if nodes[item]["type"] == "RecommendedAction"
            ]
            _check_disposition(cause, actions, chain, severity, occurrence, detection_scores[0])
