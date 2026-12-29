"""Deployment-owned destinations for the ordinary LLM and embedding clients."""
import asyncio
import ipaddress
import socket
from copy import copy
from urllib.parse import urlsplit

from app.config import settings
from app.services.connector_security import canonical_origin, validate_endpoint_path

DENIED = "AI provider URL is not allowed by deployment policy"


def _origin(url: str) -> str:
    if not isinstance(url, str) or not url.isascii() or any(c in url for c in ("?", "#", "\\", "@")):
        raise ValueError(DENIED)
    origin = canonical_origin(url)
    parsed = urlsplit(url)
    if parsed.netloc.endswith(":") or parsed.hostname.endswith("."):
        raise ValueError(DENIED)
    validate_endpoint_path(parsed.path or "/")
    return origin


def _safe_ip(address, relay: bool) -> bool:
    ip = getattr(address, "ipv4_mapped", None) or address
    if (ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast or ip.is_reserved
            or getattr(ip, "is_site_local", False) or getattr(ip, "sixtofour", None)
            or getattr(ip, "teredo", None)):
        return False
    return ip.is_global or (relay and ip.is_private)


def approved_origin(url: str) -> str:
    """No DNS until the exact origin has been approved, including its port."""
    try:
        origin = _origin(url)
        if settings.AI_RELAY_ONLY:
            allowed = {_origin(raw) for raw in (settings.LLM_BASE_URL, settings.EMBEDDING_BASE_URL) if raw}
        else:
            allowed = {_origin(raw) for raw in settings.AI_ALLOWED_ORIGINS
                       if raw.startswith("https://") and urlsplit(raw).path in ("", "/")}
        if origin not in allowed:
            raise ValueError(DENIED)
        host = urlsplit(origin).hostname
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return origin
        if not _safe_ip(address, settings.AI_RELAY_ONLY):
            raise ValueError(DENIED)
        return origin
    except ValueError:
        raise ValueError(DENIED) from None


async def pin_model_request(request):
    """Dial a checked IP once, retaining the approved Host and TLS identity."""
    origin = urlsplit(approved_origin(str(request.url)))
    host = origin.hostname
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            answers = await asyncio.get_running_loop().getaddrinfo(host, origin.port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
        except (OSError, ValueError):
            raise ValueError(DENIED) from None
    if not addresses or not all(_safe_ip(ip, settings.AI_RELAY_ONLY) for ip in addresses):
        raise ValueError(DENIED)

    # Keep the SDK's logical request unchanged for error reporting and retries.
    pinned = copy(request)
    pinned.url = request.url.copy_with(host=str(addresses[0]))
    pinned.headers = request.headers.copy()
    pinned.headers["Host"] = request.url.netloc.decode("ascii")
    pinned.extensions = {**request.extensions, "sni_hostname": host}
    return pinned
