"""Admission for the shared preview. IP headers are private to the web/backend hop."""
import hmac
from ipaddress import ip_address

from fastapi import HTTPException, Request

from app.config import settings


def client_source(request: Request) -> str:
    # The outer edge replaces XFF. Only Web Caddy knows that peer, and overwrites
    # both private headers. Uvicorn deliberately ignores public proxy headers.
    peer = request.client.host if request.client else "unknown"
    token = settings.PREVIEW_LOGIN_PROXY_TOKEN
    if not token:
        return peer
    supplied = request.headers.getlist("x-openqms-proxy")
    if not supplied:
        return peer
    addresses = request.headers.getlist("x-openqms-client")
    if (len(supplied) != 1 or not hmac.compare_digest(token.encode(), supplied[0].encode())
            or len(addresses) != 1 or "%" in addresses[0]):
        raise HTTPException(400, "Invalid preview proxy")
    try:
        address = ip_address(addresses[0])
        return str(getattr(address, "ipv4_mapped", None) or address)
    except ValueError as exc:
        raise HTTPException(400, "Invalid preview proxy") from exc
