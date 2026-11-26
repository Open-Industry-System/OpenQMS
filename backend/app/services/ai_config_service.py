"""Runtime AI configuration service.

Reads/writes AI provider settings from the `system_settings` table. Falls back to
environment variables when no database value exists. After an update it recreates
the global LLM and embedding provider instances so changes take effect immediately.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.connector_security import canonical_origin
from app.core.tenant_transaction import require_single_tenant_global_feature
from app.models.audit import AuditLog
from app.models.system_setting import SystemSetting
from app.schemas.ai_config import AIConfigOut, AIConfigUpdate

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


async def get_ai_config(db: AsyncSession) -> AIConfigOut:
    """Load AI config from DB, falling back to env defaults."""
    result = await db.execute(select(SystemSetting).where(SystemSetting.key.in_(AI_CONFIG_KEYS)))
    rows = {row.key: row.value for row in result.scalars().all()}

    values: dict[str, Any] = {}
    for key in AI_CONFIG_KEYS:
        raw = rows.get(key)
        coerced = _coerce(key, raw)
        if coerced is None or coerced == "":
            coerced = _env_default(key)
        values[key] = coerced

    # Never expose the real API keys to the frontend.
    if values.get("llm_api_key"):
        values["llm_api_key"] = MASKED_VALUE
    if values.get("embedding_api_key"):
        values["embedding_api_key"] = MASKED_VALUE

    return AIConfigOut(**values)


async def get_raw_ai_config(db: AsyncSession) -> AIConfigOut:
    """Like get_ai_config but returns the REAL api keys (backend-internal use only).

    Never return this to the frontend. Used by provider_adapter to construct
    openai/anthropic clients with the actual credential.
    """
    result = await db.execute(select(SystemSetting).where(SystemSetting.key.in_(AI_CONFIG_KEYS)))
    rows = {row.key: row.value for row in result.scalars().all()}
    values: dict[str, Any] = {}
    for key in AI_CONFIG_KEYS:
        raw = rows.get(key)
        coerced = _coerce(key, raw)
        if coerced is None or coerced == "":
            coerced = _env_default(key)
        values[key] = coerced
    return AIConfigOut(**values)  # NO masking here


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
    _KEYS_NEVER_LOGGED = ("llm_api_key", "embedding_api_key")
    changed_fields: dict[str, Any] = {}

    payload = update.model_dump()
    # Match the provider factories' URL/provider/key fallback rules before any
    # write. An empty DB value falls back to env; masked keys retain DB/env.
    current = {key: _coerce(key, existing[key].value) if key in existing else None
               for key in AI_CONFIG_KEYS}
    current = {key: value if value not in (None, "") else _env_default(key)
               for key, value in current.items()}
    proposed = {}
    for key, value in payload.items():
        if key in _KEYS_NEVER_LOGGED and value == MASKED_VALUE:
            proposed[key] = current[key]
        else:
            proposed[key] = value if value not in (None, "") else _env_default(key)

    def destinations(values):
        llm_provider = values["llm_provider"]
        llm_url = values["llm_base_url"] or "https://api.openai.com"
        if llm_provider == "claude":
            llm_url = "https://api.anthropic.com"
        # Embedding factory strips both explicit and fallback provider names;
        # LLM factory compares its own name verbatim. Match both consumers.
        emb_provider = values["embedding_provider"].strip() or llm_provider.strip()
        emb_url = values["embedding_base_url"] or values["llm_base_url"] or "https://api.openai.com"
        return {
            "llm": (llm_provider, canonical_origin(llm_url)),
            "embedding": (emb_provider, canonical_origin(emb_url)),
        }

    old_destinations, new_destinations = destinations(current), destinations(proposed)
    for prefix in ("llm", "embedding"):
        old_destination, new_destination = old_destinations[prefix], new_destinations[prefix]
        # Local providers do not consume API keys. For OpenAI embeddings an
        # empty embedding key falls back to LLM_API_KEY, also checked here.
        secret_key = prefix + "_api_key"
        if prefix == "embedding" and not proposed[secret_key]:
            secret_key = "llm_api_key"
        if (old_destination != new_destination and proposed[secret_key]
                and new_destination[0] in ("openai", "claude")
                and payload[secret_key] in (None, "", MASKED_VALUE)):
            raise ValueError("Changing an AI provider origin requires explicit API key re-entry")
    for key in AI_CONFIG_KEYS:
        value = payload.get(key)

        # Keep existing API key when UI sends the masked sentinel.
        if key in _KEYS_NEVER_LOGGED and value == MASKED_VALUE:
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
        if key in _KEYS_NEVER_LOGGED:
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
    base = settings.model_dump()
    snapshot = SimpleNamespace(**base)
    for key, value in values.items():
        setattr(snapshot, key.upper(), value)
    return snapshot


async def _rebuild_providers(db: AsyncSession, app_state: Any) -> None:
    """Recreate LLM and embedding providers from the latest settings."""
    require_single_tenant_global_feature("global AI provider")
    config = await get_ai_config(db)
    snapshot = _build_snapshot(config.model_dump())

    # get_ai_config() masks API keys ("********") before returning, but the
    # providers need the *real* key. Re-read the raw stored values and put them
    # back on the snapshot — otherwise every rebuilt provider authenticates with
    # the literal string "********" and the gateway returns 401
    # ("The API key format is incorrect"), silently forcing recommend() back to
    # the rule engine. Env defaults still win when the DB value is empty.
    result = await db.execute(
        select(SystemSetting).where(
            SystemSetting.key.in_(("llm_api_key", "embedding_api_key"))
        )
    )
    raw_keys = {row.key: row.value for row in result.scalars().all()}
    for key, attr in (("llm_api_key", "LLM_API_KEY"), ("embedding_api_key", "EMBEDDING_API_KEY")):
        raw = raw_keys.get(key)
        if raw:  # non-empty DB value overrides the masked placeholder
            setattr(snapshot, attr, raw)
        else:
            setattr(snapshot, attr, _env_default(key) or "")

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
    from app.services.llm_provider import create_llm_provider
    from app.services.embedding_provider import create_embedding_provider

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
    from app.services.llm_provider import create_llm_provider
    from app.services.embedding_provider import create_embedding_provider

    snapshot = await _build_effective_snapshot(db, update)
    timeout = int(getattr(snapshot, "LLM_TIMEOUT", 5) or 5)

    llm_result = ProviderTestResult(ok=False)
    provider = None
    try:
        provider = create_llm_provider(snapshot)
        if provider is None:
            llm_result = ProviderTestResult(
                ok=False,
                detail=("The test requires re-entering the API key; the saved key is not used"
                        if snapshot.LLM_PROVIDER in ("openai", "claude") and not snapshot.LLM_API_KEY
                        else "No LLM provider configured (rule-engine-only mode, no test needed)"),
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
                detail="LLM call successful",
            )
    except asyncio.TimeoutError:
        llm_result = ProviderTestResult(ok=False, detail=f"Request timeout ({timeout} seconds)")
    except Exception as e:
        llm_result = ProviderTestResult(ok=False, detail=f"{type(e).__name__}: {e}")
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
                detail=("The test requires re-entering the API key; the saved key is not used"
                        if (snapshot.EMBEDDING_PROVIDER or snapshot.LLM_PROVIDER) == "openai"
                        and not (snapshot.EMBEDDING_API_KEY or snapshot.LLM_API_KEY)
                        else "No embedding provider configured"),
            )
        else:
            start = time.perf_counter()
            vectors = await asyncio.wait_for(provider.embed(["test"]), timeout=timeout)
            dims = len(vectors[0]) if vectors and vectors[0] else 0
            emb_result = ProviderTestResult(
                ok=True,
                latency_ms=int((time.perf_counter() - start) * 1000),
                detail=f"Vector dimension {dims}",
            )
    except asyncio.TimeoutError:
        emb_result = ProviderTestResult(ok=False, detail=f"Request timeout ({timeout} seconds)")
    except Exception as e:
        emb_result = ProviderTestResult(ok=False, detail=f"{type(e).__name__}: {e}")
    finally:
        if provider and hasattr(provider, "aclose"):
            try:
                await provider.aclose()
            except Exception:
                pass

    return AIConfigTestResult(llm=llm_result, embedding=emb_result)
