"""Regression tests for evidence links and transactional storage limits."""
# ruff: noqa: F811  (fixtures imported from test_ppap_scope_contract)
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import settings
from app.services.ppap_urls import safe_evidence_url
from tests.ppap.test_ppap_scope_contract import add_submission, details, scope, send, tenant_submissions  # noqa: F401

pytestmark = pytest.mark.usefixtures("evidence_origins", "ppap_scanner")


@pytest.mark.parametrize("value", [
    "javascript:alert(1)", " java\tscript:alert(1)", "data:text/plain,test", "file:///local",
    "//host/path", "/\\host/path", "http://evidence.example.test/a", "https://evidence.example.test@host/a",
    "https://@evidence.example.test/a", "https://evidence.example.test.other/a", "https://evidence.example.test:8080/a",
    "/controlled/../admin", "/evidence/%2e%2e/admin", "/api/admin", "/controlled/\x00a", "/controlled/" + "a" * 500,
])
def test_reject_untrusted_evidence_link(value):
    assert safe_evidence_url(value) is None


def test_external_links_require_configuration(monkeypatch):
    url = "https://evidence.example.test/doc"
    assert safe_evidence_url(url) == url
    monkeypatch.setattr(settings, "PPAP_EVIDENCE_ALLOWED_ORIGINS", "")
    assert safe_evidence_url(url) is None
    assert safe_evidence_url("/controlled/ppap/尺寸.pdf") == "/controlled/ppap/尺寸.pdf"


@pytest.mark.asyncio
async def test_unsafe_evidence_link_rejected_and_legacy_value_hidden(db, scope, send):
    users, lines = scope
    parent, element = await add_submission(db, lines["pump"], users["engineer"])
    url = f"/api/ppap/{parent.submission_id}"
    item = f"{url}/elements/{element.element_id}"
    unsafe = {"file_url": "javascript:alert(1)"}
    for body in [unsafe, {"evidence": unsafe}]:
        assert (await send("engineer", "PUT", item, json=body)).status_code == 400
    await db.refresh(element)
    assert element.file_url.startswith("/evidence/")
    element.file_url = unsafe["file_url"]
    element.review_data = {"evidence": unsafe}
    await db.flush()
    legacy = details(await send("engineer", "GET", url))["elements"][0]
    assert legacy["file_url"] is None and legacy["evidence"]["file_url"] is None
    assert (await send("manager", "PUT", item, json={"status": "approved"})).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_name", ["ppap", "user", "factory", "tenant", "global"])
@pytest.mark.parametrize("counter", [0, 1], ids=["count", "bytes"])
async def test_retained_evidence_limits(db, scope, monkeypatch, scope_name, counter):
    from app.models.supplier import SupplierPPAPElement
    from app.services import ppap_quota
    from app.services.ppap_package_service import read_evidence, store_evidence

    users, lines = scope
    actor = users["engineer"].user_id
    parent, first = await add_submission(db, lines["pump"], users["manager"])
    second = SupplierPPAPElement(
        submission_id=parent.submission_id, element_name="尺寸", element_no=9,
        document_revision=2, status="pending", required=True,
    )
    db.add(second)
    await db.flush()
    await store_evidence(db, first, "one.md", b"1", actor, content_type="text/markdown")
    # Replacing the same item consumes only its new retained size.
    await store_evidence(db, first, "two.md", b"12", actor, content_type="text/markdown")
    limits = list(ppap_quota.LIMITS[scope_name])
    limits[counter] = [1, 2][counter]
    monkeypatch.setitem(ppap_quota.LIMITS, scope_name, tuple(limits))
    parent.revision = 2
    await db.flush()
    with pytest.raises(ValueError, match="配额"):
        await store_evidence(db, second, "three.md", b"3", actor, content_type="text/markdown")
    assert await read_evidence(db, first) == ("two.md", b"12")
    assert await read_evidence(db, second) is None


@pytest.mark.asyncio
async def test_replacement_consumes_write_budget_and_preserves_old_data_on_rejection(db, scope, monkeypatch):
    from app.services import ppap_quota
    from app.services.ppap_package_service import read_evidence, store_evidence

    users, lines = scope
    actor = users["engineer"].user_id
    _, element = await add_submission(db, lines["pump"], users["engineer"])
    monkeypatch.setattr(ppap_quota, "USER_HOURLY_BYTES", 3)
    await store_evidence(db, element, "one.md", b"12", actor, content_type="text/markdown")
    with pytest.raises(ValueError, match="配额"):
        await store_evidence(db, element, "two.md", b"34", actor, content_type="text/markdown")
    assert await read_evidence(db, element) == ("one.md", b"12")


@pytest.mark.asyncio
async def test_two_concurrent_writers_share_one_reserved_slot(tenant_submissions, sessionmaker, monkeypatch):
    import asyncio

    from sqlalchemy import select, text

    from app.core.tenant_utils import strict_tenant_search_path_sql
    from app.models.product_line import ProductLine
    from app.services import ppap_quota

    tenant, user, first_parent, first = tenant_submissions[0]
    bind = text(strict_tenant_search_path_sql(tenant.schema_name))
    async with sessionmaker.begin() as setup:
        await setup.execute(bind)
        line = await setup.scalar(select(ProductLine))
        second_parent, second = await add_submission(setup, line, user)

    monkeypatch.setitem(ppap_quota.LIMITS, "tenant", (1, 1024))
    barrier = asyncio.Barrier(2)

    async def reserve(parent, element):
        async with sessionmaker.begin() as db:
            await db.execute(bind)
            stored = await db.get(type(element), element.element_id)
            await barrier.wait()
            try:
                await ppap_quota.check_evidence_quota(db, parent, stored, user.user_id, 1)
            except ValueError as exc:
                assert "配额" in str(exc)
                return False
            stored.evidence_content = b"1"
            return True

    writes = await asyncio.wait_for(asyncio.gather(
        reserve(first_parent, first), reserve(second_parent, second),
    ), timeout=10)
    assert sorted(writes) == [False, True]


def test_schema_only_worker_starts_without_server_configuration(tmp_path):
    # Run outside the checkout to avoid inheriting a developer's .env file.
    result = subprocess.run(
        [sys.executable, "-m", "app.cli.agent_local_trial", "--help"],
        cwd=tmp_path, env={"PYTHONPATH": str(Path(__file__).resolve().parents[2]), "LANG": "C"},
        capture_output=True, timeout=20,
    )
    assert result.returncode == 0 and b"usage:" in result.stdout
