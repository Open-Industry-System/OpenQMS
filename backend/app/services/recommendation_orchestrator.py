"""RecommendationOrchestrator: 12-stage recall → fusion → LLM → terminal pipeline.

Implements the DAG-provenance design (Spec B): 12 named stages with unique
indexes, fusion-before-LLM ordering, LLM failure isolation, no-data vs done(0)
distinction, D5 derived-stage boundary, and per-stage source-protocol checks.

Task 3 registers ONLY the 6 existing sources (new sources arrive in Tasks 5-10).
`_lookup_linked_fmea_causes` is a stub returning [] (completed in Task 11).
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import Literal

from app.services.fusion_engine import FusionEngine
from app.services.llm_fusion_layer import LLMFusionLayer
from app.services.recommendation_sources import (
    FMEAControlExpander,
    FMEAGraphSource,
    HistoricalCAPAMeasureSource,
    HistoricalCAPASource,
    RuleEngineMeasureSource,
    RuleEngineSource,
    SemanticSearchSource,
)
from app.services.recommendation_sources_extra import (
    IQCSource,
    KnowledgeAuditError,
    KnowledgeEntrySource,
    LessonsLearnedSource,
    MESSource,
    SameTypeProductKBSource,
    SPCAnomalySource,
    SupplierHistorySource,
)
from app.services.recommendation_types import (
    RecommendationCandidate,
    RecommendationContext,
    RecommendationResult,
    StageRun,
)

logger = logging.getLogger(__name__)


@dataclass
class StageSpec:
    index: int
    name: str
    source_kind: str            # 'fmea_graph' | 'semantic_search' | ... | 'internal' | 'llm'
    stage_filter: Literal["d4", "d5", "both"]
    skipped_reason: str | None = None   # statically skipped (e.g. D5 not applicable)
    derived: bool = False               # derived stage: consumes already recalled candidates, no independent retrieve (decision 15, D5 stage 2)
    terminal: bool = False              # terminal stage: skipped by the main loop, emitted once after fusion (decision 16, stage 12)
    d5_source_kind: str | None = None   # D5 overrides source: D4 uses source_kind, D5 uses this field (e.g. stage 10 measure rules)
    extra_sources_d4: list[str] = field(default_factory=list)
    extra_sources_d5: list[str] = field(default_factory=list)


STAGE_PLAN: list[StageSpec] = [
    StageSpec(1,  "Context collection",        "internal",        "both"),
    StageSpec(2,  "Product FMEA search",   "fmea_graph",      "both"),   # D5: derived (executes_after below)
    StageSpec(3,  "Global knowledge base RAG search", "semantic_search", "both", extra_sources_d4=["historical_capa"]),
    StageSpec(4,  "Same product type KB search",  "same_type_product_kb", "both"),
    StageSpec(5,  "Lessons learned search",     "lessons_learned", "both",
              extra_sources_d4=["knowledge_entry"],
              extra_sources_d5=["historical_capa_measure", "knowledge_entry"]),
    StageSpec(6,  "SPC anomaly correlation search",   "spc_anomaly",     "d4"),
    StageSpec(7,  "MES equipment/process search",  "mes",             "d4"),
    StageSpec(8,  "IQC incoming material search",       "iqc",             "d4"),
    StageSpec(9,  "Supply history search",       "supplier_history","d4"),
    StageSpec(10, "Rule heuristics",           "rule_engine",     "both", d5_source_kind="rule_engine_measure"),
    StageSpec(11, "LLM fusion ranking",       "llm",             "both"),
    StageSpec(12, "Output recommendation list",       "internal",        "both", terminal=True),
]
# D5 stage 2 is marked derived (decision 15): FMEAControlExpander consumes the stage 3/4 recalled cause
_D5_DERIVED = {2: "FMEAControlExpander"}   # index -> derived handler


class RecommendationOrchestrator:
    def __init__(self, db, pc, embedding_provider, llm_timeout: float | None = None):
        self.db = db; self.pc = pc; self.embedding = embedding_provider
        self.fusion = FusionEngine()
        self.llm_layer = LLMFusionLayer(pc, timeout=llm_timeout)
        self.d5_control_expander = FMEAControlExpander()   # D5 stage 2 derived handler (decision 15)
        self._sources = self._build_sources()   # source_kind -> instance(D5 stage 2 is not included, it is derived)
        # R10-fix: no fail-fast protocol validation in the constructor -- a single misconfigured source must not hard-fail every D4/D5 request (incl. D5 requests whose D4-only sources should be skipped).
        # Protocol validation runs per stage at runtime (inside _exec_recall_stage; violation -> that stage errors, other stages + the 12-stage response proceed).
        # startup/CI should run the `validate_all_new_sources()` lint (see below) to catch configuration errors early.

    NEW_SOURCE_KINDS = frozenset({
        "spc_anomaly", "iqc", "supplier_history", "mes",
        "same_type_product_kb", "lessons_learned", "knowledge_entry",
    })

    def _build_sources(self):
        # Task 3: only the 6 existing sources. New sources (same_type_product_kb,
        # lessons_learned, spc_anomaly, mes, iqc, supplier_history) arrive in Tasks 5-10.
        # FMEAGraphSource / RuleEngineSource / RuleEngineMeasureSource have no __init__
        # (they read from context / construct RuleEngine inline); the db-backed sources
        # take (db, embedding_provider).
        return {
            "fmea_graph": FMEAGraphSource(),
            "semantic_search": SemanticSearchSource(self.db, self.embedding),
            # historical_capa: D4 stage 3 extra (global KB RAG recalls similar past CAPA root causes);
            # historical_capa_measure: D5 stage 5 extra (lessons learned + historical correction measures).
            "historical_capa": HistoricalCAPASource(self.db, self.embedding),
            "historical_capa_measure": HistoricalCAPAMeasureSource(self.db, self.embedding),
            "rule_engine": RuleEngineSource(),
            "rule_engine_measure": RuleEngineMeasureSource(),
            "spc_anomaly": SPCAnomalySource(self.db, self.embedding),
            "mes": MESSource(self.db, self.embedding),
            "iqc": IQCSource(self.db, self.embedding),
            "supplier_history": SupplierHistorySource(self.db, self.embedding),
            "same_type_product_kb": SameTypeProductKBSource(self.db, self.embedding),
            "lessons_learned": LessonsLearnedSource(self.db, self.embedding),
            "knowledge_entry": KnowledgeEntrySource(self.db, self.embedding),
        }

    def _check_source_protocol(self, spec, source, kind=None) -> str | None:
        # R10-fix: per-stage runtime protocol validation (does not block construction/the whole request). New sources' should_skip must exist, be callable and async.
        # violation -> return an error reason (that stage marked error, other stages + the 12-stage response proceed); compliant → None
        # kind is the source_kind actually executed (D5 may be overridden by d5_source_kind).
        kind = kind or spec.source_kind
        if kind not in self.NEW_SOURCE_KINDS:
            return None   # existing sources have no should_skip protocol requirement
        if source is None:
            return f"source {kind} is not registered"
        if not callable(getattr(source, "should_skip", None)):
            return f"source {kind} should_skip is not callable"
        if not inspect.iscoroutinefunction(source.should_skip):
            return f"source {kind} should_skip is not async"
        return None

    def validate_all_new_sources(self) -> list[str]:
        # R10-fix: startup/CI lint (not on the request path) returning the violations to catch configuration errors early; does not raise
        violations = []
        for spec in STAGE_PLAN:
            if spec.source_kind in self.NEW_SOURCE_KINDS:
                v = self._check_source_protocol(spec, self._sources.get(spec.source_kind))
                if v: violations.append(f"stage {spec.index} {spec.name}: {v}")
        return violations

    async def run(self, context, *, user, report_id, factory_id, tenant_schema) -> RecommendationResult:
        # BLOCKED decision at the top (AI_REQUIRED=true; the story contract cannot degrade)
        if self.pc is None:
            return RecommendationResult(items=[], stages=self._blocked_stages(), blocked=True)

        stages: list[StageRun] = []
        all_candidates: list[RecommendationCandidate] = []

        # ── recall pass: stages 1-10 (skip 11 LLM, 12 terminal, D5 stage 2 derived)──
        # ordering contract (R2 fix of LLM/fusion order): recall -> fusion -> LLM, consistent with the existing pipeline -- the LLM consumes the fused set, not the raw
        for spec in STAGE_PLAN:
            if spec.terminal or spec.source_kind == "llm":
                continue   # stage 12 terminal stays last; stage 11 LLM comes after fusion
            if context.stage == "d5" and spec.index in _D5_DERIVED:
                continue   # D5 stage 2 derived stages run in the derived pass
            stages.append(await self._exec_recall_stage(spec, context, all_candidates))

        # ── derived pass: D5 stage 2 FMEAControlExpander over stage 3/4 recalled causes + causes from direct linked-FMEA lookup (decision 15 + R3 boundary + R4 guard + R10 fix)──
        if context.stage == "d5":
            spec = next(s for s in STAGE_PLAN if s.index == 2)
            semantic_causes = [c for c in all_candidates
                               if c.metadata.get("failure_cause_node_id") and c.metadata.get("stage_index") in (3, 4)]   # R3-fix: only the stage 3/4 recalled cause
            # R10-fix: D5 stage 2 does not rely on semantic search only (FMEA controls are still expanded when embedding is unavailable / semantic has 0 hits)——
            # look up FailureCauses directly in the linked FMEA by D4 root-cause keywords (consistent with the existing pure function _match_existing_controls, no embedding needed)
            direct_causes = await self._lookup_linked_fmea_causes(context)
            # merge + dedupe by (fmea_id, failure_cause_node_id)
            seen: set = set(); cause_cands = []
            for c in semantic_causes + direct_causes:
                k = (c.metadata.get("fmea_id"), c.metadata.get("failure_cause_node_id"))
                if k not in seen:
                    seen.add(k); cause_cands.append(c)
            if not cause_cands:
                # R4-fix: no FMEA cause (semantic + direct linked-FMEA lookup both empty) -> skipped; do not call expand and falsely report done(0)
                stages.append(StageRun(2, spec.name, "fmea_graph", "skipped",
                                       summary="D5 has no FMEA cause (semantic + direct linked-FMEA lookup both empty), control expansion skipped"))
            else:
                try:
                    controls = await self.d5_control_expander.expand(cause_cands, context.fmea_docs or [])
                    for c in controls:
                        c.metadata["stage_index"] = 2
                    all_candidates.extend(controls)
                    stages.append(StageRun(2, spec.name, "fmea_graph", "done",
                                           hit_count=len(controls), summary=f"Expanded {len(controls)} FMEA controls"))
                except Exception as e:
                    logger.warning(f"D5 stage 2 FMEAControlExpander failed: {e}")
                    stages.append(StageRun(2, spec.name, "fmea_graph", "error", error=str(e)[:200]))

        # ── Fusion(existing order: fusion before the LLM, R2 fix)──
        fused = self.fusion.merge(all_candidates, context)

        # ── Stage 11 LLM enrich over FUSED(not raw, keeps the existing contract, R2 fix)──
        spec11 = next(s for s in STAGE_PLAN if s.index == 11)
        stage11, enriched = await self._exec_llm_stage(spec11, fused, context)
        stages.append(stage11)
        fused = enriched   # LLM fused set after LLM enrichment

        # ── Stage 12 terminal single emission (decision 16)──
        stages.append(StageRun(12, "Output recommendation list", "internal", "done",
                               hit_count=len(fused), summary=f"Output {len(fused)} recommendations with sources"))

        # sort by index to guarantee the display order 1..12
        stages.sort(key=lambda s: s.index)
        return RecommendationResult(items=fused, stages=stages)

    def _blocked_stages(self) -> list[StageRun]:
        """pc=None When pc=None build the 12-row structured BLOCKED state (stage 1 done, stage 11 blocked, others skipped)."""
        stages: list[StageRun] = []
        for spec in STAGE_PLAN:
            if spec.index == 1:
                stages.append(StageRun(spec.index, spec.name, "internal", "done",
                                       summary="Context collected (D2/D4 + linked FMEA + product line)"))
            elif spec.index == 11:
                stages.append(StageRun(spec.index, spec.name, "llm", "blocked",
                                       summary="No LLM credentials configured"))
            else:
                stages.append(StageRun(spec.index, spec.name, spec.source_kind, "skipped",
                                       summary="LLM not configured, orchestration not executed"))
        stages.sort(key=lambda s: s.index)
        return stages

    async def _exec_recall_stage(self, spec, context, all_candidates) -> StageRun:
        # resolve the sources this stage runs in the current context: primary (DAG label)+ extras
        primary = spec.d5_source_kind if (context.stage == "d5" and spec.d5_source_kind) else spec.source_kind
        extras = spec.extra_sources_d4 if context.stage == "d4" else spec.extra_sources_d5
        kinds = [primary] + list(extras)

        # 1. stage_filter does not match → skipped
        if spec.stage_filter != "both" and spec.stage_filter != context.stage:
            return StageRun(spec.index, spec.name, primary, "skipped",
                            summary=f"{context.stage.upper()} stage not applicable")
        # 2. internal(stage 1 context)
        if primary == "internal":
            return StageRun(spec.index, spec.name, "internal", "done",
                            summary="Context collected (D2/D4 + linked FMEA + product line)")

        # 3. structural precondition: if any source of a combined stage needs embedding/linked_fmea, the whole stage is skipped
        pre = self._stage_precondition(spec, context, kinds)
        if pre:
            return StageRun(spec.index, spec.name, primary, "skipped", summary=pre)

        stage_candidates: list[RecommendationCandidate] = []
        per_source_summary: list[str] = []
        primary_errors: list[str] = []
        extra_errors: list[str] = []
        skipped_sources: list[str] = []

        for kind in kinds:
            source = self._sources.get(kind)
            if source is None:
                if kind == primary:
                    primary_errors.append(f"source {kind} is not registered")
                else:
                    logger.warning(f"Stage {spec.index} extra source {kind} not registered, skipping")
                continue

            # protocol validation only for new sources; skip an extra source on violation without blocking the primary source
            if kind in self.NEW_SOURCE_KINDS:
                proto_violation = self._check_source_protocol(spec, source, kind)
                if proto_violation:
                    if kind == primary:
                        primary_errors.append(proto_violation)
                    else:
                        logger.warning(f"Stage {spec.index} extra source {kind} protocol violation, skipping: {proto_violation}")
                    continue

            try:
                # should_skip: handled per source. Primary skipped without candidates -> stage skipped; a skipped extra source only skips itself
                if hasattr(source, "should_skip"):
                    skip_reason = await source.should_skip(context)
                    if skip_reason:
                        if kind == primary:
                            skipped_sources.append(f"{kind}: {skip_reason}")
                        else:
                            logger.warning(f"Stage {spec.index} extra source {kind} skipped: {skip_reason}")
                        continue

                candidates = await source.retrieve(context)
                for c in candidates:
                    c.metadata["stage_index"] = spec.index
                stage_candidates.extend(candidates)
                if candidates:
                    per_source_summary.append(f"{kind}: {len(candidates)}")
            except Exception as e:
                if isinstance(e, KnowledgeAuditError):
                    raise
                logger.warning(f"Stage {spec.index} {spec.name} source {kind} failed: {e}")
                if kind == primary:
                    primary_errors.append(f"{kind}: {str(e)[:100]}")
                else:
                    extra_errors.append(f"{kind}: {str(e)[:100]}")

        all_candidates.extend(stage_candidates)

        # 4. combined result summary: the source label stays primary, hit_count is the total candidates of all sources
        # primary source failed -> stage error (keeps existing behavior)
        if primary_errors:
            errors = primary_errors + extra_errors
            return StageRun(spec.index, spec.name, primary, "error",
                            error="; ".join(errors),
                            summary=f"Combined execution failed: {'; '.join(errors)}")

        # primary source statically skipped -> stay skipped, do not turn into error
        if skipped_sources:
            return StageRun(spec.index, spec.name, primary, "skipped",
                            summary="; ".join(skipped_sources))

        # primary succeeded but an extra source failed -> the failure must be observable; without candidates the whole stage errors (avoid done(0) hiding failures)
        if extra_errors:
            error_str = "; ".join(extra_errors)
            if stage_candidates:
                summary = ", ".join(per_source_summary) if per_source_summary else f"{primary}: {len(stage_candidates)}"
                summary += f" | extra failures: {error_str}"
                return StageRun(spec.index, spec.name, primary, "done",
                                hit_count=len(stage_candidates), error=error_str, summary=summary)
            return StageRun(spec.index, spec.name, primary, "error",
                            error=error_str,
                            summary=f"stage produced no candidates; extra failures: {error_str}")

        if stage_candidates:
            summary = ", ".join(per_source_summary) if per_source_summary else f"{primary}: {len(stage_candidates)}"
            return StageRun(spec.index, spec.name, primary, "done",
                            hit_count=len(stage_candidates), summary=summary)

        return StageRun(spec.index, spec.name, primary, "done",
                        hit_count=0, summary=f"{primary}: 0")

    def _stage_precondition(self, spec, context, kinds) -> str | None:
        # R3-fix: centralize the structural preconditions shared by existing and new sources (existing sources need no should_skip)
        # combined execution: check whether any source in kinds depends on a missing embedding / linked_fmea
        if "fmea_graph" in kinds and context.stage == "d4" and not context.linked_fmea:
            return "No linked FMEA"
        embedding_dependent = {"semantic_search", "same_type_product_kb", "lessons_learned",
                               "historical_capa", "historical_capa_measure", "knowledge_entry"}
        if self.embedding is None and any(k in embedding_dependent for k in kinds):
            return "No embedding"
        return None

    async def _lookup_linked_fmea_causes(self, context) -> list[RecommendationCandidate]:
        # R10-fix: D5 stage 2 looks up the linked FMEA's FailureCauses directly (by D4 root-cause keywords), no embedding needed.
        # embedding unavailable / semantic 0 hits still expands FMEA controls (consistent with the existing pure function _match_existing_controls).
        from app.utils.text import extract_keywords
        linked = context.linked_fmea
        if not linked or not linked.get("graph_data"):
            return []
        d4 = context.capa_data.get("d4_root_cause", "") or context.capa_data.get("d2_description", "")
        keywords = extract_keywords(d4)
        if not keywords:
            return []
        graph = linked["graph_data"]; node_map = {n["id"]: n for n in graph.get("nodes", [])}
        edges = graph.get("edges", [])
        forward: dict[str, list] = {}
        for e in edges:
            forward.setdefault(e["source"], []).append((e["target"], e["type"]))
        cands: list[RecommendationCandidate] = []
        for node in graph.get("nodes", []):
            if node.get("type") != "FailureCause":
                continue
            name = node.get("name", ""); desc = node.get("description", "")
            if not any(kw in name or kw in desc for kw in keywords):
                continue
            fm_id = fm_name = None
            for tgt, etype in forward.get(node["id"], []):
                if etype == "CAUSE_OF" and node_map.get(tgt, {}).get("type") == "FailureMode":
                    fm_id = tgt; fm_name = node_map[tgt].get("name"); break
            cands.append(RecommendationCandidate(
                source="fmea_graph", content=name, category=None, confidence=0.5,
                match_reason="Linked FMEA failure cause (direct D4 keyword lookup)",
                metadata={"failure_cause_node_id": node["id"], "failure_cause_desc": desc or None,
                          "failure_mode_node_id": fm_id, "failure_mode_name": fm_name,
                          "fmea_id": str(linked["fmea_id"]), "fmea_document_no": linked.get("document_no"),
                          "product_line_code": linked.get("product_line_code"), "stage_index": 2}))
        return cands

    async def _exec_llm_stage(self, spec, fused, context) -> tuple[StageRun, list[RecommendationCandidate]]:
        # LLM enrich over FUSED set (keeps the existing fusion->LLM order, R2 fix); returns (StageRun, enriched candidates)
        if self.pc is None:
            return StageRun(spec.index, spec.name, "llm", "skipped", summary="No LLM",
                            llm_attempted=0, llm_succeeded=0, llm_failed=0), fused
        try:
            outcome = await self.llm_layer.enrich(fused, context)
            for c in outcome.candidates:
                c.metadata.setdefault("stage_index", spec.index)
            # R6+R11-fix: total failure (attempted>0 and succeeded=0) -> status='error' (not green, DAG shows red),
            # **return the original fused candidates (not outcome.candidates -- that may be empty and would drop the deterministic fused recommendations, R11 fix)**
            # + write the llm_failed audit (attempted>0); partial failure -> done (summary records the failed count), return outcome.candidates
            status = "error" if (outcome.attempted > 0 and outcome.succeeded == 0) else "done"
            returned_cands = fused if status == "error" else outcome.candidates
            if status == "done":
                for c in returned_cands:
                    c.metadata.setdefault("stage_index", spec.index)
            return StageRun(spec.index, spec.name, "llm", status,
                            hit_count=len(returned_cands),
                            summary=f"attempted={outcome.attempted} succeeded={outcome.succeeded} failed={outcome.failed}",
                            llm_attempted=outcome.attempted, llm_succeeded=outcome.succeeded, llm_failed=outcome.failed), returned_cands
        except Exception as e:
            # R3+R4+R5-fix: LLMFusionLayer.enrich is hardened as catch-all (see below) and normally never raises -- this except only catches
            # unexpected non-LLM call errors (e.g. prompt construction bugs); no provider call completed, attempted=0 is honest, no audit.
            # enrich internal total failure (all provider calls attempted>0 failed) -> no raise, returns LLMOutcome(attempted>0, succeeded=0, failed=attempted)
            # → stage 11 error(R6 fix: total failure shows error, not green) + llm_attempted>0 -> _maybe_write_llm_audit writes status="llm_failed" (total failures are audited too, R5 fix)
            logger.warning(f"Stage 11 LLM enrich unexpected error: {e}")
            for c in fused:
                c.metadata.setdefault("stage_index", spec.index)
            return StageRun(spec.index, spec.name, "llm", "error", error=str(e)[:200],
                            summary="LLM enrichment failed, fused candidates kept",
                            llm_attempted=0, llm_succeeded=0, llm_failed=0), fused
