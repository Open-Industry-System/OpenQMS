# backend/tests/test_capa_draft_service.py
import asyncio
import time
import uuid
import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock, MagicMock, patch

import app.services.capa_draft_service as capa_draft_service
from app.config import settings
from app.schemas.capa_draft import DraftRequest, DraftResponse, STEP_SCHEMA_MAP
from app.services.agent import provider_adapter
from app.services.capa_draft_service import (
    generate_draft,
    _render_structured,
    _build_prompt,
    _build_fmea_context,
    MAX_PROMPT_CHARS,
    _STEP_PRECONDITIONS,
    _FIELD_MIN_LENGTH,
    RATE_LIMIT_PER_MIN,
    _draft_cache,
    _rate_limit,
    _in_flight,
)


# ---------- initialization ----------

class _FakeReq:
    """Clean request double: avoids MagicMock auto-creating app.state.llm_provider.
    Timeout intentionally unset so generate_draft falls back to settings.CAPA_DRAFT_LLM_TIMEOUT."""
    class app:
        class state:
            pass


class _PC:
    model = "test-model"


@pytest.fixture(autouse=True)
def clear_state(monkeypatch):
    """Reset global state before every test"""
    _draft_cache.clear()
    _rate_limit.clear()
    _in_flight.clear()
    # fixed timeout, avoids environment differences
    monkeypatch.setattr(settings, "CAPA_DRAFT_LLM_TIMEOUT", 15)
    # These unit doubles represent legacy reports without formal D5 items.
    # Actual database tests below still execute the real material query.
    from app.services import capa_d5_measures
    formal_ids = capa_d5_measures._formal_ids
    async def _legacy_formal_ids(db_arg, report_id):
        if isinstance(db_arg, MagicMock):
            return []
        return await formal_ids(db_arg, report_id)
    monkeypatch.setattr(capa_d5_measures, '_formal_ids', _legacy_formal_ids)
    # Default provider_adapter stubs so MagicMock db tests don't crash on build_client.
    async def _default_client(db_arg):
        return _PC()
    monkeypatch.setattr(provider_adapter, "build_client", _default_client)
    async def _default_complete(pc, prompt, schema):
        raise RuntimeError("unexpected complete_json call")
    monkeypatch.setattr(provider_adapter, "complete_json", _default_complete)


