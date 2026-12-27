"""Runtime AI configuration service.

Reads/writes AI provider settings from the `system_settings` table. Falls back to
environment variables when no database value exists. After an update it recreates
the global LLM and embedding provider instances so changes take effect immediately.
"""

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.tenant_transaction import require_single_tenant_global_feature
from app.models.audit import AuditLog
from app.models.system_setting import SystemSetting
from app.schemas.ai_config import AIConfigOut, AIConfigUpdate
from app.services.ai_credentials import SECRET_FIELDS, seal, unseal
from app.services.connector_security import canonical_origin
from app.services.ai_egress import approved_origin

logger = logging.getLogger(__name__)

# Keys persisted in system_settings. Order is irrelevant but kept explicit.
AI_CONFIG_KEYS = [
    "llm_provider",
    "llm_api_key",
    "llm_model",
    "llm_base_url",
    "llm_timeout",
    "capa_draft_llm_timeout",
    "report_llm_timeout",
    "embedding_provider",
    "embedding_api_key",
    "embedding_model",
    "embedding_base_url",
    "embedding_dimensions",
    "search_vector_weight",
    "search_fulltext_weight",
]

# Sentinel used in GET responses to mask a stored API key.
MASKED_VALUE = "********"


def _coerce(key: str, raw: str | None) -> Any:
    """Convert a stored string value back to the correct Python type."""
    if raw is None:
        return None
    if key in {
        "llm_timeout",
        "capa_draft_llm_timeout",
        "report_llm_timeout",
        "embedding_dimensions",
    }:
        try:
            return int(raw)
        except ValueError:
            return None
    if key in {"search_vector_weight", "search_fulltext_weight"}:
        try:
            return float(raw)
        except ValueError:
            return None
    return raw


def _env_default(key: str) -> Any:
    """Return the current env-backed default for a config key."""
    return getattr(settings, key.upper(), "")


# The trusted relay owns both endpoints and their credentials as one unit.
_RELAY_FIELDS = {*SECRET_FIELDS, "llm_provider", "embedding_provider", "llm_base_url", "embedding_base_url"}


def _effective(rows: dict, *, reveal: bool = False) -> AIConfigOut:
    values = {}
    for key in AI_CONFIG_KEYS:
        stored = None if settings.AI_RELAY_ONLY and key in _RELAY_FIELDS else rows.get(key)
        value = _coerce(key, stored)
        if value in (None, ""):
            value = _env_default(key)
        if key in SECRET_FIELDS and value:
            if not reveal:
                value = MASKED_VALUE
            elif stored:
                value = unseal(key, stored)
        values[key] = value
    return AIConfigOut(**values, relay_only=settings.AI_RELAY_ONLY)


async def _load_config(db: AsyncSession, *, reveal: bool) -> AIConfigOut:
    result = await db.execute(select(SystemSetting).where(SystemSetting.key.in_(AI_CONFIG_KEYS)))
    rows = {row.key: row.value for row in result.scalars().all()}
    config = _effective(rows, reveal=reveal)
    # Never submit the legacy implicit Ollama endpoint through the UI.
    # Stored endpoints remain visible for remediation. Do not change which
    # hidden key or SDK fallback is selected by the internal provider factory.
    if (not reveal and not config.relay_only and not rows.get("embedding_base_url")
            and config.embedding_base_url == "http://ollama:11434"):
        config.embedding_base_url = ""
    return config


async def get_ai_config(db: AsyncSession) -> AIConfigOut:
    """The public read path never decrypts a stored credential."""
    return await _load_config(db, reveal=False)


async def get_raw_ai_config(db: AsyncSession) -> AIConfigOut:
    """Only for the provider factories and the internal agent adapter."""
    return await _load_config(db, reveal=True)


