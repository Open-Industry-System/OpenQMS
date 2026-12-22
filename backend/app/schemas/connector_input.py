"""Shared structural limits for inbound ERP and MES payloads."""
import json
from typing import Any

from pydantic import BaseModel, model_validator


class ConnectorInput(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def check_structure(cls, payload: Any) -> Any:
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
        if isinstance(payload, dict):
            for key in ("raw_data", "config"):
                if isinstance(payload.get(key), dict):
                    raw = json.dumps(payload[key], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                    if len(raw.encode("utf-8")) > 64 * 1024:
                        raise ValueError(f"{key} exceeds 64 KiB")
        return payload
