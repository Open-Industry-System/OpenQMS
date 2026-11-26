"""Tests of the EmbeddingProvider factory and vector dimension resolution (pure logic)."""
import pytest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.embedding_provider import create_embedding_provider, OllamaEmbeddingProvider
from app.utils.vector import parse_vector_dimensions


class TestCreateEmbeddingProvider:
    """Tests of the factory function."""

    @patch("app.services.embedding_provider.app_settings")
    def test_returns_none_when_no_provider(self, mock_settings):
        """No configured provider returns None."""
        mock_settings.EMBEDDING_PROVIDER = ""
        mock_settings.LLM_PROVIDER = ""
        mock_settings.E2E_MODE = False
        assert create_embedding_provider() is None

    @patch("app.services.embedding_provider.app_settings")
    def test_returns_ollama_provider(self, mock_settings):
        """Configured ollama returns OllamaEmbeddingProvider."""
        mock_settings.EMBEDDING_PROVIDER = "ollama"
        mock_settings.EMBEDDING_MODEL = ""
        mock_settings.EMBEDDING_BASE_URL = "http://localhost:11434"
        mock_settings.E2E_MODE = False
        provider = create_embedding_provider()
        assert isinstance(provider, OllamaEmbeddingProvider)
        assert provider.dimensions == 768  # nomic-embed-text default

    @patch("app.services.embedding_provider.app_settings")
    def test_returns_none_for_unsupported_provider(self, mock_settings):
        """Unsupported provider returns None."""
        mock_settings.EMBEDDING_PROVIDER = "unsupported"
        mock_settings.LLM_API_KEY = ""
        mock_settings.E2E_MODE = False
        assert create_embedding_provider() is None

    @patch("app.services.embedding_provider.app_settings")
    def test_e2e_mode_uses_hash_provider_matching_table_dims(self, mock_settings):
        """E2E_MODE + no explicit embedding provider → HashEmbeddingProvider @ table dims.

        Regression US-E2E-01.8: empty embedding_provider fell back to ollama/nomic
        (768d) while document_embeddings is 1536d → worker dimension mismatch /
        never ready. E2E uses a deterministic in-process provider so outbox can
        complete without external models.
        """
        from app.services.embedding_provider import HashEmbeddingProvider

        mock_settings.EMBEDDING_PROVIDER = ""
        mock_settings.embedding_provider = ""
        mock_settings.LLM_PROVIDER = "ollama"  # would otherwise win and pick nomic 768
        mock_settings.llm_provider = "ollama"
        mock_settings.E2E_MODE = True
        mock_settings.EMBEDDING_DIMENSIONS = 1536
        mock_settings.embedding_dimensions = 1536
        provider = create_embedding_provider()
        assert isinstance(provider, HashEmbeddingProvider)
        assert provider.dimensions == 1536

    @patch("app.services.embedding_provider.app_settings")
    def test_explicit_hash_provider(self, mock_settings):
        from app.services.embedding_provider import HashEmbeddingProvider

        mock_settings.EMBEDDING_PROVIDER = "hash"
        mock_settings.embedding_provider = "hash"
        mock_settings.EMBEDDING_DIMENSIONS = 1536
        mock_settings.embedding_dimensions = 1536
        mock_settings.E2E_MODE = False
        provider = create_embedding_provider()
        assert isinstance(provider, HashEmbeddingProvider)
        assert provider.dimensions == 1536


class TestHashEmbeddingProvider:
    @pytest.mark.asyncio
    async def test_deterministic_and_correct_dim(self):
        from app.services.embedding_provider import HashEmbeddingProvider

        p = HashEmbeddingProvider(dimensions=16)
        a = await p.embed(["hello"])
        b = await p.embed(["hello"])
        c = await p.embed(["world"])
        assert a == b
        assert a != c
        assert len(a[0]) == 16
        # L2-normalized-ish: not all zeros
        assert any(v != 0.0 for v in a[0])


class TestOllamaDimensions:
    """Ollama dimension mapping."""

    def test_nomic_embed_text_dimensions(self):
        """nomic-embed-text defaults to 768 dimensions."""
        provider = OllamaEmbeddingProvider(model="nomic-embed-text")
        assert provider.dimensions == 768

    def test_bge_m3_dimensions(self):
        """bge-m3 defaults to 1024 dimensions."""
        provider = OllamaEmbeddingProvider(model="bge-m3")
        assert provider.dimensions == 1024

    def test_unknown_model_defaults_to_768(self):
        """Unknown models default to 768 dimensions."""
        provider = OllamaEmbeddingProvider(model="unknown-model")
        assert provider.dimensions == 768


