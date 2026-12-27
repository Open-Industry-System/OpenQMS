"""PPAP evidence links. Keep the UI check in evidenceUrl.ts in sync."""
import re
import unicodedata
from urllib.parse import urlsplit


def safe_evidence_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 500:
        return None
    if any(c in "\\%?#" or c.isspace() or unicodedata.category(c).startswith("C") for c in value):
        return None
    if value.startswith(("/controlled/", "/evidence/", "/pv42/")):
        path = value
    elif re.match(r"https://[a-z0-9.-]+(?::[0-9]{1,5})?/", value, re.IGNORECASE | re.ASCII):
        # Schema-only clients (including the isolated worker CLI) have no
        # server configuration. Only an external link needs the server policy.
        from app.config import settings

        url = urlsplit(value)
        try:
            port = url.port
        except ValueError:
            return None
        origin = f"https://{url.hostname}"
        if port not in (None, 443):
            origin += f":{port}"
        allowed = {item.strip().lower() for item in settings.PPAP_EVIDENCE_ALLOWED_ORIGINS.split(",")}
        if origin != "https://" + url.netloc.lower() or origin not in allowed:
            return None
        path = url.path
    else:
        return None
    if any(part in {"", ".", ".."} for part in path.split("/")[1:]):
        return None
    return value


def validate_evidence_url(value: object) -> None:
    if value is not None and safe_evidence_url(value) is None:
        raise ValueError("请使用受控的站内证据路径或已授权的 HTTPS 证据链接")
