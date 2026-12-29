"""PPAP evidence scan admission must precede file and BLOB reads."""
# ruff: noqa: F811 (fixture imports)
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from app.api import ppap
from app.core import ppap_scan_limits as limits
from app.models.supplier import SupplierPPAPElement
from app.services.agent_runtime import clamav_scan
from app.services.ppap_attachments import check_revision_evidence
from tests.ppap.test_ppap_scope_contract import add_submission, scope, send  # noqa: F401


def _db():
    return SimpleNamespace(info={"tenant_binding": SimpleNamespace(tenant_id=uuid4())})


def test_concurrency_is_bounded_by_actor_tenant_and_worker():
    a, b, c = _db(), _db(), _db()
    actor = uuid4()
    with limits.scan_request(a, actor, "download"):
        with pytest.raises(HTTPException) as same_user, limits.scan_request(a, actor, "review"):
            pytest.fail("same actor admitted twice")
        assert same_user.value.status_code == 429
        with limits.scan_request(a, uuid4(), "upload"):
            with pytest.raises(HTTPException) as same_tenant, limits.scan_request(a, uuid4(), "package"):
                pytest.fail("tenant limit ignored")
            assert same_tenant.value.status_code == 503
            with limits.scan_request(b, actor, "package"):
                with (
                    pytest.raises(HTTPException) as globally_busy,
                    limits.scan_request(c, uuid4(), "download"),
                ):
                    pytest.fail("worker limit ignored")
                assert globally_busy.value.status_code == 503
    with limits.scan_request(c, actor, "download"):
        pass


def test_rate_limits_expire_without_retaining_rejected_identities(monkeypatch):
    now = 0
    monkeypatch.setattr(limits, "monotonic", lambda: now)
    monkeypatch.setattr(limits, "_GLOBAL", 4)
    monkeypatch.setattr(limits, "_PER_TENANT", 3)
    monkeypatch.setattr(limits, "_PER_USER", 2)
    a, b = _db(), _db()
    actor = uuid4()

    def attempt(db, user, operation):
        with limits.scan_request(db, user, operation):
            pass

    attempt(a, actor, "download")
    attempt(a, actor, "package")
    with pytest.raises(HTTPException) as user:
        attempt(a, actor, "upload")
    assert user.value.status_code == 429
    attempt(a, uuid4(), "upload")
    with pytest.raises(HTTPException) as tenant:
        attempt(a, uuid4(), "download")
    assert tenant.value.status_code == 429
    attempt(b, actor, "download")
    for _ in range(10):
        with pytest.raises(HTTPException) as busy:
            attempt(_db(), uuid4(), "download")
        assert busy.value.status_code == 429
    assert len(limits._recent) == 4
    now = 60
    attempt(a, actor, "download")
    assert len(limits._recent) == 1


@pytest.mark.asyncio
async def test_cancel_releases_slot_but_charges_attempt():
    db = _db()
    actor = uuid4()
    entered = asyncio.Event()

    async def pending():
        with limits.scan_request(db, actor, "upload"):
            entered.set()
            await asyncio.Future()

    task = asyncio.create_task(pending())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with limits.scan_request(db, actor, "download"):
        assert len(limits._recent) == 2


@pytest.mark.asyncio
async def test_busy_routes_do_not_fetch_blob_or_accept_upload(db, scope, send, monkeypatch, ppap_scanner):
    users, lines = scope
    parent, item = await add_submission(db, lines["pump"], users["engineer"])
    item.evidence_filename, item.evidence_content = "report.txt", b"report"
    await db.flush()
    url = f"/api/ppap/{parent.submission_id}"
    element = f"{url}/elements/{item.element_id}"
    path = element + "/evidence"
    observed = []

    async def unexpected_upload(*args):
        pytest.fail("read multipart input before admission")

    def track(_, cursor, statement, *args):
        if "evidence_content" in statement:
            observed.append(statement)

    monkeypatch.setattr(ppap, "read_authorized_upload", unexpected_upload)
    connection = (await db.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", track)
    try:
        with limits.scan_request(db, users["manager"].user_id, "review"):
            for method, route, options in [
                ("GET", path, {}),
                ("PUT", path, {}),
                ("PUT", element, {"json": {"status": "approved"}}),
                ("GET", url + "/customer-package", {"params": {"revision": 1}}),
                *(("POST", url + "/transition", {"json": {"action": action}})
                  for action in ("submit", "approve", "register_customer_submission")),
            ]:
                reply = await send("manager", method, route, **options)
                assert reply.status_code == 429 and reply.headers["retry-after"] == "2"
        with monkeypatch.context() as patch:
            patch.setitem(clamav_scan._admitted, "ppap", 2)
            for method in ("GET", "PUT"):
                reply = await send("manager", method, path)
                assert reply.status_code == 503 and reply.headers["retry-after"] == "2"
        assert not observed and not ppap_scanner
        monkeypatch.setitem(limits._PER_OPERATION, "download", 1)
        assert (await send("other_line", "GET", path)).status_code == 403
        assert len(limits._recent) == 1
        assert (await send("viewer", "GET", path)).content == b"report"
        assert observed
        observed.clear()
        limited = await send("viewer", "GET", path)
        assert limited.status_code == 429 and limited.headers["retry-after"] == "60"
        assert not observed and ppap_scanner == [b"report"]
        assert (await send("engineer", "GET", path)).content == b"report"
    finally:
        event.remove(connection, "before_cursor_execute", track)


@pytest.mark.asyncio
async def test_busy_scanner_never_releases_content_and_releases_capacity(db, scope, send, monkeypatch):
    users, lines = scope
    parent, item = await add_submission(db, lines["pump"], users["engineer"])
    item.evidence_filename, item.evidence_content = "report.txt", b"private report"
    await db.flush()
    path = f"/api/ppap/{parent.submission_id}/elements/{item.element_id}/evidence"

    async def scan(*args, **kwargs):
        assert kwargs["source"] == "ppap"
        raise clamav_scan.ScannerBusy

    monkeypatch.setattr(clamav_scan, "scan_stream", scan)
    reply = await send("viewer", "GET", path)
    assert reply.status_code == 503 and reply.headers["retry-after"] == "2"
    assert b"private report" not in reply.content
    assert not limits._active


@pytest.mark.asyncio
async def test_revision_scans_all_19_files_or_rejects_before_first_scan(db, scope, ppap_scanner):
    users, lines = scope
    parent, item = await add_submission(db, lines["pump"], users["engineer"])
    item.evidence_filename, item.evidence_content = "17.txt", b"17"

    def add_file(number):
        db.add(SupplierPPAPElement(
            submission_id=parent.submission_id, element_no=number, element_name=str(number),
            evidence_filename=f"{number}.txt", evidence_content=str(number).encode(),
        ))

    for number in range(1, 20):
        if number != 17:
            add_file(number)
    await db.flush()
    await check_revision_evidence(db, parent)
    assert sorted(map(int, ppap_scanner)) == list(range(1, 20))
    ppap_scanner.clear()
    add_file(20)
    await db.flush()
    with pytest.raises(ValueError, match="证据数量"):
        await check_revision_evidence(db, parent)
    assert not ppap_scanner
