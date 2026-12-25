"""Provider credentials use a deployment-owned key independent of the database."""
from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

SECRET_FIELDS = ("llm_api_key", "embedding_api_key")
PREFIX = "ai:v1:"


def _cipher() -> Fernet:
    key = settings.AI_CONFIG_ENCRYPTION_KEY.get_secret_value()
    if settings.AI_RELAY_ONLY or not key or key == settings.SECRET_KEY:
        raise ValueError("A dedicated AI_CONFIG_ENCRYPTION_KEY is required to save provider credentials")
    try:
        return Fernet(key.encode())
    except ValueError:
        raise ValueError("Invalid AI_CONFIG_ENCRYPTION_KEY") from None


def seal(field: str, value: str) -> str:
    """Authenticate the field name so values cannot be swapped between providers."""
    if field not in SECRET_FIELDS or not value:
        raise ValueError("Invalid AI credential")
    return PREFIX + _cipher().encrypt(f"{field}\0{value}".encode()).decode("ascii")


def unseal(field: str, value: str) -> str:
    if not value.startswith(PREFIX):
        raise ValueError("Legacy AI credential requires migration or re-entry")
    try:
        data = _cipher().decrypt(value.removeprefix(PREFIX).encode())
        owner, _, credential = data.decode().partition("\0")
    except (InvalidToken, UnicodeError):
        raise ValueError("Cannot read AI credential") from None
    if field not in SECRET_FIELDS or owner != field or not credential:
        raise ValueError("Cannot read AI credential")
    return credential
