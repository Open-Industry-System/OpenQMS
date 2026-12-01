from __future__ import annotations

import uuid
from typing import Any

from app.services.recommendation_types import RecommendationCandidate, RecommendationContext


def _fmea_risk(node: dict[str, Any] | None) -> dict[str, Any]:
    """Extract AP / S / O / D from an FMEA graph node (provenance of FMEA-hit recommendations).

    FailureMode nodes carry severity/occurrence/detection/ap. Missing fields return None; nothing is invented.
    Rule-engine fallback candidates do not call this function (the caller uses the default AP=M).
    """
    if not node:
        return {"ap": None, "severity": None, "occurrence": None, "detection": None}
    return {
        "ap": node.get("ap"),
        "severity": node.get("severity"),
        "occurrence": node.get("occurrence"),
        "detection": node.get("detection"),
    }


class FMEAGraphSource:
    """Structural graph match of the linked FMEA. Pure structure parsing, no text matching."""

    name = "fmea_graph"

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        linked_fmea = context.linked_fmea
        if not linked_fmea or not linked_fmea.get("graph_data"):
            return []

        capa_data = context.capa_data
        target_node_id = capa_data.get("fmea_node_id")
        if not target_node_id:
            return []

        graph = linked_fmea["graph_data"]
        node_map = {n["id"]: n for n in graph.get("nodes", [])}
        edges = graph.get("edges", [])

        forward_edges: dict[str, list[tuple[str, str]]] = {}
        for e in edges:
            forward_edges.setdefault(e["source"], []).append((e["target"], e["type"]))

        reverse_edges: dict[str, list[tuple[str, str]]] = {}
        for e in edges:
            reverse_edges.setdefault(e["target"], []).append((e["source"], e["type"]))

        target_node = node_map.get(target_node_id)
        if not target_node:
            return []

        # Resolve to FailureMode IDs
        failure_mode_ids: list[str] = []
        ntype = target_node["type"]
        if ntype == "FailureCause":
            for tgt, etype in forward_edges.get(target_node_id, []):
                if etype == "CAUSE_OF" and node_map.get(tgt, {}).get("type") == "FailureMode":
                    failure_mode_ids.append(tgt)
        elif ntype == "FailureMode":
            failure_mode_ids.append(target_node_id)
        elif ntype in ("Function", "ProcessStepFunction", "ProcessItemFunction", "ProcessWorkElementFunction"):
            for tgt, etype in forward_edges.get(target_node_id, []):
                if etype == "HAS_FAILURE_MODE" and node_map.get(tgt, {}).get("type") == "FailureMode":
                    failure_mode_ids.append(tgt)

        # For each FailureMode, find FailureCauses
        results: list[RecommendationCandidate] = []
        for fm_id in failure_mode_ids:
            fm_node = node_map.get(fm_id, {})
            cause_ids = [
                src
                for src, etype in reverse_edges.get(fm_id, [])
                if etype == "CAUSE_OF" and node_map.get(src, {}).get("type") == "FailureCause"
            ]
            for cause_id in cause_ids:
                cause_node = node_map.get(cause_id, {})
                results.append(RecommendationCandidate(
                    source="fmea_graph",
                    content=cause_node.get("name", ""),
                    category=None,
                    confidence=0.6,
                    match_reason="Linked FMEA failure cause",
                    metadata={
                        "failure_cause_node_id": cause_id,
                        "failure_cause_desc": cause_node.get("description"),
                        "failure_mode_node_id": fm_id,
                        "failure_mode_name": fm_node.get("name"),
                        "fmea_document_no": linked_fmea.get("document_no"),
                        "fmea_id": str(linked_fmea["fmea_id"]),
                        "product_line_code": linked_fmea.get("product_line_code"),
                        **_fmea_risk(fm_node),
                    },
                ))

            # If no FailureCause matched but FM was found, return FM-level match
            if not cause_ids:
                results.append(RecommendationCandidate(
                    source="fmea_graph",
                    content=fm_node.get("name", ""),
                    category=None,
                    confidence=0.4,
                    match_reason="Linked FMEA failure mode",
                    metadata={
                        "failure_mode_node_id": fm_id,
                        "failure_mode_name": fm_node.get("name"),
                        "fmea_document_no": linked_fmea.get("document_no"),
                        "fmea_id": str(linked_fmea["fmea_id"]),
                        "product_line_code": linked_fmea.get("product_line_code"),
                        **_fmea_risk(fm_node),
                    },
                ))

        return results


