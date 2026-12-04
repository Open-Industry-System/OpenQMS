"""Validate the human decision and evidence attached to formal review versions."""

from datetime import date


def check_critical_inputs(package, workflow=None):
    if package.get("ready_to_finalize") is False:
        raise ValueError("仍有影响结论的关键材料待补")
    records = package.get("inputs") or []
    if isinstance(records, dict):
        records = records.values()
    if any(
        (row.get("critical_for_conclusion") or row.get("required_for_conclusion"))
        and (row.get("state") or row.get("status")) not in {"available", "not_applicable"}
        for row in records if isinstance(row, dict)
    ):
        raise ValueError("仍有影响结论的关键材料待补")
    conflicts = (workflow or {}).get("input_conflicts", {})
    if any(row["state"] == "unresolved" for row in conflicts.values()):
        raise ValueError("评审材料来源冲突尚未确认")


def validate_claims(content, package, snapshot_id, lines):
    entries = {row["key"]: row for row in content.get("sections", [])}
    reviewed_inputs = package.get("inputs", {})
    if not isinstance(reviewed_inputs, dict):
        reviewed_inputs = {}
    scoped_keys = {"product_line_code", "factory_id"}
    decision_facts = {"actual_value", "target_value", "numerator", "denominator", "status", "night", "uncovered_scope"}
    for key, entry in entries.items():
        details = entry.get("data_snapshot")
        if not isinstance(details, dict):
            continue
        if details.get("snapshot_id") and details["snapshot_id"] != snapshot_id:
            raise ValueError("报告章节引用了失效材料快照")
        if details.get("product_line_code") and details["product_line_code"] not in lines:
            raise ValueError("报告章节引用了其他产品线")
        if details.get("factory_id") and package.get("scope", {}).get("factory_id") and (
            details["factory_id"] != package["scope"]["factory_id"]
        ):
            raise ValueError("报告章节引用了其他工厂")
        source = reviewed_inputs.get(key, package.get(key))
        if not isinstance(source, dict):
            continue
        for name in scoped_keys | decision_facts:
            if name in source and details.get(name) != source[name]:
                raise ValueError(f"报告章节 {key} 与材料事实不一致")
        for name in ("actual", "target", "qualified", "judged"):
            if name in source and name in details and details[name] != source[name]:
                raise ValueError(f"报告章节 {key} 与材料数值不一致")
    if "night" in package.get("internal_audits", {}) and "internal_audits" not in entries:
        raise ValueError("审核待补证据必须列入正式报告")


def validate_decisions(content, package, chair, line_codes):
    conclusions = content.get("conclusions")
    decisions = content.get("decisions")
    if conclusions is not None or decisions is not None or package.get("inputs") or package.get("scope"):
        expected = {"suitability", "adequacy", "effectiveness"}
        if {row.get("topic") for row in conclusions or [] if row.get("finding") and row.get("source_ids")} != expected:
            raise ValueError("须人工确认适宜性、充分性和有效性的结论及来源")
        required_categories = {"improvement_opportunity", "system_change", "resource_need"}
        if {row.get("category") for row in decisions or [] if row.get("reason") and row.get("source_ids")} != required_categories:
            raise ValueError("须确认改进、体系变更和资源三类决定及来源")
        for row in decisions:
            if row.get("action_required") and not all(row.get(key) for key in ("responsible_id", "due_date", "verification_method")):
                raise ValueError("需执行的决定须指定责任人、期限和验证办法")
        expected_snapshot = package.get("snapshot_id")
        if expected_snapshot and any(row.get("snapshot_id") != expected_snapshot for row in [*conclusions, *decisions]):
            raise ValueError("正式结论和决定须引用当前材料快照")
    customer_performance = package.get("customer_performance") or []
    if isinstance(customer_performance, dict):
        customer_performance = [customer_performance]
    misses = [entry for entry in customer_performance if entry.get("status") == "not_achieved"]
    plans = content.get("customer_action_plans") or []
    for entry in misses:
        valid = any(
            row.get("customer_id") == entry.get("customer_id") and row.get("product_line_code") in line_codes
            and (row.get("actual_ppm"), row.get("target_ppm")) == (entry.get("actual_ppm"), entry.get("target_ppm"))
            and row.get("approved_by") == str(chair)
            and all(row.get(key) for key in (
                "measures", "resources", "responsible_id", "due_date", "evaluation_method", "evidence_ref",
            ))
            for row in plans
        )
        if not valid:
            raise ValueError("顾客绩效未达标须有同一顾客与厂线、经主持人确认的书面措施计划")


def check_formal_actions(outputs, content):
    decisions = content.get("decisions")
    if decisions is None:
        return
    required = {row["category"]: row for row in decisions if row.get("action_required")}
    if not set(required).issubset({output.category for output in outputs}):
        raise ValueError("正式决定尚未落实对应的整改行动")
    for output in outputs:
        decision = required.get(output.category, {})
        method = (output.workflow_data or {}).get("verification_method") or decision.get("verification_method")
        if not output.responsible_id or not output.due_date or not method:
            raise ValueError("整改行动须具备责任人、期限和验证办法")


def verification_records_valid(evidence, implementation_day):
    def valid(row):
        if row.get("kind") != "measured_result" or not row.get("reference"):
            return False
        try:
            period = date.fromisoformat(f"{row['period']}-01")
            numerator = row["numerator"]
            denominator = row["denominator"]
        except (KeyError, ValueError, TypeError):
            return False
        return (period.year, period.month) >= (implementation_day.year, implementation_day.month) and (
            type(numerator) is int and type(denominator) is int and 0 <= numerator <= denominator and denominator > 0
        )
    return bool(evidence) and all(valid(row) for row in evidence)