class TestGenerateDraftSuccess:
    """Issue 17: full assertions on the success path"""

    @pytest.mark.asyncio
    async def test_draft_success(self, monkeypatch):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        async def _complete_json(pc, prompt, schema):
            return {
                "structured_data": {
                    "problem_statement": "Statement", "affected_product": "DC-DC-100",
                    "defect_description": "Description", "occurrence_context": "Context", "impact_scope": "Scope",
                }
            }

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _complete_json)

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        resp = await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())

        # Validate the actual generated payload against the API response contract.
        assert DraftResponse.model_validate(resp).step == "d2"
        assert "request_id" in resp
        assert resp["content"].startswith("Problem statement")
        assert resp["structured_data"]["problem_statement"] == "Statement"

    @pytest.mark.asyncio
    async def test_paragraph_format(self, monkeypatch):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        async def _complete_json(pc, prompt, schema):
            return {"content": "This is a description"}

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _complete_json)

        req = DraftRequest(format="paragraph", request_id=str(uuid.uuid4()))
        resp = await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())

        assert resp["content"] == "This is a description"
        assert resp["structured_data"] is None
        assert resp["step"] == "d2"

    @pytest.mark.asyncio
    async def test_cache_hit(self, monkeypatch):
        """Issue 18: identical parameters must hit the cache"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        call_count = 0
        async def _complete_json(pc, prompt, schema):
            nonlocal call_count
            call_count += 1
            return {
                "structured_data": {"problem_statement": "Cache test", "affected_product": "A", "defect_description": "B", "occurrence_context": "C", "impact_scope": "D"}
            }

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _complete_json)

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        resp1 = await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        resp2 = await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())

        assert resp1["content"] == resp2["content"]
        assert call_count == 1


class TestGenerateDraftValidation:
    """Issue 15: precondition checks"""

    @pytest.mark.asyncio
    async def test_invalid_request_id(self):
        """request_id non-standard UUID -> 400, audit still written"""
        req = DraftRequest(format="structured", request_id="not-a-uuid")
        audit_session = MagicMock()
        audit_session.commit = AsyncMock()
        audit_session.rollback = AsyncMock()
        audit_session.add = MagicMock()
        audit_cm = MagicMock()
        audit_cm.__aenter__ = AsyncMock(return_value=audit_session)
        audit_cm.__aexit__ = AsyncMock(return_value=False)
        user = MagicMock()
        user.user_id = uuid.uuid4()
        with patch("app.services.capa_draft_service.get_tenant_aware_session", return_value=audit_cm):
            with pytest.raises(HTTPException) as exc:
                await generate_draft(MagicMock(), uuid.uuid4(), "d2", req, user, _FakeReq())
        assert exc.value.status_code == 400
        assert "request_id" in exc.value.detail
        assert audit_session.commit.called  # audit written even on 400

    @pytest.mark.asyncio
    async def test_non_v4_request_id(self):
        """request_id is a UUID but not v4 -> 400, audit still written"""
        req = DraftRequest(format="structured", request_id="192a2fa8-6082-11f1-84b8-12fd368e6bd2")
        audit_session = MagicMock()
        audit_session.commit = AsyncMock()
        audit_session.rollback = AsyncMock()
        audit_session.add = MagicMock()
        audit_cm = MagicMock()
        audit_cm.__aenter__ = AsyncMock(return_value=audit_session)
        audit_cm.__aexit__ = AsyncMock(return_value=False)
        user = MagicMock()
        user.user_id = uuid.uuid4()
        with patch("app.services.capa_draft_service.get_tenant_aware_session", return_value=audit_cm):
            with pytest.raises(HTTPException) as exc:
                await generate_draft(MagicMock(), uuid.uuid4(), "d2", req, user, _FakeReq())
        assert exc.value.status_code == 400
        assert "request_id" in exc.value.detail
        assert audit_session.commit.called  # audit written even on 400

    @pytest.mark.asyncio
    async def test_unsupported_step(self):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d9", req, user, _FakeReq())
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_archived_status(self):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "ARCHIVED"
        capa.title = "Archived report"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_insufficient_data(self):
        """Issue 15: insufficient fields -> 409 (not 422)"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Short"  # shorter than _FIELD_MIN_LENGTH["title"]=6
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_status_mismatch_d3(self):
        """D3 step but status is not D3_INTERIM → 409"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"  # only allows d2
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = "Existing description"
        capa.d3_interim = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d3", req, user, _FakeReq())
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_backward_step_blocked(self):
        """D8_CLOSURE requesting d2 in this state -> 409 (no drafting backwards)"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D8_CLOSURE"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = "Existing description"

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_d1_team_status_blocked(self):
        """D1_TEAM requesting d2 in this state -> 409 (D1 has no draftable step)"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D1_TEAM"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_closed_status_blocked(self):
        """CLOSED requesting d8 in this state -> 409 (closed, no draftable step)"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "CLOSED"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = "Description"

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d8", req, user, _FakeReq())
        assert exc.value.status_code == 409


