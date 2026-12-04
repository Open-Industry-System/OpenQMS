from typing import Literal

from pydantic import BaseModel


class ConnectionHealth(BaseModel):
    status: Literal["healthy", "failed", "unverified"]
    failure_reason: Literal["timeout", "credentials", "unreachable", "check_sync"] | None = None
