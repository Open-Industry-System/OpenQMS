"""Notification dispatcher for supplier risk alerts.

Supports email (aiosmtplib) and webhook (async HTTP + HMAC-SHA256).
All errors are caught and logged — never blocking.
"""
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Lock
from typing import Optional
from urllib.parse import urlparse
from uuid import UUID, uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

try:
    import aiosmtplib
except ImportError:
    aiosmtplib = None

try:
    from cryptography.fernet import Fernet
except ImportError:
    Fernet = None

from app.core.tenant_utils import current_tenant_schema
from app.schemas.supplier_risk import WebhookConfig
from app.models.supplier_risk import SupplierRiskAlert, SupplierRiskNotificationChannel
from app.services.bounded_http import WEBHOOK_BYTES, ResponseLimitError, bounded_client

logger = logging.getLogger(__name__)


# An alert can match supplier-specific and factory-wide channels, each
# with either a specific product line or all lines (four scopes of four).
_MAX_CHANNELS_PER_ALERT = 16
_ALERT_SECONDS = 15
_DNS_SECONDS = 3
_DNS_WORKERS = 4
_DNS_PER_TENANT = 2
_dns_pool = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="risk-webhook")
_dns_lock = Lock()
_dns_inflight: dict[str | None, int] = {}


class SSRFError(Exception):
    """Raised when a webhook URL points to a private/internal address."""
    pass


def _get_fernet() -> Optional[Fernet]:
    key = os.environ.get("RISK_ENCRYPTION_KEY")
    if not key or Fernet is None:
        return None
    try:
        return Fernet(key.encode())
    except Exception:
        logger.warning("Invalid RISK_ENCRYPTION_KEY")
        return None


def seal_webhook(config: dict, channel_id: UUID) -> dict:
    # Keep destination and authentication together. Changing URL never reuses old credentials.
    validated = WebhookConfig.model_validate(config)
    fernet = _get_fernet()
    if fernet is None:
        raise RuntimeError("RISK_ENCRYPTION_KEY not configured")
    data = f"webhook:v1:{channel_id}:" + validated.model_dump_json(exclude_none=True)
    return {"webhook_encrypted": fernet.encrypt(data.encode()).decode("ascii")}


def _open_webhook(channel: SupplierRiskNotificationChannel) -> WebhookConfig:
    token = (channel.config or {}).get("webhook_encrypted")
    if not token:
        # Old URLs can contain exposed credentials. Require rotation before reuse.
        raise RuntimeError("Legacy webhook requires reconfiguration")
    try:
        fernet = _get_fernet()
        if fernet is None:
            raise ValueError
        payload = fernet.decrypt(token.encode()).decode()
        prefix = f"webhook:v1:{channel.channel_id}:"
        if not payload.startswith(prefix):
            raise ValueError
        return WebhookConfig.model_validate_json(payload[len(prefix):])
    except Exception:
        raise RuntimeError("Webhook configuration unavailable") from None


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow only global unicast addresses (whitelist). Blocks private, loopback,
    link-local, reserved, multicast, CGNAT, unspecified, etc."""
    return not bool(getattr(ip, "is_global", False))


def _resolve_public_ip(hostname: str) -> str | None:
    """Resolve hostname and return first global IP, or None if none / all blocked.

    Used both for SSRF pre-check and for the actual HTTP connect so the
    validated address is the one contacted (closes DNS-rebinding TOCTOU).
    """
    import socket

    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return None
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if not _is_blocked_ip(resolved):
            return str(resolved)
    return None


def _is_private_url(url: str) -> bool:
    """Reject non-global targets, including hostnames that resolve to them.

    Literal IP check first; then DNS resolution so ``evil.example`` → 127.0.0.1
    cannot bypass SSRF filtering. Resolution failure is treated as blocked
    (fail-closed). Prefer ``_safe_webhook_target`` for actual POSTs so the
    connect uses the same resolved IP (no second DNS lookup / rebinding).
    """
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        return True
    lower = hostname.lower()
    if lower in ("localhost",):
        return True
    try:
        ip = ipaddress.ip_address(hostname)
        return _is_blocked_ip(ip)
    except ValueError:
        pass
    return _resolve_public_ip(hostname) is None


def _safe_webhook_target(url: str) -> tuple[str, dict]:
    """Return (connect_url, headers) using a single DNS resolution.

    Connects to the validated IP while preserving Host header so the origin
    server still sees the original hostname. Prevents DNS rebinding TOCTOU
    between check and HTTPX's own resolve.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname
    if parsed.username is not None or "#" in url or parsed.scheme != "https":
        raise SSRFError("Invalid webhook destination")
    if not hostname:
        raise SSRFError("Webhook URL missing hostname")
    try:
        ip = ipaddress.ip_address(hostname)
        if _is_blocked_ip(ip):
            raise SSRFError("Webhook URL points to non-global address")
        return url, {}
    except ValueError:
        pass
    if hostname.lower() == "localhost":
        raise SSRFError("Webhook URL points to private address")
    resolved = _resolve_public_ip(hostname)
    if resolved is None:
        raise SSRFError("Webhook URL resolves to non-global address")
    # Rebuild netloc with IP; keep original port if present.
    port = parsed.port
    address = f"[{resolved}]" if ":" in resolved else resolved
    netloc = f"{address}:{port}" if port else address
    connect_url = parsed._replace(netloc=netloc).geturl()
    host_header = hostname if parsed.port is None else f"{hostname}:{parsed.port}"
    return connect_url, {"Host": host_header}