async def update_ai_config(
    db: AsyncSession,
    update: AIConfigUpdate,
    user_id: Any,
    app_state: Any,
) -> AIConfigOut:
    """Persist updated AI config and recreate providers."""
    require_single_tenant_global_feature("global AI configuration")
    # Read current DB values so we can keep the existing API key if masked.
    result = await db.execute(select(SystemSetting).where(SystemSetting.key.in_(AI_CONFIG_KEYS)))
    existing = {row.key: row for row in result.scalars().all()}

    # API keys are security-sensitive: never persist the raw key value to the
    # AuditLog. For these keys we only record whether the value changed.
    changed_fields: dict[str, Any] = {}

    payload = update.model_dump(include=set(AI_CONFIG_KEYS))
    # Match the provider factories' URL/provider/key fallback rules before any
    # write. An empty DB value falls back to env; masked keys retain DB/env.
    current = _effective({key: row.value for key, row in existing.items()}).model_dump()
    if settings.AI_RELAY_ONLY:
        for key in _RELAY_FIELDS:
            if payload[key] not in ("", current[key]):
                raise ValueError("AI provider addresses and credentials are managed by the relay")
            payload[key] = current[key]
    proposed = {}
    for key, value in payload.items():
        if key in SECRET_FIELDS and value == MASKED_VALUE:
            proposed[key] = current[key]
        else:
            proposed[key] = value if value not in (None, "") else _env_default(key)

    def destinations(values):
        raw_llm_provider = values["llm_provider"]
        # The agent adapter lowercases provider names and also supports SDK
        # aliases. Both it and the global factories delegate missing URLs to
        # the SDK, whose environment override precedes its hardcoded default.
        llm_provider = raw_llm_provider.lower()
        if llm_provider in ("claude", "anthropic"):
            llm_provider = "anthropic"
            llm_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        else:
            if llm_provider in ("openai", "deepseek", "ark"):
                llm_provider = "openai"
            llm_url = values["llm_base_url"] or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        # Embedding factory strips both explicit and fallback provider names;
        # unlike the agent adapter, it does not lowercase them. E2E's implicit
        # hash provider never consumes a key, even if LLM_PROVIDER is OpenAI.
        explicit_emb_provider = values["embedding_provider"].strip()
        emb_provider = explicit_emb_provider or raw_llm_provider.strip()
        if explicit_emb_provider in ("hash", "e2e", "deterministic") or (
            settings.E2E_MODE and not explicit_emb_provider
        ):
            emb_provider = "hash"
        emb_url = values["embedding_base_url"] or values["llm_base_url"] or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        return {
            "llm": (llm_provider, canonical_origin(llm_url)
                    if llm_provider in ("openai", "anthropic") else None),
            "embedding": (emb_provider, canonical_origin(emb_url)
                          if emb_provider == "openai" else None),
        }

    try:
        old_destinations, new_destinations = destinations(current), destinations(proposed)
    except ValueError:
        raise ValueError("Invalid AI provider URL") from None
    current_key_sources = {
        key: (key, "db" if key in existing and existing[key].value else "env")
        for key in SECRET_FIELDS
    }
    proposed_key_sources = {
        key: current_key_sources[key] if payload[key] == MASKED_VALUE
        else (key, "env" if payload[key] in (None, "") else "request")
        for key in SECRET_FIELDS
    }

    def effective_key(values, prefix):
        key = prefix + "_api_key"
        if prefix == "embedding" and not values[key]:
            return "llm_api_key"
        return key

    key_consumers = {"llm": ("openai", "anthropic"), "embedding": ("openai",)}
    old_bindings = {
        (current_key_sources[effective_key(current, prefix)], old_destinations[prefix])
        for prefix in ("llm", "embedding")
        if current[effective_key(current, prefix)]
        and old_destinations[prefix][0] in key_consumers[prefix]
    }
    for prefix in ("llm", "embedding"):
        old_destination, new_destination = old_destinations[prefix], new_destinations[prefix]
        secret_key = effective_key(proposed, prefix)
        # A stable URL can still select a different hidden credential: clearing
        # an embedding key may enable LLM-key or environment-key fallback.
        # Only reuse a hidden credential at a destination it already served.
        hidden_binding = (proposed_key_sources[secret_key], new_destination)
        if (proposed[secret_key] and new_destination[0] in key_consumers[prefix]
                and payload[secret_key] in (None, "", MASKED_VALUE)
                and ((old_destination != new_destination and old_destination[0] in key_consumers[prefix])
                     or hidden_binding not in old_bindings)):
            raise ValueError("Changing an AI provider origin or credential source requires explicit API key re-entry")
    if not settings.AI_RELAY_ONLY:
        for field in ("llm_base_url", "embedding_base_url"):
            if payload[field]:
                approved_origin(payload[field])

    # Check every retained credential and protect both new values before any
    # mutation. Missing or corrupt keys must never enable provider fallback.
    if not settings.AI_RELAY_ONLY:
        for key in SECRET_FIELDS:
            if payload[key] == MASKED_VALUE:
                if key in existing and existing[key].value:
                    unseal(key, existing[key].value)
            elif payload[key]:
                payload[key] = seal(key, payload[key])

    for key in AI_CONFIG_KEYS:
        if settings.AI_RELAY_ONLY and key in _RELAY_FIELDS:
            continue
        value = payload.get(key)

        # Keep existing API key when UI sends the masked sentinel.
        if key in SECRET_FIELDS and value == MASKED_VALUE:
            continue

        str_value = "" if value is None else str(value)
        row = existing.get(key)
        old_value = row.value if row is not None else None
        if row is None:
            row = SystemSetting(
                key=key,
                value=str_value,
                description=f"AI / LLM configuration: {key}",
            )
            db.add(row)
        else:
            row.value = str_value
        row.updated_by = user_id

        # Record what changed (masked for secrets). A row is "changed" when its
        # stored value differs from the new value, or when newly created.
        if key in SECRET_FIELDS:
            if row.value != old_value:
                changed_fields[key] = "<changed>"
            else:
                changed_fields[key] = "<unchanged>"
        elif str_value != old_value:
            changed_fields[key] = {"old": old_value, "new": str_value}

    # AuditLog: every CRUD writes one. record_id is a stable zero UUID because
    # system_settings is a key-value table with no single owning row.
    db.add(AuditLog(
        table_name="system_settings",
        record_id=uuid.UUID(int=0),
        action="UPDATE",
        changed_fields=changed_fields,
        operated_by=user_id,
    ))

    await db.commit()

    # Re-hydrate providers with the merged configuration.
    await _rebuild_providers(db, app_state)

    return await get_ai_config(db)


