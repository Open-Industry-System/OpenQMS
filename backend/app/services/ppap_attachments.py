"""Validate and scan the exact private bytes used by each PPAP operation."""
import hashlib
import re
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.models.supplier import SupplierPPAPElement as Element
from app.models.supplier import SupplierPPAPSubmission
from app.services.agent_runtime import clamav_scan

MAX_EVIDENCE_BYTES = 10 * 1024 * 1024
MAX_REVISION_FILES = 19  # 18 standard elements plus the master sample.
MIME_TYPES = {".md": "text/markdown", ".txt": "text/plain", ".pdf": "application/pdf"}
_ACTIVE_PDF = re.compile(
    rb"/(?:JS|JavaScript|Launch|AA|OpenAction|EmbeddedFiles?|RichMedia|XFA|Encrypt|ObjStm)\b|/[A-Za-z]{0,64}#[a-f0-9]{2}",
    re.IGNORECASE,
)
_ACTIVE_TEXT = re.compile(
    rb"<(?:[a-z!/?])|(?:java|vb)script\s*:|data\s*:\s*(?:application|text)/", re.IGNORECASE,
)


def valid_filename(filename: str) -> bool:
    return (
        0 < len(filename) <= 200
        and filename.casefold() != "manifest.md"
        and filename == filename.strip()
        and not filename.startswith((".", "-"))
        and not any(char in filename for char in '/\\:|*?"<>[]`')
        and all(char.isprintable() for char in filename)
    )


def _valid_pdf(content: bytes) -> bool:
    if not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[\r\n]", content) or _ACTIVE_PDF.search(content):
        return False
    trailer = re.search(rb"startxref\s+([0-9]{1,10})\s+%%EOF\s*\Z", content[-1024:])
    if not trailer or b"/Root" not in content or b"endobj" not in content:
        return False
    offset = int(trailer[1])
    return offset > 0 and content.startswith(b"xref", offset)


def _valid_text(content: bytes) -> bool:
    if content.startswith((b"%PDF", b"MZ", b"PK\x03\x04", b"#!")) or _ACTIVE_TEXT.search(content):
        return False
    try:
        value = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return bool(value.strip()) and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", value)


async def scan_evidence(
    filename: str, content: bytes, content_type: str | None, *, legacy: bool = False,
) -> dict[str, str]:
    """No bypass for a missing daemon, no persistent clean verdict or stale cache."""
    if not valid_filename(filename) or not 0 < len(content) <= MAX_EVIDENCE_BYTES:
        raise ValueError("证据文件名无效或文件为空、超过 10 MiB")
    expected = MIME_TYPES.get("." + filename.rsplit(".", 1)[-1].casefold()) if "." in filename else None
    if not expected or (not legacy and (content_type or "").lower() != expected):
        raise ValueError("证据仅支持与媒体类型一致的 PDF、Markdown 和纯文本")
    validate_format = _valid_pdf if expected == "application/pdf" else _valid_text
    if not await run_in_threadpool(validate_format, content):
        raise ValueError("证据文件内容与允许的格式不符")

    async def chunks():
        for offset in range(0, len(content), 65536):
            yield content[offset:offset + 65536]

    result = await clamav_scan.scan_stream(
        chunks(), source="ppap", host=settings.AGENT_TASK_ATTACHMENT_CLAMAV_HOST,
        port=settings.AGENT_TASK_ATTACHMENT_CLAMAV_PORT,
        timeout_seconds=settings.AGENT_TASK_ATTACHMENT_SCAN_TIMEOUT_SECONDS,
    )
    if result.outcome != "clean" or not result.scanner_version:
        raise ValueError("证据未通过安全扫描，无法使用")
    return {
        "filename": filename, "content_type": expected, "sha256": hashlib.sha256(content).hexdigest(),
        "scanner_version": result.scanner_version,
    }


async def read_clean_evidence(db: AsyncSession, element_id: UUID) -> tuple[str, bytes] | None:
    # Never materialize an oversized legacy blob. Scan and return the same snapshot.
    blob = Element.evidence_content
    row = (await db.execute(select(
        Element.evidence_filename, Element.review_data, blob.is_not(None),
        case((func.octet_length(blob) <= MAX_EVIDENCE_BYTES, blob)),
    ).where(Element.element_id == element_id))).one_or_none()
    if row is None:
        return None
    filename, metadata, present, content = row
    if not filename and not present:
        return None
    if not filename or not content:
        raise ValueError("证据文件损坏或超出允许大小")
    stamp = (metadata or {}).get("evidence_scan")
    if stamp is not None and (
        not isinstance(stamp, dict) or stamp.get("filename") != filename
        or stamp.get("sha256") != hashlib.sha256(content).hexdigest()
    ):
        raise ValueError("证据文件完整性校验失败")
    # Legacy rows have no recorded MIME or digest. Infer the type from the
    # allowlisted suffix and verify the actual bytes and scanner verdict now.
    await scan_evidence(filename, content, (stamp or {}).get("content_type"), legacy=stamp is None)
    return filename, content


async def check_revision_evidence(db: AsyncSession, parent: SupplierPPAPSubmission) -> None:
    # Includes optional and retained files. The caller holds the submission lock.
    ids = (await db.scalars(select(Element.element_id).where(
        Element.submission_id == parent.submission_id,
        Element.document_revision == parent.revision,
        Element.evidence_filename.is_not(None) | Element.evidence_content.is_not(None),
    ).limit(MAX_REVISION_FILES + 1))).all()
    if len(ids) > MAX_REVISION_FILES:
        raise ValueError("此版本的证据数量超出允许范围")
    for element_id in ids:
        if not await read_clean_evidence(db, element_id):
            raise ValueError("证据文件缺失")