class TestRateLimitAndErrors:
    """Issue 16: rate limiting and error paths"""

    @pytest.mark.asyncio
    async def test_rate_limit(self, monkeypatch):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))

        # call 11 times in a row (limit is 10 per minute)
        for i in range(RATE_LIMIT_PER_MIN):
            _rate_limit.setdefault(str(user.user_id), []).append(time.time())

        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 429

    @pytest.mark.asyncio
    async def test_llm_timeout(self, monkeypatch):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        async def _slow_complete(pc, prompt, schema):
            await asyncio.sleep(2)
            return {}

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _slow_complete)

        monkeypatch.setattr(settings, "CAPA_DRAFT_LLM_TIMEOUT", 0.1)

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 504

    @pytest.mark.asyncio
    async def test_llm_invalid_json(self, monkeypatch):
        """Issue 14: LLM returns invalid JSON -> 422 (not 503)"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        async def _bad_complete(pc, prompt, schema):
            raise Exception("JSON decode error")

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _bad_complete)

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 422


class TestBuildPrompt:
    """Issue 6/21: Prompt building and truncation strategy"""

    def test_prompt_truncation(self):
        """Overlong fields must be truncated, system instructions kept"""
        capa = MagicMock()
        capa.title = "A" * 5000
        capa.document_no = "8D-2026-001"
        capa.d2_description = "B" * 5000
        capa.d3_interim = ""
        capa.d4_root_cause = ""
        capa.d5_correction = ""
        capa.d6_verification = ""
        capa.d7_prevention = ""
        capa.d8_closure = ""
        capa.product_line_code = "DC-DC-100"
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        prompt = _build_prompt(capa, "d2", "structured", None)
        assert len(prompt) <= MAX_PROMPT_CHARS
        assert "[User data ends]" in prompt
        assert "...(truncated)" in prompt or len(prompt) < 5000

    def test_prompt_fixed_section_too_long(self):
        """Issue 6: fixed part exceeding the limit must raise a configuration error"""
        import app.services.capa_draft_service as svc
        orig_max = svc.MAX_PROMPT_CHARS
        try:
            svc.MAX_PROMPT_CHARS = 100  # tiny value so the fixed part necessarily exceeds it
            capa = MagicMock()
            capa.title = "Test"
            capa.document_no = "8D-2026-001"
            capa.d2_description = ""
            capa.d3_interim = ""
            capa.d4_root_cause = ""
            capa.d5_correction = ""
            capa.d6_verification = ""
            capa.d7_prevention = ""
            capa.d8_closure = ""
            capa.product_line_code = "DC-DC-100"
            capa.fmea_ref_id = None
            capa.fmea_node_id = None
            with pytest.raises(ValueError) as exc:
                _build_prompt(capa, "d2", "structured", None)
            assert "Fixed prompt part" in str(exc.value)
        finally:
            svc.MAX_PROMPT_CHARS = orig_max


class TestFMEAContext:
    """Issue 12/21: FMEA context extraction"""

    @pytest.mark.asyncio
    async def test_fmea_context_no_link(self):
        """Without a link a hint text must be returned"""
        capa = MagicMock()
        capa.fmea_ref_id = None
        capa.fmea_node_id = None
        capa.product_line_code = "DC-DC-100"

        db = MagicMock()
        user = MagicMock()
        user.role_definition.bypass_row_level_security = True

        result = await _build_fmea_context(db, capa, user)
        assert result is None


class TestProductLineEnforcement:
    """Issue 20: product line isolation"""

    @pytest.mark.asyncio
    async def test_product_line_access_denied(self, monkeypatch):
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = False

        # mock the inner enforce query db.execute returning nothing (user lacks this product line)
        mock_result = MagicMock()
        mock_result.all.return_value = []  # no permission
        db.execute = AsyncMock(return_value=mock_result)

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        with pytest.raises(HTTPException) as exc:
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_product_line_access_allowed(self, monkeypatch):
        """With permission the product line check must pass"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = False

        # mock the inner enforce query returning the user's permitted product lines
        mock_result = MagicMock()
        mock_result.all.return_value = [("DC-DC-100",)]
        db.execute = AsyncMock(return_value=mock_result)

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        async def _complete_json(pc, prompt, schema):
            return {
                "structured_data": {
                    "problem_statement": "Problem description",
                    "affected_product": "ProductA",
                    "defect_description": "Defect",
                    "occurrence_context": "Context",
                    "impact_scope": "Scope",
                }
            }

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _complete_json)

        req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
        resp = await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
        assert resp["step"] == "d2"

    @pytest.mark.asyncio
    async def test_inflight_deduplication(self, monkeypatch):
        """Issue 19: concurrent identical requests call the LLM only once LLM"""
        from app.services import capa_draft_service

        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        call_count = 0
        async def _slow_complete(pc, prompt, schema):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.1)
            return {
                "structured_data": {
                    "problem_statement": "Test", "affected_product": "DC-DC-100",
                    "defect_description": "Description", "occurrence_context": "Context", "impact_scope": "Scope",
                }
            }

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _slow_complete)

        async def mock_enforce(*a, **k):
            pass
        monkeypatch.setattr(capa_draft_service, "enforce_product_line_access", mock_enforce)

        request_id = str(uuid.uuid4())
        req = DraftRequest(format="structured", request_id=request_id)

        task1 = asyncio.create_task(generate_draft(db, capa.report_id, "d2", req, user, _FakeReq()))
        task2 = asyncio.create_task(generate_draft(db, capa.report_id, "d2", req, user, _FakeReq()))

        result1, result2 = await asyncio.gather(task1, task2)
        assert result1["content"] == result2["content"]
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_audit_log(self, monkeypatch):
        """Issue 22: success/failure both write audit logs (separate session)"""
        capa = MagicMock()
        capa.report_id = uuid.uuid4()
        capa.status = "D2_DESCRIPTION"
        capa.title = "Test report title"
        capa.document_no = "8D-2026-001"
        capa.product_line_code = "DC-DC-100"
        capa.d2_description = ""
        capa.fmea_ref_id = None
        capa.fmea_node_id = None

        db = MagicMock()
        db.get = AsyncMock(return_value=capa)
        db.commit = AsyncMock()
        db.rollback = AsyncMock()

        user = MagicMock()
        user.user_id = uuid.uuid4()
        user.role_definition.bypass_row_level_security = True

        class _PC:
            model = "test-model"

        async def _build_client(db_arg):
            return _PC()

        async def _complete_json(pc, prompt, schema):
            return {
                "structured_data": {
                    "problem_statement": "Audit test", "affected_product": "A",
                    "defect_description": "B", "occurrence_context": "C", "impact_scope": "D",
                }
            }

        monkeypatch.setattr(provider_adapter, "build_client", _build_client)
        monkeypatch.setattr(provider_adapter, "complete_json", _complete_json)

        # Mock get_tenant_aware_session for audit log isolation
        audit_session = MagicMock()
        audit_session.commit = AsyncMock()
        audit_session.rollback = AsyncMock()
        audit_session.add = MagicMock()
        audit_cm = MagicMock()
        audit_cm.__aenter__ = AsyncMock(return_value=audit_session)
        audit_cm.__aexit__ = AsyncMock(return_value=False)
        with patch("app.services.capa_draft_service.get_tenant_aware_session", return_value=audit_cm):
            req = DraftRequest(format="structured", request_id=str(uuid.uuid4()))
            await generate_draft(db, capa.report_id, "d2", req, user, _FakeReq())
            assert audit_session.commit.called


