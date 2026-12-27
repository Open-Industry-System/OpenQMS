from collections import deque

import pytest

from app.config import settings
from app.core import ppap_scan_limits


@pytest.fixture
def evidence_origins(monkeypatch):
    monkeypatch.setattr(settings, "PPAP_EVIDENCE_ALLOWED_ORIGINS", "https://evidence.example.test")


@pytest.fixture
def ppap_scanner(monkeypatch):
    from app.services.agent_runtime import clamav_scan

    async def scan(reader, **kwargs):
        scanned.append(b"".join([chunk async for chunk in reader]))
        return clamav_scan.ScanResult("clean", "ClamAV 1.4/1", None)

    scanned = []
    monkeypatch.setattr(clamav_scan, "scan_stream", scan)
    return scanned


@pytest.fixture(autouse=True)
def isolated_scan_window(monkeypatch):
    # Independent transactions have independent traffic histories in these
    # tests. Every request within a case uses the real shared admission logic.
    monkeypatch.setattr(ppap_scan_limits, "_recent", deque())
    yield
    assert not ppap_scan_limits._active
