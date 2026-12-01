from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class StageRun:
    """Single stage execution record (lets the orchestrator track the 12-stage pipeline)."""
    index: int
    name: str
    source: str
    status: Literal["pending", "running", "done", "skipped", "error", "blocked"]
    hit_count: int = 0
    summary: str = ""
    error: str | None = None
    llm_attempted: int | None = None
    llm_succeeded: int | None = None
    llm_failed: int | None = None


@dataclass
class RecommendationContext:
    """Context: current CAPA data + user permissions + preloaded data."""
    capa_data: dict[str, Any]
    user_product_lines: list[str] | None  # None = admin full access
    stage: Literal["d4", "d5"]
    factory_id: uuid.UUID | None = None   # R1-fix: source queries are isolated by factory_id to prevent cross-factory reads of the same PL
    # preloaded shared data (avoids repeated DB queries in every source)
    fmea_docs: list[dict[str, Any]] | None = None
    linked_fmea: dict[str, Any] | None = None


@dataclass
class RecommendationCandidate:
    """A single recommendation candidate."""
    source: str  # internal source identifier
    content: str  # root cause text / action text
    category: str | None  # D5 only: "preventive" | "detection" | "corrective"
    confidence: float
    match_reason: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_d4_schema(self) -> dict[str, Any]:
        """Convert into a D4Recommendation response dict."""
        result = {
            "failure_cause_node_id": self.metadata.get("failure_cause_node_id"),
            "failure_cause_name": self.content,
            "failure_cause_desc": self.metadata.get("failure_cause_desc"),
            "failure_mode_node_id": self.metadata.get("failure_mode_node_id"),
            "failure_mode_name": self.metadata.get("failure_mode_name"),
            "fmea_document_no": self.metadata.get("fmea_document_no"),
            "fmea_id": self.metadata.get("fmea_id"),
            # internal source "rule_engine" maps to the legacy value "rule"
            "match_source": "rule" if self.source == "rule_engine" else self.source,
            "match_reason": self.match_reason,
            "related_d2_keywords": self.metadata.get("related_d2_keywords", []),
            "confidence": round(self.confidence, 2),
            "stage_index": self.metadata.get("stage_index"),
            "ap": self.metadata.get("ap"),
            "severity": self.metadata.get("severity"),
            "occurrence": self.metadata.get("occurrence"),
            "detection": self.metadata.get("detection"),
        }
        # historical CAPA source fields (optional)
        if self.source == "historical_capa":
            result["source_capa_id"] = self.metadata.get("historical_capa_id")
            result["source_capa_document_no"] = self.metadata.get("document_no")
            result["source_product_line_code"] = self.metadata.get("product_line_code")
        # knowledge entry source fields (optional)
        if self.source == "knowledge_entry":
            result["source_knowledge_entry_id"] = self.metadata.get("entry_id")
            result["source_capa_document_no"] = self.metadata.get("document_no")
            result["source_capa_id"] = self.metadata.get("capa_id")
        return result

    def to_d5_control_schema(self) -> dict[str, Any] | None:
        """Convert into a D5ExistingControl response dict. Only for control candidates."""
        if self.metadata.get("control_node_id"):
            return {
                "failure_mode_node_id": self.metadata.get("failure_mode_node_id"),
                "failure_mode_name": self.metadata.get("failure_mode_name"),
                "failure_cause_node_id": self.metadata.get("failure_cause_node_id"),
                "failure_cause_name": self.metadata.get("failure_cause_name"),
                "control_node_id": self.metadata["control_node_id"],
                "control_name": self.content,
                "control_type": self.metadata.get("control_type", "prevention"),
                "match_source": "rule" if self.source == "rule_engine" else self.source,
                "match_reason": self.match_reason,
                "fmea_id": self.metadata.get("fmea_id"),
                "fmea_document_no": self.metadata.get("fmea_document_no"),
                "stage_index": self.metadata.get("stage_index"),
                "ap": self.metadata.get("ap"),
                "severity": self.metadata.get("severity"),
                "occurrence": self.metadata.get("occurrence"),
                "detection": self.metadata.get("detection"),
            }
        return None

    def to_d5_suggestion_schema(self) -> dict[str, Any]:
        result = {
            "content": self.content,
            "category": self.category or "preventive",
            "basis": self.metadata.get("basis", ""),
            "confidence": round(self.confidence, 2),
            "match_reason": self.match_reason,
            "match_source": "rule" if self.source in ("rule_engine", "rule_engine_measure") else self.source,
            "stage_index": self.metadata.get("stage_index"),
            "ap": self.metadata.get("ap"),
            "severity": self.metadata.get("severity"),
            "occurrence": self.metadata.get("occurrence"),
            "detection": self.metadata.get("detection"),
        }
        if self.source in ("historical_capa", "historical_capa_measure"):
            result["source_capa_id"] = self.metadata.get("historical_capa_id")
            result["source_capa_document_no"] = self.metadata.get("document_no")
        if self.source == "knowledge_entry":
            result["source_knowledge_entry_id"] = self.metadata.get("entry_id")
            result["source_capa_document_no"] = self.metadata.get("document_no")
            result["source_capa_id"] = self.metadata.get("capa_id")
        return result


@dataclass
class RecommendationResult:
    """Pipeline output."""
    items: list[RecommendationCandidate]
    stages: list[StageRun] = field(default_factory=list)
    blocked: bool = False
