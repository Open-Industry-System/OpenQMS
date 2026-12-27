"""Shared structural limits for inbound ERP and MES payloads."""
import json
from typing import Annotated, Any

from pydantic import BaseModel, Field, ValidationError, model_validator


class ConnectorInput(BaseModel):
    @staticmethod
    def validate_and_count(payload: Any) -> int:
        """Apply the shared limits and return the number of JSON values."""
        remaining = 32_768

        def visit(value: Any, depth: int) -> None:
            nonlocal remaining
            remaining -= 1
            if remaining < 0 or depth > 12:
                raise ValueError("Connector payload too complex")
            if isinstance(value, str) and len(value) > 8192:
                raise ValueError("Connector text too long")
            if isinstance(value, dict):
                if len(value) > 256:
                    raise ValueError("Too many connector fields")
                for key, item in value.items():
                    if not isinstance(key, str) or len(key) > 256:
                        raise ValueError("Invalid connector field name")
                    visit(item, depth + 1)
            elif isinstance(value, list):
                if len(value) > 4096:
                    raise ValueError("Too many connector values")
                for item in value:
                    visit(item, depth + 1)

        visit(payload, 0)
        return 32_768 - remaining

    @model_validator(mode="before")
    @classmethod
    def check_structure(cls, payload: Any) -> Any:
        cls.validate_and_count(payload)
        if isinstance(payload, dict):
            for key in ("raw_data", "config"):
                if isinstance(payload.get(key), dict):
                    raw = json.dumps(payload[key], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                    if len(raw.encode("utf-8")) > 64 * 1024:
                        raise ValueError(f"{key} exceeds 64 KiB")
        return payload


MAX_BACKOFF = 10


class RESTRetryConfig(BaseModel):
    max_retries: int = Field(default=3, ge=0, le=3, strict=True)
    backoff_seconds: list[Annotated[float, Field(ge=0.1, le=MAX_BACKOFF, allow_inf_nan=False, strict=True)]] = Field(
        default=[1, 2, 4], min_length=1, max_length=3,
    )


class RESTTiming(BaseModel):
    timeout: int = Field(default=30, ge=1, le=30, strict=True)
    retry: RESTRetryConfig | None = None

    @classmethod
    def from_stored(cls, config: dict) -> "RESTTiming":
        # A database row may predate the API guards. Validate only timing
        # fields here so malformed data can't disclose auth_config in errors.
        try:
            return cls.model_validate({k: config[k] for k in ("timeout", "retry") if k in config})
        except ValidationError:
            raise ValueError("Invalid connector timeout or retry settings. Update the connection.") from None