# ---------- P1-D provider migration tests ----------

@pytest.mark.asyncio
async def test_draft_uses_complete_json_and_no_write_audit_raw(
    db, default_factory, admin_user, monkeypatch
):
    """generate_draft calls provider_adapter.complete_json (not llm_provider.complete);
    does NOT introduce write_audit_raw (keeps existing AI_DRAFT AuditLog audit)."""
    async def _ok_client(db_arg):
        return _PC()
    async def _ok_complete(pc, prompt, schema):
        # paragraph format validates against ParagraphLLMOutput(content: str)
        return {"content": "AI draft body"}
    monkeypatch.setattr(provider_adapter, "build_client", _ok_client)
    monkeypatch.setattr(provider_adapter, "complete_json", _ok_complete)

    # Spy: write_audit_raw must NOT be called
    from app.services.agent import audit as audit_mod
    raw_calls = []
    async def _spy_raw(*a, **k):
        raw_calls.append(True)
        raise AssertionError("write_audit_raw must not be introduced in CAPA draft")
    monkeypatch.setattr(audit_mod, "write_audit_raw", _spy_raw)

    from app.services.capa_draft_service import generate_draft
    from app.schemas.capa_draft import DraftRequest
    from app.models.capa import CAPAEightD
    # CAPAEightD: document_no (not doc_no) is the field; title is nullable=False.
    capa = CAPAEightD(report_id=uuid.uuid4(), document_no="8D-2026-902", title="Test title long enough",
                      factory_id=default_factory.id, product_line_code="DC-DC-100",
                      status="D2_DESCRIPTION")
    db.add(capa); await db.commit()

    # paragraph format -> no structured schema validation; request_id is parsed as
    # UUID internally, so pass a valid UUID4 string (not "r1").
    req = DraftRequest(format="paragraph", request_id=str(uuid.uuid4()))
    # build a fake Request with app.state carrying timeout
    class _Req:
        class app:
            class state:
                capa_draft_llm_timeout = 30
    result = await generate_draft(db, capa.report_id, "d2", req, admin_user, _Req())
    assert raw_calls == []  # no write_audit_raw introduced
    assert result is not None


@pytest.mark.asyncio
async def test_draft_503_when_pc_none_no_attribute_error(
    db, default_factory, admin_user, monkeypatch
):
    async def _raise(db_arg):
        raise provider_adapter.ProviderNotConfiguredError("no cfg")
    monkeypatch.setattr(provider_adapter, "build_client", _raise)
    from app.services.capa_draft_service import generate_draft
    from app.schemas.capa_draft import DraftRequest
    from app.models.capa import CAPAEightD
    capa = CAPAEightD(report_id=uuid.uuid4(), document_no="8D-2026-903", title="Test title long enough",
                      factory_id=default_factory.id, product_line_code="DC-DC-100",
                      status="D2_DESCRIPTION")
    db.add(capa); await db.commit()
    req = DraftRequest(format="paragraph", request_id=str(uuid.uuid4()))
    class _Req:
        class app:
            class state:
                capa_draft_llm_timeout = 30
    with pytest.raises(HTTPException) as ei:
        await generate_draft(db, capa.report_id, "d2", req, admin_user, _Req())
    assert ei.value.status_code == 503
