"""Regression tests for the Raspberry Pi security review (December 2026)."""

import time

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.security import hash_password, verify_password
from app.database import get_db
from app.i18n import translate
from app.schemas.auth import validate_password_complexity


def test_verify_password_handles_missing_hash_and_long_passwords():
    hashed = hash_password("Secret@123")
    assert verify_password("Secret@123", hashed)
    assert not verify_password("wrong", hashed)
    assert not verify_password("Secret@123", None)
    # Longer than bcrypt's 72-byte limit: rejected instead of raising (HTTP 500).
    assert not verify_password("A" * 100, hashed)


def test_password_policy_rejects_more_than_72_bytes():
    with pytest.raises(ValueError, match="72 bytes"):
        validate_password_complexity("Aa1!" + "x" * 80)
    assert validate_password_complexity("Aa1!" + "x" * 60)


def test_translate_skips_pattern_matching_for_long_text():
    # Crafted to backtrack on "{} consecutive lots rejected, threshold {} exceeded".
    text = "1 consecutive lots rejected, threshold " + "x consecutive lots rejected, threshold " * 3000 + "Q"
    start = time.perf_counter()
    assert translate(text, "de") == text
    assert time.perf_counter() - start < 0.1


@pytest.fixture
def client():
    from app.main import app

    async def _no_db():
        yield None

    app.dependency_overrides[get_db] = _no_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


_BODY = {"ic_code": "X", "batch_no": "B1", "values": [1.0], "sampled_at": "2026-01-01T00:00:00"}


def test_spc_ingestion_disabled_without_configured_key(client, monkeypatch):
    monkeypatch.setattr(settings, "SPC_INGESTION_API_KEY", "")
    # The former hard-coded key must no longer work.
    r = client.post("/api/spc/spc-data-ingestion", json=_BODY, headers={"X-API-Key": "spc-ingestion-key"})
    assert r.status_code == 401


def test_spc_ingestion_rejects_wrong_key(client, monkeypatch):
    monkeypatch.setattr(settings, "SPC_INGESTION_API_KEY", "a-long-random-ingestion-key")
    r = client.post("/api/spc/spc-data-ingestion", json=_BODY, headers={"X-API-Key": "wrong"})
    assert r.status_code == 401
    r = client.post("/api/spc/spc-data-ingestion", json=_BODY)
    assert r.status_code == 401


def test_secret_key_placeholder_from_pi_env_template_is_rejected():
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(SECRET_KEY="BITTE_AENDERN_openssl_rand_hex_32")