from sqlalchemy import text

from app.services.embedding_provider import EmbeddingProvider


class SemanticSearchSource:
    """FMEA node semantic search via pgvector retrieval + graph structure backtracking."""

    name = "semantic_search"

    def __init__(self, db, embedding_provider: EmbeddingProvider | None):
        self.db = db
        self.embedding = embedding_provider

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        if not self.embedding:
            return []

        # NEW: Explicit guard for no permission
        if context.user_product_lines == []:
            return []

        capa_data = context.capa_data
        if context.stage == "d4":
            query_text = capa_data.get("d2_description", "")
        else:
            query_text = capa_data.get("d4_root_cause", "")
            if not query_text:
                query_text = capa_data.get("d2_description", "")

        if not query_text or not query_text.strip():
            return []

        query_vector = await self.embedding.embed([query_text])
        if not query_vector:
            return []

        vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        user_pls = context.user_product_lines

        params: dict[str, Any] = {
            "query_vector": vec_str,
            "limit": 20,
        }
        pl_filter = ""
        if user_pls is not None:
            pl_filter = "AND de.product_line_code = ANY(:product_line_codes)"
            params["product_line_codes"] = user_pls

        # R17-fix: scope by factory_id to prevent cross-factory reads of the same PL (None adds no filter, existing behavior)
        factory_filter = ""
        if context.factory_id is not None:
            factory_filter = "AND de.factory_id = :factory_id"
            params["factory_id"] = context.factory_id

        # SQL-level node_type filter: only FailureCause / FailureMode are useful for D4/D5
        # Metadata JSONB stores node_type from embedding_sync_worker
        stmt = text(f"""
            SELECT de.entity_id AS fmea_id, de.node_id,
                   1 - (de.embedding <=> CAST(:query_vector AS vector)) AS similarity,
                   de.product_line_code
            FROM document_embeddings de
            WHERE de.entity_type = 'fmea_node'
              AND (de.metadata->>'node_type' = 'FailureCause'
                   OR de.metadata->>'node_type' = 'FailureMode')
              {pl_filter}
              {factory_filter}
            ORDER BY de.embedding <=> CAST(:query_vector AS vector)
            LIMIT :limit
        """)

        rows = await self.db.execute(stmt, params)
        raw_matches = rows.fetchall()

        # turn the preloaded fmea_docs into a map for O(1) backtracking
        doc_map = {str(d["fmea_id"]): d for d in (context.fmea_docs or []) if d.get("graph_data")}

        candidates: list[RecommendationCandidate] = []
        for row in raw_matches:
            fmea_id = str(row.fmea_id)
            node_id = row.node_id
            similarity = float(row.similarity)

            doc = doc_map.get(fmea_id)
            if not doc or not node_id:
                continue

            graph = doc["graph_data"]
            node_map = {n["id"]: n for n in graph.get("nodes", [])}
            node = node_map.get(node_id)
            if not node:
                continue

            node_type = node.get("type")
            edges = graph.get("edges", [])

            # D4: recall FailureCause or FailureMode
            if context.stage == "d4":
                if node_type == "FailureCause":
                    fm_id = None
                    fm_name = None
                    parent = None
                    for e in edges:
                        if e["source"] == node_id and e["type"] == "CAUSE_OF":
                            parent = node_map.get(e["target"])
                            if parent and parent.get("type") == "FailureMode":
                                fm_id = parent["id"]
                                fm_name = parent.get("name")
                                break
                    candidates.append(RecommendationCandidate(
                        source="semantic_search",
                        content=node.get("name", ""),
                        category=None,
                        confidence=similarity * 0.7,
                        match_reason="Semantically related failure cause",
                        metadata={
                            "failure_cause_node_id": node_id,
                            "failure_cause_desc": node.get("description"),
                            "failure_mode_node_id": fm_id,
                            "failure_mode_name": fm_name,
                            "fmea_id": fmea_id,
                            "fmea_document_no": doc.get("document_no"),
                            "product_line_code": doc.get("product_line_code"),
                            **_fmea_risk(parent),
                        },
                    ))
                elif node_type == "FailureMode":
                    candidates.append(RecommendationCandidate(
                        source="semantic_search",
                        content=node.get("name", ""),
                        category=None,
                        confidence=similarity * 0.5,
                        match_reason="Semantically related failure mode",
                        metadata={
                            "failure_mode_node_id": node_id,
                            "failure_mode_name": node.get("name"),
                            "fmea_id": fmea_id,
                            "fmea_document_no": doc.get("document_no"),
                            "product_line_code": doc.get("product_line_code"),
                            **_fmea_risk(node),
                        },
                    ))

            # D5: only recall FailureCauses (handed to FMEAControlExpander afterwards)
            elif context.stage == "d5" and node_type == "FailureCause":
                fm_id = None
                fm_name = None
                parent = None
                for e in edges:
                    if e["source"] == node_id and e["type"] == "CAUSE_OF":
                        parent = node_map.get(e["target"])
                        if parent and parent.get("type") == "FailureMode":
                            fm_id = parent["id"]
                            fm_name = parent.get("name")
                            break
                candidates.append(RecommendationCandidate(
                    source="semantic_search",
                    content=node.get("name", ""),
                    category=None,
                    confidence=similarity * 0.8,
                    match_reason="Semantically related failure cause",
                    metadata={
                        "failure_cause_node_id": node_id,
                        "failure_cause_desc": node.get("description"),
                        "failure_mode_node_id": fm_id,
                        "failure_mode_name": fm_name,
                        "fmea_id": fmea_id,
                        "fmea_document_no": doc.get("document_no"),
                        "product_line_code": doc.get("product_line_code"),
                        **_fmea_risk(parent),
                    },
                ))

        return candidates