def _build_snapshot(values: dict[str, Any]) -> Any:
    """Build a mutable settings-like namespace from lowercase config keys.

    A plain SimpleNamespace is used instead of deepcopy(settings) because
    pydantic BaseSettings instances do not reliably accept runtime attribute
    assignment, which silently left provider fields empty.
    """
    base = settings.model_dump(exclude={"AI_CONFIG_ENCRYPTION_KEY"})
    snapshot = SimpleNamespace(**base)
    for key, value in values.items():
        setattr(snapshot, key.upper(), value)
    return snapshot


async def _rebuild_providers(db: AsyncSession, app_state: Any) -> None:
    """Recreate LLM and embedding providers from the latest settings."""
    require_single_tenant_global_feature("global AI provider")
    config = await get_raw_ai_config(db)
    snapshot = _build_snapshot(config.model_dump())

    # Close existing providers gracefully.
    old_llm = getattr(app_state, "llm_provider", None)
    old_emb = getattr(app_state, "embedding_provider", None)
    if old_llm and hasattr(old_llm, "aclose"):
        try:
            await old_llm.aclose()
        except Exception as e:
            logger.warning("Error closing old LLM provider: %s", e)
    if old_emb and hasattr(old_emb, "aclose"):
        try:
            await old_emb.aclose()
        except Exception as e:
            logger.warning("Error closing old embedding provider: %s", e)

    # Recreate.
    from app.services.embedding_provider import create_embedding_provider
    from app.services.llm_provider import create_llm_provider

    try:
        app_state.llm_provider = create_llm_provider(snapshot)
    except Exception as e:
        logger.warning("Failed to recreate LLM provider: %s", e)
        app_state.llm_provider = None

    try:
        app_state.embedding_provider = create_embedding_provider(snapshot)
    except Exception as e:
        logger.warning("Failed to recreate embedding provider: %s", e)
        app_state.embedding_provider = None

    # Keep the persisted timeouts on app.state so the consumers (CAPA draft,
    # management review report, FMEA recommend) use the admin-configured values
    # instead of the env defaults (frozen at startup and ignoring /admin/ai-config
    # changes). Fall back to the env default when the DB value is absent/invalid.
    app_state.llm_timeout = int(getattr(snapshot, "LLM_TIMEOUT", 5) or 5)
    app_state.capa_draft_llm_timeout = int(
        getattr(snapshot, "CAPA_DRAFT_LLM_TIMEOUT", settings.CAPA_DRAFT_LLM_TIMEOUT)
        or settings.CAPA_DRAFT_LLM_TIMEOUT
    )
    app_state.report_llm_timeout = int(
        getattr(snapshot, "REPORT_LLM_TIMEOUT", settings.REPORT_LLM_TIMEOUT)
        or settings.REPORT_LLM_TIMEOUT
    )


@dataclass
class ProviderTestResult:
    ok: bool
    latency_ms: int | None = None
    detail: str | None = None


@dataclass
class AIConfigTestResult:
    llm: ProviderTestResult
    embedding: ProviderTestResult


