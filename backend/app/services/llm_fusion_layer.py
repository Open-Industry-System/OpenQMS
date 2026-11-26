import asyncio
import dataclasses
import json
import logging
from dataclasses import dataclass
from typing import Any

from app.services.agent import provider_adapter
from app.services.recommendation_types import RecommendationCandidate, RecommendationContext

logger = logging.getLogger(__name__)


@dataclass
class LLMOutcome:
    """Result of an enrich() call: fused candidates + per-stage LLM counts."""
    candidates: list[RecommendationCandidate]
    attempted: int = 0   # stage-1 fusion + stage-2 fallback (max 2)
    succeeded: int = 0
    failed: int = 0


class LLMFusionLayer:
    """LLM fusion layer: writes recommendation reasons for candidates + fallback generation when there are too few candidates."""

    def __init__(self, pc, timeout: float | None = None):
        # Default to configured LLM_TIMEOUT (not a hardcoded 2s). Stage-11 fusion
        # with local models routinely exceeds 2s; US-E2E-01.2 saw attempted=2/failed=2.
        from app.config import settings

        self.pc = pc
        self.timeout = float(timeout if timeout is not None else settings.LLM_TIMEOUT)

    async def enrich(
        self,
        candidates: list[RecommendationCandidate],
        context: RecommendationContext | None,
    ) -> LLMOutcome:
        if self.pc is None:
            return LLMOutcome(candidates=list(candidates) if candidates else [], attempted=0)

        attempted = 0
        succeeded = 0
        failed = 0
        enriched: list[RecommendationCandidate] = []

        try:
            # stage 1: write recommendation reasons for the candidates (one batched fusion call)
            if candidates:
                attempted += 1
                try:
                    prompt = self._build_fusion_prompt(candidates, context)
                    result = await asyncio.wait_for(
                        provider_adapter.complete_json(self.pc, prompt, {}),
                        timeout=self.timeout,
                    )
                    enriched = self._merge_explanations(candidates, result)
                    succeeded += 1
                except Exception as e:
                    logger.warning(f"LLM fusion failed: {e}")
                    enriched = list(candidates)
                    failed += 1
            else:
                enriched = []

            # stage 2: generate independently when there are too few candidates (one fallback call)
            if len(enriched) < 3 and context is not None:
                attempted += 1
                try:
                    generated = await self._generate_fallback(context)
                    enriched.extend(generated)
                    succeeded += 1
                except Exception as e:
                    logger.warning(f"LLM fallback generation failed: {e}")
                    failed += 1
        except Exception as e:
            # R4-fix: enrich is hardened as catch-all; unexpected errors never propagate and an LLMOutcome with counts is returned LLMOutcome
            logger.warning(f"LLM enrich unexpected error (catch-all): {e}")
            return LLMOutcome(
                candidates=list(candidates),
                attempted=attempted,
                succeeded=succeeded,
                failed=attempted - succeeded,
            )

        return LLMOutcome(candidates=enriched, attempted=attempted,
                          succeeded=succeeded, failed=failed)

    def _build_fusion_prompt(
        self,
        candidates: list[RecommendationCandidate],
        context: RecommendationContext | None,
    ) -> str:
        d2 = context.capa_data.get("d2_description", "") if context else ""
        d4 = context.capa_data.get("d4_root_cause", "") if context else ""
        stage = context.stage if context else "d4"

        items = []
        for i, c in enumerate(candidates):
            items.append({
                "candidate_id": i,
                "source": c.source,
                "content": c.content,
                "confidence": c.confidence,
                "match_reason": c.match_reason,
            })

        system = (
            "You are a senior quality engineer experienced with the AIAG-VDA 8D problem-solving method. "
            "For every recommendation in the candidate list, write a one-sentence recommendation reason.\n\n"
            "Rules:\n"
            "1. You may only rewrite the match_reason field; never generate new content, node_id or other key fields\n"
            "2. The output must keep every candidate's candidate_id\n"
            "3. Do not add or remove candidates, only improve the reasons\n"
            "4. Output a JSON array"
        )

        user = f"""
Current 8D stage: {stage}
D2 problem description: {d2}
D4 root cause: {d4}

Candidate list:
{json.dumps(items, ensure_ascii=False)}

Output a JSON array: [{{"candidate_id": 0, "match_reason": "..."}}, ...]
"""
        return f"{system}\n\n{user}"

    def _merge_explanations(
        self,
        candidates: list[RecommendationCandidate],
        result: Any,
    ) -> list[RecommendationCandidate]:
        if not isinstance(result, list):
            logger.warning(f"LLM fusion returned non-list result: {type(result)}")
            return list(candidates)

        reason_map = {}
        for item in result:
            if isinstance(item, dict) and "candidate_id" in item:
                reason_map[item["candidate_id"]] = item.get("match_reason", "")

        merged = []
        for i, c in enumerate(candidates):
            if i in reason_map and reason_map[i]:
                merged.append(dataclasses.replace(c, match_reason=reason_map[i]))
            else:
                merged.append(c)
        return merged

    async def _generate_fallback(
        self,
        context: RecommendationContext | None,
    ) -> list[RecommendationCandidate]:
        if not context:
            return []
        d2 = context.capa_data.get("d2_description", "")
        d4 = context.capa_data.get("d4_root_cause", "")
        stage = context.stage

        prompt = f"""
You are a quality engineer. Generate suggestions for 8D stage {stage.upper()} based on the following information:

D2 problem description: {d2}
D4 root cause: {d4}

Output a JSON array; every item contains content, confidence (0.0-1.0), match_reason{", category (required for stage D5 only; one of: preventive / detection / corrective)" if stage == "d5" else ""}:
[{{"content": "...", "confidence": 0.5, "match_reason": "..."{', "category": "preventive"' if stage == "d5" else ""}}}]
"""

        result = await asyncio.wait_for(
            provider_adapter.complete_json(self.pc, prompt, {}),
            timeout=self.timeout,
        )

        candidates: list[RecommendationCandidate] = []
        if isinstance(result, list):
            for item in result:
                if isinstance(item, dict) and item.get("content"):
                    candidates.append(RecommendationCandidate(
                        source="llm",
                        content=item["content"],
                        category=item.get("category") if stage == "d5" else None,
                        confidence=float(item.get("confidence", 0.5)),
                        match_reason=item.get("match_reason", "LLM generated suggestion"),
                        metadata={},
                    ))
                else:
                    logger.warning(f"LLM fallback returned invalid item: {item}")
        return candidates