class HistoricalCAPASource:
    """Historical CAPA D2->D2 semantic match. Only searches D8_CLOSURE."""

    name = "historical_capa"

    def __init__(self, db, embedding_provider: EmbeddingProvider | None):
        self.db = db
        self.embedding = embedding_provider

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        if not self.embedding:
            return []

        # NEW: Explicit guard for no permission
        if context.user_product_lines == []:
            return []

        d2 = context.capa_data.get("d2_description", "")
        if not d2 or not d2.strip():
            return []

        query_vector = await self.embedding.embed([d2])
        if not query_vector:
            return []

        vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        user_pls = context.user_product_lines

        # try the same product line (or the user's allowed product lines) first
        # note: user_pls None means admin (unrestricted) and must not be widened
        # user_pls is [] means no permission and must return empty
        # user_pls is ["xxx"] -> search these product lines' CAPAs first CAPA
        capa_pl = context.capa_data.get("product_line_code")
        search_pls = user_pls
        if user_pls is not None and capa_pl and capa_pl in user_pls:
            # search the current CAPA's product line first
            search_pls = [capa_pl]

        results = await self._search(vec_str, search_pls, "d2_description", limit=5,
                                     factory_id=context.factory_id)
        if not results and user_pls is not None and len(user_pls) > 1 and capa_pl in user_pls:
            # no results in the current product line, widen to all product lines the user may access
            results = await self._search(vec_str, user_pls, "d2_description", limit=5,
                                        factory_id=context.factory_id)

        return results

    async def _search(
        self,
        vec_str: str,
        product_line_codes: list[str] | None,
        target_field: str,
        limit: int,
        factory_id: uuid.UUID | None = None,
    ) -> list[RecommendationCandidate]:
        params: dict[str, Any] = {
            "query_vector": vec_str,
            "target_field": target_field,
            "limit": limit,
        }
        pl_filter = ""
        if product_line_codes is not None:
            pl_filter = "AND de.product_line_code = ANY(:product_line_codes)"
            params["product_line_codes"] = product_line_codes

        # R17-fix: scope by factory_id to prevent cross-factory reads of the same PL (None adds no filter, existing behavior)
        factory_filter = ""
        if factory_id is not None:
            factory_filter = "AND de.factory_id = :factory_id AND capa.factory_id = :factory_id"
            params["factory_id"] = factory_id

        stmt = text(f"""
            SELECT de.entity_id, de.chunk_text,
                   1 - (de.embedding <=> CAST(:query_vector AS vector)) AS similarity,
                   capa.document_no, capa.severity, capa.updated_at AS source_updated_at,
                   capa.d4_root_cause, capa.d5_correction, de.product_line_code
            FROM document_embeddings de
            JOIN capa_eightd capa ON de.entity_id = capa.report_id
            WHERE de.entity_type = 'capa'
              AND de.entity_field = :target_field
              AND capa.status = 'D8_CLOSURE'
              {pl_filter}
              {factory_filter}
            ORDER BY de.embedding <=> CAST(:query_vector AS vector)
            LIMIT :limit
        """)

        rows = await self.db.execute(stmt, params)
        candidates: list[RecommendationCandidate] = []
        for row in rows.mappings():
            sim = row["similarity"]
            capa_id = str(row["entity_id"])
            candidates.append(RecommendationCandidate(
                source="historical_capa",
                content=row["d4_root_cause"] or row["chunk_text"],
                category=None,
                confidence=min(float(sim) * 0.8, 0.8),
                match_reason=f"Historical CAPA [{row['document_no']}] similar problem",
                metadata={
                    "historical_capa_id": capa_id,
                    "document_no": row["document_no"],
                    "d5_correction": row["d5_correction"],
                    "product_line_code": row["product_line_code"],
                    "severity": row["severity"],
                    "source_updated_at": row["source_updated_at"],
                },
            ))
        return candidates


