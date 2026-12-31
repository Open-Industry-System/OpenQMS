import re
import uuid
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings

SYSTEM_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _preview_initializer_mounted(database_url: str) -> bool:
    # Older trusted Compose snapshots mount this file but omit the preview flags.
    # Neither a PR number nor a database name alone authorizes demo logins.
    if not re.fullmatch(r"postgresql\+asyncpg://qms:[^@/?#]+@db/qms_preview", database_url):
        return False
    try:
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    for line in mounts:
        fields = line.split()
        if len(fields) >= 6 and fields[4] == "/run/openqms-preview-initialize.py":
            return "ro" in fields[5].split(",")
    return False


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://qms:qms_dev_2026@localhost:5432/qms"
    REDIS_URL: str = "redis://localhost:6379/0"
    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 120
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    PPAP_EVIDENCE_ALLOWED_ORIGINS: str = ""
    CAPA_D4_TEXT_PREVIEW_ENABLED: bool = False
    AGENT_TASK_RUNTIME_ENABLED: bool = False
    AGENT_R7_IQC_INVESTIGATION_ENABLED: bool = False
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
    AGENT_R7_PFMEA_IMPACT_ENABLED: bool = False
    AGENT_R7_PFMEA_IMPACT_POLICY_FILE: str | None = None
    AGENT_D4_TEXT_LOCAL_TRIAL_ENABLED: bool = False
    AGENT_D4_TEXT_LOCAL_TRIAL_POLICY_FILE: str | None = None
    AGENT_LOCAL_TRIAL_MODE: str = "disabled"
    AGENT_LOCAL_TRIAL_POLICY_PATH: str = ""
    AGENT_RUN_TOKEN_TTL_MINUTES: int = Field(default=5, ge=1, le=30)
    ALGORITHM: str = "HS256"

    # Neo4j
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: str = "openqms2026"
    NEO4J_DATABASE: str = "neo4j"
    # jsonb 保留已有的异步投影，postgres 只使用业务库。
    GRAPH_REPOSITORY: Literal["jsonb", "neo4j", "postgres"] = "jsonb"

    # LLM 推荐（可选，未设置则纯规则引擎模式）
    AI_RELAY_ONLY: bool = False
    # Deployment only. A custom list replaces the public SDK defaults.
    AI_ALLOWED_ORIGINS: list[str] = Field(default_factory=lambda: [
        "https://api.openai.com", "https://api.anthropic.com",
    ])
    AI_CONFIG_ENCRYPTION_KEY: SecretStr = SecretStr("")
    LLM_PROVIDER: str = ""       # claude | openai | local | 留空=纯规则
    LLM_API_KEY: str = ""
    LLM_MODEL: str = ""          # 各 provider 有内部默认值
    LLM_BASE_URL: str = ""       # 仅 local 模式
    LLM_TIMEOUT: int = 5         # 超时秒数
    R6_GENERATION_ENABLED: bool = True
    CAPA_DRAFT_LLM_TIMEOUT: int = Field(default=15, ge=1, le=60)  # CAPA 8D AI 起草超时
    REPORT_LLM_TIMEOUT: int = Field(default=10, ge=1, le=120)  # 管理评审报告 AI 生成超时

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
    MES_ALLOWED_ORIGINS: dict[str, list[str]] = Field(default_factory=dict)

    # E2E test mode: enables /api/e2e/* endpoints. NEVER true in production.
    OPENQMS_PROFILE: Literal["standard", "production", "e2e"] = "standard"
    E2E_MODE: bool = False
    OPENQMS_E2E_TOKEN: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def verify_runtime_profile(self):
        if Path("/etc/openqms-production").exists():
            self.OPENQMS_PROFILE = "production"
        if self.OPENQMS_PROFILE == "production" or self.TENANT_MODE == "production":
            if self.E2E_MODE or self.OPENQMS_PROFILE == "e2e" or self.OPENQMS_E2E_TOKEN:
                raise ValueError("E2E features are forbidden in production")
        if self.OPENQMS_PROFILE == "e2e" and self.E2E_MODE:
            token = self.OPENQMS_E2E_TOKEN.get_secret_value()
            if len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
                raise ValueError("Missing or invalid isolated test capability")
        if (self.OPENQMS_PROFILE == "standard" and self.TENANT_MODE == "single"
                and not self.E2E_MODE and _preview_initializer_mounted(self.DATABASE_URL)):
            if "DEMO_ACCOUNT_MODE" not in self.model_fields_set:
                self.DEMO_ACCOUNT_MODE = "preview"
            if ("AI_RELAY_ONLY" not in self.model_fields_set
                    and self.LLM_BASE_URL == self.EMBEDDING_BASE_URL == "http://model-relay:18564/v1"):
                self.AI_RELAY_ONLY = True
        return self

    # Independent of frontend display flags and seed output suppression.
    PREVIEW_LOGIN_PROXY_TOKEN: str = ""
    DEMO_ACCOUNT_MODE: Literal["disabled", "viewer", "public", "preview"] = "disabled"

    # Multi-tenant mode: "single" (default, no tenant resolution),
    # "dev" (X-Tenant-ID header enabled), "production" (subdomain + JWT only)
    TENANT_MODE: str = "single"
    TENANT_DOMAIN: str = ""  # e.g., "openqms.com" — used for subdomain tenant resolution

    model_config = {"env_file": ".env", "hide_input_in_errors": True}

    @property
    def graph_projection_enabled(self) -> bool:
        return self.GRAPH_REPOSITORY != "postgres"

    def require_graph_projection(self) -> None:
        if not self.graph_projection_enabled:
            raise RuntimeError("Neo4j projection disabled by GRAPH_REPOSITORY=postgres")

    @field_validator("SECRET_KEY")
    @classmethod
    def reject_default_secret(cls, v: str) -> str:
        normalized = v.strip()
        if not normalized or normalized in {
            "dev-secret-key-change-in-production",
            "change-me-in-production",
            "REQUIRED_GENERATED_ON_SERVER",
        }:
            raise ValueError(
                "SECRET_KEY must be set to a non-placeholder value. "
                "Set it via the SECRET_KEY environment variable or in your .env file."
            )
        return v


settings = Settings()