async def _resolve_webhook_target(url: str) -> tuple[str, dict]:
    """Bound even getaddrinfo calls that outlive cancellation of their waiter."""
    tenant = current_tenant_schema.get()
    with _dns_lock:
        active = _dns_inflight.get(tenant, 0)
        if active >= _DNS_PER_TENANT or sum(_dns_inflight.values()) >= _DNS_WORKERS:
            raise RuntimeError("Webhook 解析繁忙")
        # Reserve before submit, never enqueue outside the shared budget.
        _dns_inflight[tenant] = active + 1

    def release(_):
        with _dns_lock:
            _dns_inflight[tenant] -= 1
            if not _dns_inflight[tenant]:
                del _dns_inflight[tenant]

    try:
        job = _dns_pool.submit(_safe_webhook_target, url)
    except Exception:
        release(None)
        raise RuntimeError("Webhook 解析不可用") from None
    # Only the concurrent future knows when the resolver actually stopped.
    job.add_done_callback(release)
    async with asyncio.timeout(_DNS_SECONDS):
        return await asyncio.wrap_future(job)


def _sign_payload(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def _alert_to_dict(alert: SupplierRiskAlert) -> dict:
    return {
        "alert_id": str(alert.alert_id),
        "supplier_id": str(alert.supplier_id),
        "risk_level": alert.risk_level,
        "risk_score": alert.risk_score,
        "quality_score": alert.quality_score,
        "delivery_score": alert.delivery_score,
        "compliance_score": alert.compliance_score,
        "status": alert.status,
        "snapshot_date": alert.snapshot_date.isoformat(),
        "product_line_code": alert.product_line_code,
        "created_at": alert.created_at.isoformat() if alert.created_at else None,
    }


async def _send_email(channel: SupplierRiskNotificationChannel, alert: SupplierRiskAlert) -> None:
    if aiosmtplib is None:
        raise RuntimeError("邮件发送组件不可用")

    config = channel.config or {}
    addresses = config.get("addresses") or []
    if not addresses:
        raise ValueError("缺少邮件接收地址")

    smtp_host = os.environ.get("SMTP_HOST", "localhost")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER", "")
    smtp_password = os.environ.get("SMTP_PASSWORD", "")

    subject = f"供应商风险预警 [{alert.risk_level.upper()}] {alert.snapshot_date}"
    body = (
        f"供应商风险等级: {alert.risk_level}\n"
        f"风险分: {alert.risk_score}\n"
        f"质量分: {alert.quality_score}\n"
        f"交付分: {alert.delivery_score}\n"
        f"合规分: {alert.compliance_score}\n"
        f"快照日期: {alert.snapshot_date}\n"
        f"查看详情: /supplier-risk/alerts/{alert.alert_id}\n"
    )

    try:
        await aiosmtplib.send(
            message=f"Subject: {subject}\n\n{body}",
            recipients=addresses,
            sender=smtp_user or "noreply@openqms.local",
            hostname=smtp_host,
            port=smtp_port,
            username=smtp_user or None,
            password=smtp_password or None,
            start_tls=True,
        )
        logger.info("Sent email notification for alert %s", alert.alert_id)
    except Exception as e:
        raise RuntimeError("邮件传输失败") from e


async def _send_webhook(channel: SupplierRiskNotificationChannel, alert: SupplierRiskAlert) -> None:
    try:
        async with asyncio.timeout(10):
            await _post_webhook(channel, alert)
    except TimeoutError:
        raise RuntimeError("Webhook 传输超时") from None


async def _post_webhook(channel: SupplierRiskNotificationChannel, alert: SupplierRiskAlert) -> None:
    config = _open_webhook(channel)
    url = config.url

    # Resolve once → connect to validated IP (Host header keeps original name).
    # Closes DNS-rebinding window between check and HTTPX's own lookup.
    connect_url, host_headers = await _resolve_webhook_target(url)

    secret = config.secret or ""
    payload = json.dumps(_alert_to_dict(alert), ensure_ascii=False).encode()
    signature = _sign_payload(secret, payload)

    headers = {
        "Content-Type": "application/json",
        "X-Signature": signature,
        **host_headers,
    }

    if config.bearer_token:
        headers["Authorization"] = "Bearer " + config.bearer_token
    elif config.basic_username:
        pair = f"{config.basic_username}:{config.basic_password}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
    last_error = None
    for attempt in range(2):
        try:
            async with bounded_client(limit=WEBHOOK_BYTES, seconds=5, webhook=True) as client:
                response = await client.post(
                    connect_url, content=payload, headers=headers,
                    extensions={"sni_hostname": urlparse(url).hostname},
                )
                response.raise_for_status()
            logger.info("Sent webhook notification for alert %s", alert.alert_id)
            return
        except (ResponseLimitError, TimeoutError) as e:
            last_error = e
            break
        except Exception as e:
            last_error = e
            logger.warning("Webhook attempt %d failed for alert %s", attempt + 1, alert.alert_id)

    if last_error:
        raise RuntimeError("Webhook 传输失败") from None


def sanitize_channel_config(config: dict, channel_type: str) -> dict:
    """Allowlist response fields even for old plaintext and malformed rows."""
    if channel_type == "email":
        return {"addresses": (config or {}).get("addresses", [])}
    return {"url": "***", "requires_reconfiguration": not bool((config or {}).get("webhook_encrypted"))}


async def send_notifications_by_alert_id(
    db: AsyncSession,
    alert_id,
    product_line_code: Optional[str] = None,
    *, deadline: float | None = None,
) -> None:
    """Load alert by id then dispatch. Used by batch eval so callers never pass a live ORM.

    Always leaves the session without an open transaction (missing alert, success,
    or failure) so one notification error cannot poison the rest of the batch.
    """
    try:
        alert = await db.get(SupplierRiskAlert, alert_id)
        if alert is None:
            logger.warning("Notification skipped: alert %s not found", alert_id)
            return
        await send_notifications(db, alert, product_line_code, deadline=deadline)
    except Exception:
        if db.in_transaction():
            try:
                await db.rollback()
            except Exception:
                pass
        raise
    finally:
        # Close any leftover read txn (e.g. missing-alert path after db.get).
        if db.in_transaction():
            try:
                await db.commit()
            except Exception:
                try:
                    await db.rollback()
                except Exception:
                    pass


async def send_notifications(
    db: AsyncSession,
    alert: SupplierRiskAlert,
    product_line_code: Optional[str] = None,
    *, deadline: float | None = None,
) -> None:
    """Send a bounded set of matching notifications within one shared deadline.

    Queries channels where:
    - enabled is True
    - channel's min_risk_level <= alert.risk_level
    - channel matches product_line_code or global

    Channel rows are loaded first; the read transaction is closed before any
    webhook/SMTP network I/O so the eval session is never held open for seconds.
    """
    loop = asyncio.get_running_loop()
    alert_deadline = loop.time() + _ALERT_SECONDS
    deadline = alert_deadline if deadline is None else min(deadline, alert_deadline)
    level_order = {"low": 0, "medium": 1, "high": 2, "critical": 3}
    alert_level = level_order.get(alert.risk_level, 0)

    # Touch alert scalars while the session is live (needed after commit below
    # only if expire_on_commit were True; still cheap insurance).
    _ = (
        alert.alert_id, alert.supplier_id, alert.risk_level, alert.risk_score,
        alert.quality_score, alert.delivery_score, alert.compliance_score,
        alert.status, alert.snapshot_date, alert.product_line_code, alert.created_at,
    )

    try:
        # Scope channels to the alert's factory; supplier-scoped channels only
        # match the same supplier (NULL supplier_id = factory-wide channel).
        model = SupplierRiskNotificationChannel
        levels = [level for level, rank in level_order.items() if rank <= alert_level]
        query = select(model).where(
            model.enabled.is_(True),
            model.factory_id == alert.factory_id,
            or_(model.supplier_id.is_(None), model.supplier_id == alert.supplier_id),
            or_(model.product_line_code.is_(None), model.product_line_code == "",
                model.product_line_code == product_line_code),
            model.min_risk_level.in_(levels),
        ).order_by(model.created_at, model.channel_id).limit(_MAX_CHANNELS_PER_ALERT + 1)
        result = await db.execute(query)
        channels = list(result.scalars().all())
        # Force-load channel attrs before closing the txn.
        for channel in channels:
            _ = (
                channel.channel_id, channel.channel_type, channel.min_risk_level,
                channel.product_line_code, channel.config,
                channel.factory_id, channel.supplier_id,
            )
        # End the read transaction before network I/O (webhook timeout up to ~10s).
        # Commit is inside the same try so a failed commit is rolled back below.
        if db.in_transaction():
            await db.commit()
    except Exception:
        if db.in_transaction():
            try:
                await db.rollback()
            except Exception:
                pass
        raise

    if len(channels) > _MAX_CHANNELS_PER_ALERT:
        logger.warning("Channel limit reached for alert %s", alert.alert_id)
    for channel in channels[:_MAX_CHANNELS_PER_ALERT]:
        if loop.time() >= deadline:
            logger.warning("Notification deadline reached for alert %s", alert.alert_id)
            break
        await _deliver(db, alert.alert_id, channel, deadline=deadline)


async def _locked_alert(db: AsyncSession, alert_id: UUID) -> SupplierRiskAlert:
    alert = await db.scalar(select(SupplierRiskAlert).where(
        SupplierRiskAlert.alert_id == alert_id,
    ).with_for_update().execution_options(populate_existing=True))
    if alert is None:
        raise ValueError("预警不存在")
    return alert


async def _deliver(
    db: AsyncSession, alert_id: UUID, channel: SupplierRiskNotificationChannel,
    retry_of=None, *, deadline: float | None = None,
) -> None:
    alert = await _locked_alert(db, alert_id)
    if not channel.enabled or channel.factory_id != alert.factory_id or (
        channel.product_line_code and channel.product_line_code != alert.product_line_code
    ) or (channel.supplier_id and channel.supplier_id != alert.supplier_id):
        raise ValueError("通知渠道已经停用或超出预警范围")
    workflow = dict(alert.workflow_data or {})
    deliveries = list(workflow.get("notification_deliveries", []))
    channel_id = str(channel.channel_id)
    if retry_of:
        failed = next((row for row in deliveries if row["id"] == retry_of and row["status"] == "failed"
                       and row["channel_id"] == channel_id), None)
        if not failed or any(row.get("retry_of") == retry_of and row["status"] != "failed" for row in deliveries):
            raise ValueError("通知尚未失败或已有重试记录")
    else:
        sent = {row["channel_id"] for row in deliveries
                if row["risk_level"] == alert.risk_level and not row.get("retry_of")}
        if channel_id in sent or len(sent) >= _MAX_CHANNELS_PER_ALERT:
            await db.commit()
            return
    attempt = {
        "id": str(uuid4()), "channel_id": channel_id, "channel_type": channel.channel_type,
        "risk_level": alert.risk_level, "status": "sending", "started_at": datetime.now(UTC).isoformat(),
        "retry_of": retry_of,
    }
    alert.workflow_data = workflow | {"notification_deliveries": [*deliveries, attempt]}
    await db.commit()
    status, failure = "sent", None
    try:
        sender = {"email": _send_email, "webhook": _send_webhook}.get(channel.channel_type)
        if sender is None:
            raise ValueError("不支持的通知渠道类型")
        # Keep the final status write outside the network timeout so the
        # failed attempt is visible and can be retried by an operator.
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        async with asyncio.timeout_at(deadline):
            await sender(channel, alert)
    except Exception as error:
        status, failure = "failed", str(error) if isinstance(error, RuntimeError) else type(error).__name__
        logger.warning("Risk notification %s failed for channel %s", attempt["id"], channel_id)
    alert = await _locked_alert(db, alert_id)
    workflow = alert.workflow_data or {}
    completed = attempt | {"status": status, "error": failure, "completed_at": datetime.now(UTC).isoformat()}
    alert.workflow_data = workflow | {
        "notification_deliveries": [completed if row["id"] == attempt["id"] else row
                                     for row in workflow.get("notification_deliveries", [])],
    }
    await db.commit()


async def retry_notification(db: AsyncSession, alert: SupplierRiskAlert, delivery_id: UUID) -> None:
    failed = next((item for item in (alert.workflow_data or {}).get("notification_deliveries", [])
                   if item["id"] == str(delivery_id) and item["status"] == "failed"), None)
    if failed is None:
        raise ValueError("找不到可重试的失败通知")
    channel = await db.get(SupplierRiskNotificationChannel, UUID(failed["channel_id"]))
    if channel is None:
        raise ValueError("通知渠道已不存在")
    await _deliver(db, alert.alert_id, channel, retry_of=failed["id"])
