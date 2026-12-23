import pytest

from app.config import settings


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
