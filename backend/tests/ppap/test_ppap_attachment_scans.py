"""Only the bytes that have passed inspection may be released."""
# ruff: noqa: F811  (fixtures imported from test_ppap_scope_contract)
import pytest

from app.services.agent_runtime import clamav_scan
from app.services.ppap_attachments import scan_evidence
from tests.ppap.test_ppap_customer_package import approve, draft, upload
from tests.ppap.test_ppap_scope_contract import add_submission, details, scope, send  # noqa: F401

pytestmark = pytest.mark.asyncio


def _pdf(extra=b""):
    body = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog " + extra + b" >>\nendobj\n"
    xref = b"xref\n0 2\n0000000000 65535 f \n0000000009 00000 n \ntrailer\n<< /Size 2 /Root 1 0 R >>\n"
    return body + xref + b"startxref\n" + str(len(body)).encode() + b"\n%%EOF\n"


@pytest.mark.parametrize(("name", "mime", "content"), [
    ("a.bin", "application/octet-stream", b"abc"),
    ("a.md", None, b"text"),
    ("a.md", "application/pdf", b"text"),
    ("a.md", "text/markdown", b"\x00binary"),
    ("a.md", "text/markdown", b"\xff"),
    ("a.txt", "text/plain", b"<!doctype html>"),
    ("a.txt", "text/plain", b"MZ..."),
    ("a.md", "text/markdown", b"[link](javascript:alert(1))"),
    ("a.pdf", "application/pdf", b"%PDF-not a document"),
    ("a.pdf", "application/pdf", _pdf(b"/JavaScript")),
    ("a.pdf", "application/pdf", _pdf(b"/OpenAction")),
    ("a.pdf", "application/pdf", _pdf() + b"garbage"),
    ("a.md", "text/markdown", _pdf()),
])
async def test_unacceptable_formats_never_reach_scanner(name, mime, content, ppap_scanner):
    with pytest.raises(ValueError):
        await scan_evidence(name, content, mime)
    assert ppap_scanner == []


async def test_scan_stream_preserves_all_chunks_and_allows_passive_formats(ppap_scanner):
    pdf, plain = _pdf(), b"X" * 65537
    await scan_evidence("one.pdf", pdf, "application/pdf")
    await scan_evidence("two.txt", plain, "text/plain")
    assert ppap_scanner == [pdf, plain]


def scanner_failure(monkeypatch, outcome):
    async def block(reader, **kwargs):
        return clamav_scan.ScanResult(outcome, None, "blocked")

    monkeypatch.setattr(clamav_scan, "scan_stream", block)


@pytest.mark.parametrize("outcome", ["found", "unavailable"])
async def test_no_release_or_review_after_scanner_failure(db, scope, send, monkeypatch, outcome, ppap_scanner):
    users, lines = scope
    parent, item = await add_submission(db, lines["pump"], users["engineer"])
    url = f"/api/ppap/{parent.submission_id}"
    path = f"{url}/elements/{item.element_id}"
    details(await upload(send, path, ("report.md", b"good")))
    scanner_failure(monkeypatch, outcome)
    assert (await upload(send, path, ("report.md", b"other"))).status_code == 400
    assert (await send("engineer", "GET", path + "/evidence")).status_code == 409
    assert (await send("manager", "PUT", path, json={"status": "approved"})).status_code == 400
    assert (await send("engineer", "POST", url + "/transition", json={"action": "submit"})).status_code == 400
    await db.refresh(item, ["evidence_content", "status"])
    assert item.evidence_content == b"good" and item.status == "pending"
    parent.status = "under_review"
    item.status = "approved"
    await db.flush()
    assert (await send("manager", "POST", url + "/transition", json={"action": "approve"})).status_code == 400


async def test_legacy_files_rescanned_and_tampered_uploads_blocked(db, scope, send, ppap_scanner):
    users, lines = scope
    parent, item = await add_submission(db, lines["pump"], users["engineer"])
    path = f"/api/ppap/{parent.submission_id}/elements/{item.element_id}"
    item.evidence_filename = "legacy.md"
    item.evidence_content = b"legacy"
    await db.flush()
    old = await send("engineer", "GET", path + "/evidence")
    assert old.status_code == 200 and old.content == b"legacy" and ppap_scanner == [b"legacy"]
    assert old.headers["x-content-type-options"] == "nosniff"
    details(await upload(send, path, ("new.md", b"good")))
    item.evidence_content = b"modified"
    await db.flush()
    assert (await send("engineer", "GET", path + "/evidence")).status_code == 409
    assert ppap_scanner == [b"legacy", b"good"]


async def test_customer_package_rechecks_outbound_bytes(db, scope, send, monkeypatch, ppap_scanner, evidence_origins):
    record = await draft(scope, send, db)
    await approve(send, record)
    scanner_failure(monkeypatch, "found")
    path = f"/api/ppap/{record['submission_id']}/customer-package"
    reply = await send("manager", "GET", path, params={"revision": 1})
    assert reply.status_code == 409
    assert reply.headers["content-type"] == "application/json"


async def test_unconfigured_real_scanner_blocks_upload(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "AGENT_TASK_ATTACHMENT_CLAMAV_HOST", "")
    with pytest.raises(ValueError, match="安全扫描"):
        await scan_evidence("evidence.md", b"inspection", "text/markdown")
