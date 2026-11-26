"""Rule-based validation engine for Control Plans.

All rules are pure functions: (items, fmea_graph) -> (list[ValidationFinding], list[failed_rule_id]).
No database access. Fast synchronous execution.

Finding identities combine source identity with the persisted control-row UUID.
Names and display order are not decision identities; same-source controls remain independent.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ValidationFinding:
    rule_id: str
    severity: str
    category: str
    title: str
    description: str
    stable_key: str = ""
    key_content: str = ""
    item_id: str | None = None


# Placeholder values ("see SOP", "none", "to be defined", ...) in German/English, plus the
# legacy Chinese ones as escapes so older control plans are still recognized.
_LEGACY_PLACEHOLDERS = {"\u65e0", "\u5f85\u5b9a", "\u6682\u65e0", "\u6682\u4e0d"}
_PLACEHOLDER_REACTIONS = {"", "tbd", "n/a", "na", "-", "keine", "kein", "none", "offen", "tbc"} | _LEGACY_PLACEHOLDERS
_PLACEHOLDER_METHODS = _PLACEHOLDER_REACTIONS | {"siehe sop", "see sop", "\u89c1sop", "\u89c1 sop"}


def _norm(s: str | None) -> str:
    return (s or "").strip().lower()


def _is_placeholder(val: str | None, placeholders: set[str]) -> bool:
    return _norm(val) in placeholders


def _stable_key(item: Any) -> str:
    """A characteristic may have multiple controls; each owns its decisions."""
    from app.schemas.characteristic import CharacteristicSourceRef
    from app.services.fmea_characteristics import source_key

    raw_ref = getattr(item, "source_characteristic_ref", None)
    if raw_ref:
        # Invalid provenance must not collapse unrelated rows either.
        try:
            base = source_key(CharacteristicSourceRef.model_validate(raw_ref))
        except ValueError:
            base = str(raw_ref)
    else:
        base = getattr(item, "source_fmea_node_id", None) or item.step_no or ""
    return f"{base}|{item.item_id}"



# ─── Rule R001: Control method coverage ────────────────────────────────────

def rule_r001_control_method(items: list[Any]) -> tuple[list[ValidationFinding], list[str]]:
    findings = []
    for item in items:
        if _is_placeholder(item.control_method, _PLACEHOLDER_METHODS):
            sk = _stable_key(item)
            findings.append(ValidationFinding(
                rule_id="R001",
                severity="error",
                category="completeness",
                title="Control method missing",
                description=f"Step {item.step_no or '?'}/{item.process_name or '?'}: control method is empty or only a placeholder",
                stable_key=sk,
                key_content="control_method_empty",
                item_id=str(item.item_id),
            ))
    return findings, []


# ─── Rule R002: Reaction plan completeness ─────────────────────────────────

def rule_r002_reaction_plan(items: list[Any]) -> tuple[list[ValidationFinding], list[str]]:
    findings = []
    for item in items:
        if _is_placeholder(item.reaction_plan, _PLACEHOLDER_REACTIONS):
            sk = _stable_key(item)
            findings.append(ValidationFinding(
                rule_id="R002",
                severity="error",
                category="completeness",
                title="Reaction plan missing",
                description=f"Step {item.step_no or '?'}/{item.process_name or '?'}: reaction plan is empty or only a placeholder",
                stable_key=sk,
                key_content="reaction_plan_empty",
                item_id=str(item.item_id),
            ))
    return findings, []


# ─── Rule R003: Process step consistency with FMEA ─────────────────────────

def rule_r003_fmea_consistency(items: list[Any], fmea_graph: dict | None) -> tuple[list[ValidationFinding], list[str]]:
    if not fmea_graph:
        return [], []

    nodes = fmea_graph.get("nodes", [])
    node_map = {n.get("id"): n for n in nodes if n.get("id")}
    findings = []

    for item in items:
        if not item.source_fmea_node_id:
            continue
        node = node_map.get(item.source_fmea_node_id)
        if node is None:
            findings.append(ValidationFinding(
                rule_id="R003",
                severity="warning",
                category="consistency",
                title="FMEA source operation deleted",
                description=f"Step {item.step_no or '?'}: the linked FMEA node no longer exists",
                stable_key=_stable_key(item),
                key_content="node_deleted",
                item_id=str(item.item_id),
            ))
            continue

        fmea_step_no = str(node.get("process_number") or "")
        fmea_name = str(node.get("name") or "")
        cp_step_no = str(item.step_no or "")
        cp_name = str(item.process_name or "")

        if fmea_step_no != cp_step_no or fmea_name != cp_name:
            findings.append(ValidationFinding(
                rule_id="R003",
                severity="warning",
                category="consistency",
                title="Operation inconsistent with FMEA",
                description=f"step number/name differs from the FMEA source: CP=({cp_step_no}/{cp_name}) vs FMEA=({fmea_step_no}/{fmea_name})",
                stable_key=_stable_key(item),
                key_content="mismatch",
                item_id=str(item.item_id),
            ))

    return findings, []


# ─── Rule R004: Special class annotation check ─────────────────────────────

def rule_r004_special_class(items: list[Any]) -> tuple[list[ValidationFinding], list[str]]:
    findings = []
    for item in items:
        sc = _norm(item.special_class)
        if sc not in ("cc", "sc"):
            continue
        missing = []
        if _is_placeholder(item.evaluation_method, _PLACEHOLDER_METHODS):
            missing.append("evaluation_method")
        if _is_placeholder(item.control_method, _PLACEHOLDER_METHODS):
            missing.append("control_method")
        if missing:
            sk = _stable_key(item)
            findings.append(ValidationFinding(
                rule_id="R004",
                severity="warning",
                category="coverage",
                title="Special characteristic control incomplete",
                description=f"Step {item.step_no or '?'} is marked {item.special_class}, but {','.join(missing)} is empty",
                stable_key=sk,
                key_content=f"special_class_{sc}",
                item_id=str(item.item_id),
            ))
    return findings, []


def rule_r005_specification(items: list[Any]) -> tuple[list[ValidationFinding], list[str]]:
    """Qualitative requirements and controlled references are valid specs."""
    findings = []
    for item in items:
        # Old lightweight callers may not expose this field at all.
        if not hasattr(item, "specification_tolerance"):
            continue
        if not _norm(item.specification_tolerance):
            findings.append(ValidationFinding(
                rule_id="R005", severity="warning", category="completeness",
                title="Characteristic specification missing", description="Please fill in the specification, qualitative requirement or controlled specification reference",
                stable_key=_stable_key(item), key_content="specification_empty",
                item_id=str(item.item_id),
            ))
    return findings, []


def rule_r006_legacy_dual_object(items: list[Any]) -> tuple[list[ValidationFinding], list[str]]:
    findings = []
    for item in items:
        if (not getattr(item, "source_characteristic_ref", None)
                and _norm(getattr(item, "product_characteristic", None))
                and _norm(getattr(item, "process_characteristic", None))):
            findings.append(ValidationFinding(
                rule_id="R006", severity="warning", category="consistency",
                title="Legacy dual-object ownership needs review", description="This historical row records both a product and a process characteristic; please confirm the assignment manually. The system does not split or guess the type",
                stable_key=_stable_key(item), key_content="legacy_dual_object",
                item_id=str(item.item_id),
            ))
    return findings, []


# ─── Rule registry ─────────────────────────────────────────────────────────

RULE_REGISTRY: list = [
    ("R001", rule_r001_control_method),
    ("R002", rule_r002_reaction_plan),
    ("R003", rule_r003_fmea_consistency),
    ("R004", rule_r004_special_class),
    ("R005", rule_r005_specification),
    ("R006", rule_r006_legacy_dual_object),
]


def run_all_rules(cp: Any, items: list[Any], fmea_graph: dict | None) -> tuple[list[ValidationFinding], list[str]]:
    """Execute all rules and return (merged_findings, failed_rule_ids)."""
    all_findings: list[ValidationFinding] = []
    failed_rules: list[str] = []

    for rule_id, rule_fn in RULE_REGISTRY:
        try:
            if rule_id == "R003":
                findings, _ = rule_fn(items, fmea_graph)
            else:
                findings, _ = rule_fn(items)
            all_findings.extend(findings)
        except Exception:
            failed_rules.append(rule_id)

    return all_findings, failed_rules