class HistoricalCAPAMeasureSource:
    """Historical CAPA D4->D4 match -> recommend D5 actions."""

    name = "historical_capa_measure"

    def __init__(self, db, embedding_provider: EmbeddingProvider | None):
        self.db = db
        self.embedding = embedding_provider

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        if not self.embedding:
            return []

        # NEW: Explicit guard for no permission
        if context.user_product_lines == []:
            return []

        d4 = context.capa_data.get("d4_root_cause", "")
        if not d4 or not d4.strip():
            return []

        query_vector = await self.embedding.embed([d4])
        if not query_vector:
            return []

        vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
        user_pls = context.user_product_lines

        capa_pl = context.capa_data.get("product_line_code")
        search_pls = user_pls
        if user_pls is not None and capa_pl and capa_pl in user_pls:
            search_pls = [capa_pl]

        results = await self._search(vec_str, search_pls, "d4_root_cause", limit=5,
                                     factory_id=context.factory_id)
        if not results and user_pls is not None and len(user_pls) > 1 and capa_pl in user_pls:
            results = await self._search(vec_str, user_pls, "d4_root_cause", limit=5,
                                        factory_id=context.factory_id)

        return results

    async def _search(
        self,
        vec_str: str,
        product_line_codes: list[str] | None,
        target_field: str,
        limit: int,
        factory_id: uuid.UUID | None = None,
    ) -> list[RecommendationCandidate]:
        params: dict[str, Any] = {
            "query_vector": vec_str,
            "target_field": target_field,
            "limit": limit,
        }
        pl_filter = ""
        if product_line_codes is not None:
            pl_filter = "AND de.product_line_code = ANY(:product_line_codes)"
            params["product_line_codes"] = product_line_codes

        # R17-fix: scope by factory_id to prevent cross-factory reads of the same PL (None adds no filter, existing behavior)
        factory_filter = ""
        if factory_id is not None:
            factory_filter = "AND de.factory_id = :factory_id AND capa.factory_id = :factory_id"
            params["factory_id"] = factory_id

        stmt = text(f"""
            SELECT de.entity_id, de.chunk_text,
                   1 - (de.embedding <=> CAST(:query_vector AS vector)) AS similarity,
                   capa.document_no, capa.severity, capa.updated_at AS source_updated_at,
                   capa.d5_correction, de.product_line_code
            FROM document_embeddings de
            JOIN capa_eightd capa ON de.entity_id = capa.report_id
            WHERE de.entity_type = 'capa'
              AND de.entity_field = :target_field
              AND capa.status = 'D8_CLOSURE'
              {pl_filter}
              {factory_filter}
            ORDER BY de.embedding <=> CAST(:query_vector AS vector)
            LIMIT :limit
        """)

        rows = await self.db.execute(stmt, params)
        candidates: list[RecommendationCandidate] = []
        for row in rows.mappings():
            sim = row["similarity"]
            capa_id = str(row["entity_id"])
            d5 = row["d5_correction"]
            if not d5:
                continue
            candidates.append(RecommendationCandidate(
                source="historical_capa_measure",
                content=d5,
                category="corrective",
                confidence=min(float(sim) * 0.85, 0.85),
                match_reason=f"Historical CAPA [{row['document_no']}] similar root cause, verified effective",
                metadata={
                    "historical_capa_id": capa_id,
                    "document_no": row["document_no"],
                    "product_line_code": row["product_line_code"],
                    "severity": row["severity"],
                    "source_updated_at": row["source_updated_at"],
                },
            ))
        return candidates


