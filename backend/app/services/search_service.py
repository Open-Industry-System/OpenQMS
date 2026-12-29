"""Search service: hybrid vector + fulltext search with RRF fusion, and RAG Q&A."""
import hashlib
import logging
import time
import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.permissions import Module, PermissionLevel, get_user_permission
from app.models.user import User
from app.schemas.search import QARequest, QAResponse, QASource, SearchResultItem, SemanticSearchResponse
from app.services.capa_d4_material import ordinary_capa_predicate
from app.services.fmea_search_source import CURRENT_FMEA
from app.services.search_budget import ASK_UNITS, MAX_OUTPUT_TOKENS, MAX_PROMPT_BYTES

logger = logging.getLogger(__name__)


def _stable_query_hash(question: str) -> str:
    return hashlib.sha256(question.strip().encode()).hexdigest()[:16]


def _stable_source_hash(sources) -> str:
    # sort + dedup entity_ids before hashing so source order doesn't split correlation_id
    ids = sorted({str(getattr(s, "entity_id", "")) for s in sources})
    return hashlib.sha256(":".join(ids).encode()).hexdigest()[:16]


# Map entity_type to Module permission enum
ENTITY_MODULE_MAP = {
    "fmea_node": Module.FMEA,
    "capa": Module.CAPA,
    "audit_finding": Module.AUDIT,
    "complaint": Module.CUSTOMER_QUALITY,
    "scar": Module.SCAR,
    "rma": Module.CUSTOMER_QUALITY,
}