async def _build_effective_snapshot(
    db: AsyncSession, update: AIConfigUpdate
) -> Any:
    """Resolve non-secret settings; tests use only explicitly entered API keys."""
    result = await db.execute(select(SystemSetting).where(SystemSetting.key.in_(AI_CONFIG_KEYS)))
    rows = {row.key: row.value for row in result.scalars().all()}

    effective: dict[str, Any] = {}
    payload = update.model_dump()
    for key in AI_CONFIG_KEYS:
        submitted = payload.get(key)
        if key in ("llm_api_key", "embedding_api_key"):
            effective[key] = "" if submitted in (None, "", MASKED_VALUE) else submitted
            continue
        if submitted in (None, ""):
            stored = _coerce(key, rows.get(key))
            effective[key] = stored if stored not in (None, "") else _env_default(key)
        else:
            effective[key] = submitted

    return _build_snapshot(effective)


async def test_ai_config(
    db: AsyncSession, update: AIConfigUpdate
) -> AIConfigTestResult:
    """Build temporary providers from the submitted config and probe them.

    Nothing is persisted. Returns per-provider ok/latency/error.
    """
    require_single_tenant_global_feature("global AI provider test")
    from app.services.embedding_provider import create_embedding_provider
    from app.services.llm_provider import create_llm_provider

    if settings.AI_RELAY_ONLY:
        disabled = ProviderTestResult(ok=False, detail="AI provider tests are managed by the relay")
        return AIConfigTestResult(llm=disabled, embedding=disabled)
    try:
        for url in (update.llm_base_url, update.embedding_base_url):
            if url:
                approved_origin(url)
    except ValueError:
        denied = ProviderTestResult(ok=False, detail="模型地址不符合部署方的访问策略")
        return AIConfigTestResult(llm=denied, embedding=denied)
    snapshot = await _build_effective_snapshot(db, update)
    timeout = int(getattr(snapshot, "LLM_TIMEOUT", 5) or 5)

    llm_result = ProviderTestResult(ok=False)
    provider = None
    try:
        provider = create_llm_provider(snapshot)
        if provider is None:
            llm_result = ProviderTestResult(
                ok=False,
                detail=("测试需要重新输入 API Key，不会使用已保存的密钥"
                        if snapshot.LLM_PROVIDER in ("openai", "claude") and not snapshot.LLM_API_KEY
                        else "未配置 LLM Provider（纯规则引擎模式，无需测试）"),
            )
        else:
            start = time.perf_counter()
            await asyncio.wait_for(
                provider.complete(
                    'Reply with only the JSON object: {"ok": true}',
                    {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                ),
                timeout=timeout,
            )
            llm_result = ProviderTestResult(
                ok=True,
                latency_ms=int((time.perf_counter() - start) * 1000),
                detail="LLM 调用成功",
            )
    except asyncio.TimeoutError:
        llm_result = ProviderTestResult(ok=False, detail=f"请求超时（{timeout}秒）")
    except Exception:
        llm_result = ProviderTestResult(ok=False, detail="模型服务不可用或响应无效")
    finally:
        if provider and hasattr(provider, "aclose"):
            try:
                await provider.aclose()
            except Exception:
                pass

    emb_result = ProviderTestResult(ok=False)
    provider = None
    try:
        provider = create_embedding_provider(snapshot)
        if provider is None:
            emb_result = ProviderTestResult(
                ok=False,
                detail=("测试需要重新输入 API Key，不会使用已保存的密钥"
                        if (snapshot.EMBEDDING_PROVIDER or snapshot.LLM_PROVIDER) == "openai"
                        and not (snapshot.EMBEDDING_API_KEY or snapshot.LLM_API_KEY)
                        else "未配置 Embedding Provider"),
            )
        else:
            start = time.perf_counter()
            vectors = await asyncio.wait_for(provider.embed(["test"]), timeout=timeout)
            dims = len(vectors[0]) if vectors and vectors[0] else 0
            emb_result = ProviderTestResult(
                ok=True,
                latency_ms=int((time.perf_counter() - start) * 1000),
                detail=f"向量维度 {dims}",
            )
    except asyncio.TimeoutError:
        emb_result = ProviderTestResult(ok=False, detail=f"请求超时（{timeout}秒）")
    except Exception:
        emb_result = ProviderTestResult(ok=False, detail="模型服务不可用或响应无效")
    finally:
        if provider and hasattr(provider, "aclose"):
            try:
                await provider.aclose()
            except Exception:
                pass

    return AIConfigTestResult(llm=llm_result, embedding=emb_result)