class RuleEngineSource:
    """Rule-engine fallback -- D4 root-cause suggestions."""

    name = "rule_engine"

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        from app.services.recommendation_service import RuleEngine

        d2 = context.capa_data.get("d2_description", "")
        if not d2 or not d2.strip():
            return []

        engine = RuleEngine()
        result = engine.evaluate("failure_cause", {"input_text": d2, "failure_mode": d2})

        candidates: list[RecommendationCandidate] = []
        for s in result.suggestions:
            candidates.append(RecommendationCandidate(
                source="rule_engine",
                content=s.name,
                category=None,
                confidence=s.confidence * 0.5,
                match_reason="Rule engine inference",
                # rule-engine fallback without FMEA hit: AP defaults to M, S/O/D stay empty (nothing invented)
                metadata={"explanation": s.explanation, "ap": "M"},
            ))
        return candidates


class RuleEngineMeasureSource:
    """Rule-engine fallback -- D5 generic action suggestions."""

    name = "rule_engine_measure"

    async def retrieve(self, context: RecommendationContext) -> list[RecommendationCandidate]:
        from app.services.recommendation_service import RuleEngine

        engine = RuleEngine()

        # Try to get AP level (and S/O/D) from linked FMEA
        ap_level = None
        risk: dict[str, Any] = {"ap": None, "severity": None, "occurrence": None, "detection": None}
        linked_fmea = context.linked_fmea
        target_node_id = context.capa_data.get("fmea_node_id")
        if linked_fmea and linked_fmea.get("graph_data"):
            graph = linked_fmea["graph_data"]
            node_map = {n["id"]: n for n in graph.get("nodes", [])}
            edges = graph.get("edges", [])

            target_fm_id = None
            if target_node_id:
                target_node = node_map.get(target_node_id)
                if target_node:
                    if target_node["type"] == "FailureMode":
                        target_fm_id = target_node_id
                    elif target_node["type"] == "FailureCause":
                        for e in edges:
                            if e["source"] == target_node_id and e["type"] == "CAUSE_OF":
                                parent = node_map.get(e["target"])
                                if parent and parent.get("type") == "FailureMode":
                                    target_fm_id = e["target"]
                                    break

            target_fm = node_map.get(target_fm_id) if target_fm_id else None
            if target_fm and target_fm.get("ap"):
                ap_level = target_fm["ap"]
                risk = _fmea_risk(target_fm)
            else:
                for node in graph.get("nodes", []):
                    if node.get("type") == "FailureMode" and node.get("ap"):
                        ap_level = node["ap"]
                        risk = _fmea_risk(node)
                        break

        failure_mode_text = context.capa_data.get("d2_description", "")
        ctx = {"failure_mode": failure_mode_text, "ap": ap_level or "M"}
        result = engine.evaluate("measure", ctx)

        candidates: list[RecommendationCandidate] = []
        for s in result.suggestions:
            cat = s.explanation or "preventive"
            candidates.append(RecommendationCandidate(
                source="rule_engine",
                content=s.name,
                category=cat,
                confidence=s.confidence,
                match_reason=f"AP={ap_level or 'M'} rule suggestion",
                metadata={
                    "basis": f"AP={ap_level or 'M'}",
                    "ap": ap_level or "M",
                    "severity": risk.get("severity"),
                    "occurrence": risk.get("occurrence"),
                    "detection": risk.get("detection"),
                },
            ))
        return candidates