class SearchService:
    def __init__(self, db: AsyncSession, embedding_provider=None):
        self.db = db
        self.embedding = embedding_provider
        # Request-local coordinates survive the commit without exposing product
        # lines on the public QASource schema.
        self._fmea_hits = {}
        self._qa_sources: set[tuple[str, str | None]] = set()

    async def require_knowledge(self, scope):
        from app.services.capa_current_access import current_module_access

        levels, factories, lines = await current_module_access(
            self.db, scope, Module.KNOWLEDGE_GRAPH, PermissionLevel.VIEW,
        )
        # Never use the ORM identity's stale role for search filtering after a reassignment.
        if await self.db.scalar(select(User.role_id).where(User.user_id == scope.user.user_id)) != scope.user.role_id:
            raise PermissionError

        if not self._qa_sources:
            return
        for entity_type, _ in self._qa_sources:
            module = ENTITY_MODULE_MAP.get(entity_type)
            if module is None or levels.get(module, 0) < PermissionLevel.VIEW:
                raise PermissionError
        factory_ids = factories.accessible_factory_ids
        if lines.mode == "ALL" and factory_ids is None:
            return
        from app.models.product_line import ProductLine

        required = {code for _, code in self._qa_sources}
        if None in required or (lines.mode != "ALL" and not required.issubset(lines.codes or [])):
            raise PermissionError
        query = select(ProductLine.code).where(ProductLine.code.in_(required), ProductLine.is_active.is_(True))
        if factory_ids is not None:
            query = query.where(ProductLine.factory_id.in_(factory_ids))
        if required != set(await self.db.scalars(query)):
            raise PermissionError

    async def authorized_ask(self, body: QARequest, scope, tenant_schema: str) -> QAResponse:
        from app.services.egress_guard import with_delivery_guard

        self._qa_sources.clear()
        return await with_delivery_guard(lambda: self.require_knowledge(scope), lambda: self.ask(
            **body.model_dump(), user=scope.user, tenant_schema=tenant_schema,
        ))

    async def _check_fmea_hits(self, user):
        if not self._fmea_hits:
            return
        from types import SimpleNamespace
        from app.services.capa_current_access import current_module_access
        from app.services.capa_d4_material import require_current_egress_statement

        await require_current_egress_statement(self.db)
        levels, factories, lines = await current_module_access(
            self.db, SimpleNamespace(user=user), Module.KNOWLEDGE_GRAPH, PermissionLevel.VIEW,
        )
        if levels.get(Module.FMEA, 0) < PermissionLevel.VIEW:
            raise PermissionError("SourceUnavailable")
        rows = await self.db.execute(text(f"""
            SELECT de.id, de.entity_id, de.node_id, de.chunk_text, de.product_line_code, de.metadata, de.factory_id
            FROM document_embeddings de WHERE de.id = ANY(:ids) AND de.entity_type = 'fmea_node'
              AND {CURRENT_FMEA}
        """), {"ids": list(self._fmea_hits)})
        allowed = factories.accessible_factory_ids
        current = {
            row.id: tuple(row)[1:-1] for row in rows
            if (allowed is None or row.factory_id in allowed)
            and (lines.mode == "ALL" or (lines.mode == "EXPLICIT" and row.product_line_code in (lines.codes or [])))
        }
        if current != self._fmea_hits:
            raise PermissionError("SourceUnavailable")

    async def require_current_capa_sources(self, user, sources):
        await self._check_fmea_hits(user)
        from app.services.capa_d4_material import legacy_capa_read_binding
        for source in sources:
            if source.entity_type == 'capa':
                await legacy_capa_read_binding(self.db, user, source.entity_id)

    async def _get_user_product_lines(self, user: User) -> list[str] | None:
        """Resolve active lines and factory grants for the current request."""

        from app.core.factory_scope import get_user_factory_ids, get_user_product_line_codes, resolve_factory_scope
        from app.models.product_line import ProductLine

        factories = resolve_factory_scope(
            user, await get_user_factory_ids(user, self.db),
            await get_user_permission(user, Module.GROUP, self.db) >= PermissionLevel.ADMIN,
        ).accessible_factory_ids
        if user.role_definition and user.role_definition.bypass_row_level_security:
            if factories is None:
                return None
            return list(await self.db.scalars(select(ProductLine.code).where(
                ProductLine.factory_id.in_(factories), ProductLine.is_active.is_(True),
            )))
        return await get_user_product_line_codes(user, self.db, factories)

    async def _write_rag_audit(
        self,
        *,
        user: User,
        question: str,
        sources,
        tenant_schema: str,
        status: str,
        model: str | None,
        error: str | None = None,
    ) -> None:
        from app.services.agent import audit as audit_mod

        new_values: dict = {"status": status, "model": model, "reserved_units": ASK_UNITS}
        if error is not None:
            new_values["error"] = error
        await audit_mod.write_audit_raw(
            self.db,
            user_id=user.user_id,
            factory_id=None,
            tenant_schema=tenant_schema,
            table_name="rag_qa",
            record_id=uuid.uuid5(uuid.NAMESPACE_URL, f"rag_qa:{_stable_query_hash(question)}"),
            action="llm_rag_qa",
            correlation_id=uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"rag_qa:{_stable_query_hash(question)}:{_stable_source_hash(sources)}",
            ),
            new_values=new_values,
        )

    async def semantic_search(
        self,
        query: str,
        user: User,
        product_line_code: str | None = None,
        product_type_code: str | None = None,
        entity_types: list[str] | None = None,
        limit: int = 20,
    ) -> SemanticSearchResponse:
        """Hybrid search: vector cosine + fulltext, merged with RRF."""
        start = time.monotonic()

        self._fmea_hits.clear()
        # Derive user's accessible product lines
        user_pls = await self._get_user_product_lines(user)

        # Build filter conditions
        filters = []
        params: dict = {"fetch_limit": limit * 3}

        if product_line_code:
            if user_pls is not None and product_line_code not in user_pls:
                elapsed = int((time.monotonic() - start) * 1000)
                return SemanticSearchResponse(results=[], total=0, query_time_ms=elapsed)
            filters.append("product_line_code = :product_line_code")
            params["product_line_code"] = product_line_code
        else:
            if user_pls is not None:
                filters.append("product_line_code = ANY(:user_product_lines)")
                params["user_product_lines"] = user_pls

        if product_type_code:
            from app.models.product_line import ProductLine

            type_pls = await self.db.execute(
                select(ProductLine.code).where(
                    ProductLine.product_type_code == product_type_code,
                    ProductLine.is_active.is_(True),
                )
            )
            codes = [r[0] for r in type_pls.fetchall()]
            if product_line_code:
                # If both are supplied, the product line must belong to the chosen
                # type; otherwise the type filter is silently ignored (the brief's
                # "product_line_code takes precedence" rule would let a stale
                # global product-line selection override a freshly-picked type).
                # Returning empty is safer than honoring the mismatched PL.
                if product_line_code not in codes:
                    elapsed = int((time.monotonic() - start) * 1000)
                    return SemanticSearchResponse(results=[], total=0, query_time_ms=elapsed)
            elif codes:
                filters.append("product_line_code = ANY(:product_type_codes)")
                params["product_type_codes"] = codes
            else:
                filters.append("1 = 0")

        # Pre-filter by accessible modules
        accessible_modules = []
        for entity_type, module in ENTITY_MODULE_MAP.items():
            level = await get_user_permission(user, module, self.db)
            if level >= PermissionLevel.VIEW:
                accessible_modules.append(entity_type)
        if not accessible_modules:
            elapsed = int((time.monotonic() - start) * 1000)
            return SemanticSearchResponse(results=[], total=0, query_time_ms=elapsed)

        if entity_types:
            allowed = [t for t in entity_types if t in accessible_modules]
        else:
            allowed = accessible_modules
        if not allowed:
            elapsed = int((time.monotonic() - start) * 1000)
            return SemanticSearchResponse(results=[], total=0, query_time_ms=elapsed)

        filters.append("entity_type = ANY(:entity_types)")
        filters.append(f"(de.entity_type <> 'fmea_node' OR {CURRENT_FMEA})")
        filters.append(f"(entity_type <> 'capa' OR ({ordinary_capa_predicate('entity_id')}))")
        params["entity_types"] = allowed

        where_clause = " AND ".join(filters) if filters else "TRUE"

        # Vector search
        vector_results = []
        if self.embedding:
            query_vector = await self.embedding.embed([query])
            if query_vector:
                vec_str = "[" + ",".join(str(v) for v in query_vector[0]) + "]"
                params["query_vector"] = vec_str
                result = await self.db.execute(
                    text(f"""
                        SELECT id, entity_type, entity_id, node_id, entity_field,
                               chunk_text, product_line_code, metadata,
                               1 - (embedding <=> CAST(:query_vector AS vector)) AS score
                        FROM document_embeddings de
                        WHERE {where_clause}
                        ORDER BY embedding <=> CAST(:query_vector AS vector)
                        LIMIT :fetch_limit
                    """),
                    params,
                )
                vector_results = [dict(row._mapping) for row in result.fetchall()]

        # Fulltext search
        fulltext_results = []
        try:
            result = await self.db.execute(
                text(f"""
                    SELECT id, entity_type, entity_id, node_id, entity_field,
                           chunk_text, product_line_code, metadata,
                           ts_rank(tsv, query) AS score
                    FROM document_embeddings de,
                         plainto_tsquery('zhcfg', :query) query
                    WHERE tsv @@ query AND {where_clause}
                    ORDER BY ts_rank(tsv, query) DESC
                    LIMIT :fetch_limit
                """),
                {**params, "query": query},
            )
            fulltext_results = [dict(row._mapping) for row in result.fetchall()]
        except Exception as e:
            logger.warning(f"Fulltext search failed (zhcfg may not be available): {e}")

        # RRF fusion
        vector_weight = settings.SEARCH_VECTOR_WEIGHT
        fulltext_weight = settings.SEARCH_FULLTEXT_WEIGHT
        k = 60

        scores: dict[str, float] = {}
        item_map: dict[str, dict] = {}

        for rank, item in enumerate(vector_results):
            item_id = str(item["id"])
            scores[item_id] = scores.get(item_id, 0) + vector_weight / (k + rank)
            item_map[item_id] = {**item, "source": "vector"}

        for rank, item in enumerate(fulltext_results):
            item_id = str(item["id"])
            scores[item_id] = scores.get(item_id, 0) + fulltext_weight / (k + rank)
            if item_id not in item_map:
                item_map[item_id] = {**item, "source": "fulltext"}
            else:
                item_map[item_id]["source"] = "hybrid"

        sorted_ids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)[:limit]

        results = []
        for item_id in sorted_ids:
            item = item_map[item_id]
            if item['entity_type'] == 'capa':
                from app.services.capa_d4_material import legacy_capa_read_binding
                await legacy_capa_read_binding(self.db, user, item['entity_id'])
            if item["entity_type"] == "fmea_node":
                self._fmea_hits[item["id"]] = (item["entity_id"], item["node_id"], item["chunk_text"],
                                               item["product_line_code"], item["metadata"])
            item["score"] = round(scores[item_id], 4)
            results.append(SearchResultItem(**item))

        elapsed = int((time.monotonic() - start) * 1000)
        return SemanticSearchResponse(results=results, total=len(results), query_time_ms=elapsed)

    async def ask(
        self,
        question: str,
        user: User,
        tenant_schema: str,
        product_line_code: str | None = None,
        product_type_code: str | None = None,
        max_context_chunks: int = 10,
    ) -> QAResponse:
        """RAG Q&A: search + LLM answer with citations."""
        start = time.monotonic()

        from app.services.agent import provider_adapter
        from app.services.agent.provider_adapter import ProviderNotConfiguredError
        try:
            pc = await provider_adapter.build_client(self.db)
        except ProviderNotConfiguredError:
            pc = None

        search_result = await self.semantic_search(
            query=question,
            user=user,
            product_line_code=product_line_code,
            product_type_code=product_type_code,
            limit=max_context_chunks,
        )

        if not search_result.results:
            elapsed = int((time.monotonic() - start) * 1000)
            return QAResponse(
                answer="未找到相关记录。",
                sources=[],
                llm_available=pc is not None,
                query_time_ms=elapsed,
            )

        self._qa_sources = {(r.entity_type, r.product_line_code) for r in search_result.results
                            if r.entity_type != "capa"}
        sources = []
        for r in search_result.results:
            sources.append(QASource(
                entity_type=r.entity_type,
                entity_id=r.entity_id,
                document_no=r.metadata.get("document_no", ""),
                chunk_text=r.chunk_text,
                relevance_score=r.score,
            ))
        from app.services.capa_d4_material import legacy_capa_read_binding
        bindings = {str(source.entity_id): await legacy_capa_read_binding(self.db, user, source.entity_id)
                    for source in sources if source.entity_type == 'capa'}
        async def check_sources():
            await self._check_fmea_hits(user)
            for source in sources:
                if source.entity_type == 'capa' and bindings[str(source.entity_id)] != await legacy_capa_read_binding(
                        self.db, user, source.entity_id):
                    raise PermissionError('D4_SEARCH_MATERIAL_CHANGED')

        if pc is None:
            await check_sources()
            elapsed = int((time.monotonic() - start) * 1000)
            answer_parts = ["未配置 LLM，无法生成智能回答。以下是相关搜索结果：\n"]
            for i, s in enumerate(sources, 1):
                answer_parts.append(f"[{i}] {s.document_no} — {s.chunk_text[:100]}...")
            return QAResponse(
                answer="\n".join(answer_parts),
                sources=sources,
                llm_available=False,
                query_time_ms=elapsed,
            )

        context_parts = []
        for i, s in enumerate(sources, 1):
            context_parts.append(f"[{i}] ({s.entity_type}) {s.document_no}: {s.chunk_text}")
        context = "\n".join(context_parts)

        prompt = f"""你是一个质量管理系统助手。根据以下历史质量记录回答用户问题。

## 相关记录
{context}

## 用户问题
{question}

## 输出要求
请用中文回答。在回答中引用来源时使用 [1], [2] 等编号。
如果记录中没有相关信息，请如实说明。

**必须只返回以下 JSON 格式，不要添加任何其他文本、markdown 围栏或解释：**
{{"answer": "你的回答内容"}}"""

        if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            await check_sources()
            return QAResponse(answer="检索资料过长，请减少引用数量或缩小范围。", sources=[],
                              llm_available=True, query_time_ms=int((time.monotonic() - start) * 1000))
        if isinstance(pc, provider_adapter.ProviderClient):
            from dataclasses import replace
            pc = replace(pc, max_output_tokens=MAX_OUTPUT_TOKENS)
        try:
            await check_sources()
            rag_schema = {
                "type": "object",
                "properties": {
                    "answer": {"type": "string", "description": "基于上下文生成的回答，支持 markdown 格式"}
                },
                "required": ["answer"],
            }
            llm_response = await provider_adapter.with_delivery_guard(check_sources,
                lambda: provider_adapter.complete_json(pc, prompt, rag_schema))
            await check_sources()
            answer = llm_response.get("answer", "生成回答失败。")
            await self._write_rag_audit(
                user=user,
                question=question,
                sources=sources,
                tenant_schema=tenant_schema,
                status="success",
                model=pc.model,
            )
        except PermissionError:
            raise
        except Exception as e:
            await check_sources()
            logger.error(f"LLM call failed: {e}")
            answer = f"LLM 调用失败: {e}"
            await self._write_rag_audit(
                user=user,
                question=question,
                sources=sources,
                tenant_schema=tenant_schema,
                status="llm_failed",
                model=(pc.model if pc else None),
                error=str(e),
            )

        await check_sources()
        elapsed = int((time.monotonic() - start) * 1000)
        return QAResponse(
            answer=answer,
            sources=sources,
            llm_available=True,
            query_time_ms=elapsed,
        )
