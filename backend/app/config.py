import uuid

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

SYSTEM_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://qms:qms_dev_2026@localhost:5432/qms"
    REDIS_URL: str = "redis://localhost:6379/0"
    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 120
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    CAPA_D4_TEXT_PREVIEW_ENABLED: bool = False
    AGENT_TASK_RUNTIME_ENABLED: bool = False
    AGENT_TASK_ATTACHMENTS_ENABLED: bool = False
    AGENT_TASK_ATTACHMENT_STORAGE_ROOT: str = ""
    AGENT_TASK_ATTACHMENT_MAX_BYTES: int = Field(
        default=20 * 1024 * 1024, ge=1, le=20 * 1024 * 1024
    )
    AGENT_TASK_ATTACHMENT_MAX_PER_TASK: int = Field(default=5, ge=1, le=5)
    AGENT_TASK_ATTACHMENT_RETENTION_HOURS: int = Field(default=168, ge=1, le=168)
    AGENT_TASK_ATTACHMENT_CLAMAV_HOST: str = ""
    AGENT_TASK_ATTACHMENT_CLAMAV_PORT: int = Field(default=3310, ge=1, le=65535)
    AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS: int = Field(default=60, ge=1, le=60)
    AGENT_R5_CONTROLLED_ENABLED: bool = False
    AGENT_R5_CONTROLLED_POLICY_FILE: str | None = None
    AGENT_D4_TEXT_LOCAL_TRIAL_ENABLED: bool = False
    AGENT_D4_TEXT_LOCAL_TRIAL_POLICY_FILE: str | None = None
    AGENT_LOCAL_TRIAL_MODE: str = "disabled"
    AGENT_LOCAL_TRIAL_POLICY_PATH: str = ""
    AGENT_RUN_TOKEN_TTL_MINUTES: int = Field(default=5, ge=1, le=30)
    ALGORITHM: str = "HS256"
    # API key for POST /api/spc/spc-data-ingestion (X-API-Key); empty disables the endpoint.
    SPC_INGESTION_API_KEY: str = ""

    # Neo4j
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: str = "openqms2026"
    NEO4J_DATABASE: str = "neo4j"
    GRAPH_REPOSITORY: str = "jsonb"  # "jsonb" or "neo4j"

    # LLM recommendations (optional; pure rule-engine mode when unset)
    LLM_PROVIDER: str = ""       # claude | openai | local | empty = rules only
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""          # each provider has an internal default
    LLM_BASE_URL: str = ""       # local mode only
    LLM_TIMEOUT: int = 5         # timeout in seconds
    CAPA_DRAFT_LLM_TIMEOUT: int = Field(default=15, ge=1, le=60)  # CAPA 8D AI drafting timeout
    REPORT_LLM_TIMEOUT: int = Field(default=10, ge=1, le=120)  # management review report AI generation timeout

    # Embedding & semantic search
    EMBEDDING_PROVIDER: str = ""        # "openai" | "ollama" | "" (follows LLM_PROVIDER)
    EMBEDDING_API_KEY: str = ""         # optional; falls back to LLM_API_KEY
    EMBEDDING_MODEL: str = ""           # optional override
    EMBEDDING_BASE_URL: str = "http://ollama:11434"
    EMBEDDING_DIMENSIONS: int = 1536    # 1536 for OpenAI, 768 for nomic-embed-text, 1024 for BGE-M3
    SEARCH_VECTOR_WEIGHT: float = 0.7   # weight for vector search in RRF
    SEARCH_FULLTEXT_WEIGHT: float = 0.3 # weight for fulltext search in RRF

    # Exact ERP origins -> deployment-approved resolved CIDRs (JSON env value).
    ERP_ALLOWED_ORIGINS: dict[str, list[str]] = Field(default_factory=dict)

    # E2E test mode: enables /api/e2e/* endpoints. NEVER true in production.
    E2E_MODE: bool = False

    # Multi-tenant mode: "single" (default, no tenant resolution),
    # "dev" (X-Tenant-ID header enabled), "production" (subdomain + JWT only)
    TENANT_MODE: str = "single"
    TENANT_DOMAIN: str = ""  # e.g., "openqms.com" — used for subdomain tenant resolution

    model_config = {"env_file": ".env"}

    @field_validator("SECRET_KEY")
    @classmethod
    def reject_default_secret(cls, v: str) -> str:
        normalized = v.strip()
        if not normalized or normalized in {
            "dev-secret-key-change-in-production",
            "change-me-in-production",
            "REQUIRED_GENERATED_ON_SERVER",
        } or normalized.upper().startswith("BITTE_AENDERN"):
            raise ValueError(
                "SECRET_KEY must be set to a non-placeholder value. "
                "Set it via the SECRET_KEY environment variable or in your .env file."
            )
        return v


settings = Settings()