class FMEAControlExpander:
    """D5 Stage 2: expand Controls by graph traversal from the recalled FailureCauses."""

    name = "fmea_graph"

    async def expand(
        self,
        cause_candidates: list[RecommendationCandidate],
        fmea_docs: list[dict[str, Any]],
    ) -> list[RecommendationCandidate]:
        """Take the FailureCause candidates recalled in stage 1 and expand them into Control candidates."""
        controls: list[RecommendationCandidate] = []
        seen: set[tuple[str, str]] = set()

        # Build fmea_id -> doc map
        doc_map = {str(doc["fmea_id"]): doc for doc in fmea_docs if doc.get("graph_data")}

        for cause_candidate in cause_candidates:
            cause_id = cause_candidate.metadata.get("failure_cause_node_id")
            fmea_id = cause_candidate.metadata.get("fmea_id")
            if not cause_id or not fmea_id:
                continue

            doc = doc_map.get(fmea_id)
            if not doc:
                continue

            graph = doc["graph_data"]
            node_map = {n["id"]: n for n in graph.get("nodes", [])}
            edges = graph.get("edges", [])

            forward_edges: dict[str, list[tuple[str, str]]] = {}
            for e in edges:
                forward_edges.setdefault(e["source"], []).append((e["target"], e["type"]))

            fm_id = cause_candidate.metadata.get("failure_mode_node_id")
            fm_name = cause_candidate.metadata.get("failure_mode_name")
            cause_name = cause_candidate.content
            fm_risk = _fmea_risk(node_map.get(fm_id))

            # Path 1: Cause -> PREVENTED_BY -> PreventionControl
            for tgt, etype in forward_edges.get(cause_id, []):
                if etype == "PREVENTED_BY":
                    ctrl = node_map.get(tgt)
                    if ctrl and ctrl.get("type") == "PreventionControl":
                        key = (tgt, "prevention")
                        if key not in seen:
                            seen.add(key)
                            controls.append(RecommendationCandidate(
                                source="fmea_graph",
                                content=ctrl.get("name", ""),
                                category="prevention",
                                confidence=0.6,
                                match_reason="FMEA prevention control",
                                metadata={
                                    "failure_mode_node_id": fm_id,
                                    "failure_mode_name": fm_name,
                                    "failure_cause_node_id": cause_id,
                                    "failure_cause_name": cause_name,
                                    "control_node_id": tgt,
                                    "control_type": "prevention",
                                    "fmea_id": fmea_id,
                                    "fmea_document_no": doc.get("document_no"),
                                    **fm_risk,
                                },
                            ))

            # Path 2: Cause -> DETECTED_BY -> DetectionControl
            for tgt, etype in forward_edges.get(cause_id, []):
                if etype == "DETECTED_BY":
                    ctrl = node_map.get(tgt)
                    if ctrl and ctrl.get("type") == "DetectionControl":
                        key = (tgt, "detection")
                        if key not in seen:
                            seen.add(key)
                            controls.append(RecommendationCandidate(
                                source="fmea_graph",
                                content=ctrl.get("name", ""),
                                category="detection",
                                confidence=0.55,
                                match_reason="FMEA detection control (cause level)",
                                metadata={
                                    "failure_mode_node_id": fm_id,
                                    "failure_mode_name": fm_name,
                                    "failure_cause_node_id": cause_id,
                                    "failure_cause_name": cause_name,
                                    "control_node_id": tgt,
                                    "control_type": "detection",
                                    "fmea_id": fmea_id,
                                    "fmea_document_no": doc.get("document_no"),
                                    **fm_risk,
                                },
                            ))

            # Path 3: FailureMode -> DETECTED_BY -> DetectionControl
            if fm_id:
                for tgt, etype in forward_edges.get(fm_id, []):
                    if etype == "DETECTED_BY":
                        ctrl = node_map.get(tgt)
                        if ctrl and ctrl.get("type") == "DetectionControl":
                            key = (tgt, "detection")
                            if key not in seen:
                                seen.add(key)
                                controls.append(RecommendationCandidate(
                                    source="fmea_graph",
                                    content=ctrl.get("name", ""),
                                    category="detection",
                                    confidence=0.5,
                                    match_reason="FMEA detection control (failure mode level)",
                                    metadata={
                                        "failure_mode_node_id": fm_id,
                                        "failure_mode_name": fm_name,
                                        "failure_cause_node_id": cause_id,
                                        "failure_cause_name": cause_name,
                                        "control_node_id": tgt,
                                        "control_type": "detection",
                                        "fmea_id": fmea_id,
                                        "fmea_document_no": doc.get("document_no"),
                                        **fm_risk,
                                    },
                                ))

        return controls