class TestOllamaDimensionsFromConfig:
    """Ollama dimensions come from the model's fixed output, not EMBEDDING_DIMENSIONS.

    regression / symmetric with the OpenAI dimension test: OpenAI's /v1/embeddings supports the dimensions
    parameter, so the configured value is the real value; Ollama's /api/embeddings has no such parameter and the model output dimension
    is fixed; the configured value only warns on mismatch (the model dimension still wins after the warning, so the storage layer
    is never told a dimension the model never produces).
    """

    def test_config_matches_model_known_dim(self, caplog):
        """When the configured dimension matches the model's known dimension, return it without warning."""
        with caplog.at_level("WARNING", logger="app.services.embedding_provider"):
            provider = OllamaEmbeddingProvider(model="nomic-embed-text", dimensions=768)
        assert provider.dimensions == 768
        assert not [r for r in caplog.records if "model-fixed" in r.message]

    def test_config_disagrees_with_model_is_ignored_and_warned(self):
        """When the configured dimension mismatches the model: the model dimension wins (model-fixed) and a warning is logged."""
        from unittest.mock import patch

        with patch("app.services.embedding_provider.logger.warning") as warn:
            provider = OllamaEmbeddingProvider(model="nomic-embed-text", dimensions=1024)
        # the model always outputs 768, the configured 1024 is ignored -- otherwise storage columns/vectors would mismatch
        assert provider.dimensions == 768
        assert warn.called, "expected warning when config dims disagree with model"
        # logger.warning is called with a format string; join args for the match.
        rendered = " ".join(str(a) for call in warn.call_args_list for a in call.args)
        assert "model-fixed" in rendered, rendered

    def test_factory_passes_dimensions_to_ollama(self):
        """The factory must pass EMBEDDING_DIMENSIONS to OllamaEmbeddingProvider."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="ollama",
            EMBEDDING_MODEL="nomic-embed-text",
            EMBEDDING_BASE_URL="http://localhost:11434",
            EMBEDDING_DIMENSIONS=1024,
        )
        provider = create_embedding_provider(cfg)
        assert isinstance(provider, OllamaEmbeddingProvider)
        # configured 1024 mismatches nomic's 768 -> the model dimension wins
        assert provider.dimensions == 768

    def test_factory_defaults_to_model_known_dim_without_config(self):
        """Without EMBEDDING_DIMENSIONS the model's known dimension is used."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="ollama",
            EMBEDDING_MODEL="bge-m3",
            EMBEDDING_BASE_URL="http://localhost:11434",
        )
        provider = create_embedding_provider(cfg)
        assert isinstance(provider, OllamaEmbeddingProvider)
        assert provider.dimensions == 1024


class TestParseVectorDimensions:
    """Tests of the dimension parameter parsing in the migration (same parse_vector_dimensions function as the migration)."""

    def test_valid_dimensions(self):
        """Valid dimensions pass validation."""
        assert parse_vector_dimensions("768") == 768
        assert parse_vector_dimensions("1024") == 1024
        assert parse_vector_dimensions("1536") == 1536

    def test_none_returns_default(self):
        """None returns the default."""
        assert parse_vector_dimensions(None) == 1536
        assert parse_vector_dimensions(None, default=768) == 768

    def test_empty_string_returns_default(self):
        """An empty string returns the default."""
        assert parse_vector_dimensions("") == 1536
        assert parse_vector_dimensions("  ") == 1536

    def test_invalid_string_raises(self):
        """Invalid strings raise right away, no silent fallback."""
        with pytest.raises(ValueError, match="Must be an integer"):
            parse_vector_dimensions("768x")
        with pytest.raises(ValueError, match="Must be an integer"):
            parse_vector_dimensions("abc")

    def test_out_of_range_raises(self):
        """Out of range raises right away."""
        with pytest.raises(ValueError, match="Must be 1-2000"):
            parse_vector_dimensions("0")
        with pytest.raises(ValueError, match="Must be 1-2000"):
            parse_vector_dimensions("-1")
        with pytest.raises(ValueError, match="Must be 1-2000"):
            parse_vector_dimensions("2001")


class TestEmbeddingBaseUrlAndApiKey:
    """openai embedding provider must use the custom base_url and support a separate EMBEDDING_API_KEY.

    Regression: OpenAIEmbeddingProvider used to ignore base_url (always api.openai.com) and only read
    LLM_API_KEY, so embeddings could not use a key/endpoint different from the LLM.
    """

    def test_wires_embedding_base_url_to_openai_client(self):
        """The configured EMBEDDING_BASE_URL must reach the OpenAI embedding client."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="openai",
            EMBEDDING_API_KEY="sk-test",
            EMBEDDING_MODEL="text-embedding-3-small",
            EMBEDDING_BASE_URL="https://api.deepseek.com",
            LLM_PROVIDER="",
            LLM_API_KEY="",
            LLM_BASE_URL="",
        )
        provider = create_embedding_provider(cfg)
        assert provider is not None, "expected an OpenAIEmbeddingProvider, got None"
        assert "deepseek" in str(provider._client.base_url), (
            f"EMBEDDING_BASE_URL not wired: {provider._client.base_url}"
        )

    def test_uses_embedding_api_key_when_set(self):
        """A set EMBEDDING_API_KEY wins over LLM_API_KEY."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="openai",
            EMBEDDING_API_KEY="sk-emb",
            EMBEDDING_MODEL="text-embedding-3-small",
            EMBEDDING_BASE_URL="",
            LLM_PROVIDER="openai",
            LLM_API_KEY="sk-llm",
            LLM_BASE_URL="",
        )
        provider = create_embedding_provider(cfg)
        assert provider is not None
        assert provider._client.api_key == "sk-emb", (
            f"expected EMBEDDING_API_KEY to win, got {provider._client.api_key}"
        )

    def test_falls_back_to_llm_api_key(self):
        """Without EMBEDDING_API_KEY fall back to LLM_API_KEY (follows the LLM)."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="openai",
            EMBEDDING_API_KEY="",
            EMBEDDING_MODEL="text-embedding-3-small",
            EMBEDDING_BASE_URL="",
            LLM_PROVIDER="openai",
            LLM_API_KEY="sk-llm",
            LLM_BASE_URL="",
        )
        provider = create_embedding_provider(cfg)
        assert provider is not None
        assert provider._client.api_key == "sk-llm"

    def test_openai_defaults_to_openai_without_base_url(self):
        """base_url With both base_urls empty it still points at the official api.openai.com."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="openai",
            EMBEDDING_API_KEY="sk-test",
            EMBEDDING_MODEL="text-embedding-3-small",
            EMBEDDING_BASE_URL="",
            LLM_PROVIDER="",
            LLM_API_KEY="",
            LLM_BASE_URL="",
        )
        provider = create_embedding_provider(cfg)
        assert provider is not None
        assert "openai.com" in str(provider._client.base_url)

    def test_openai_dimensions_read_from_config(self):
        """OpenAIEmbeddingProvider dimensions must come from EMBEDDING_DIMENSIONS, not a hard-coded 1536."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="openai",
            EMBEDDING_API_KEY="sk-test",
            EMBEDDING_MODEL="text-embedding-3-small",
            EMBEDDING_BASE_URL="",
            EMBEDDING_DIMENSIONS=768,
            LLM_PROVIDER="",
            LLM_API_KEY="",
            LLM_BASE_URL="",
        )
        provider = create_embedding_provider(cfg)
        assert provider is not None
        assert provider.dimensions == 768, (
            f"expected dimensions=768 from config, got {provider.dimensions}"
        )

    def test_openai_dimensions_defaults_to_1536(self):
        """Without EMBEDDING_DIMENSIONS the default is 1536."""
        cfg = SimpleNamespace(
            EMBEDDING_PROVIDER="openai",
            EMBEDDING_API_KEY="sk-test",
            EMBEDDING_MODEL="text-embedding-3-small",
            EMBEDDING_BASE_URL="",
            EMBEDDING_DIMENSIONS=0,
            LLM_PROVIDER="",
            LLM_API_KEY="",
            LLM_BASE_URL="",
        )
        provider = create_embedding_provider(cfg)
        assert provider is not None
        assert provider.dimensions == 1536
