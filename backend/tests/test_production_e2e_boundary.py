from pathlib import Path
from secrets import token_hex

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
import pytest
import yaml

from app.api import e2e
from app.config import Settings, settings
from app.main import app

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("tenant", ["single", "dev", "production"])
def test_production_refuses_test_features(monkeypatch, tenant):
    assert Settings(OPENQMS_PROFILE="production", TENANT_MODE=tenant, E2E_MODE=False).E2E_MODE is False
    with pytest.raises(ValidationError, match="E2E features") as exc:
        Settings(OPENQMS_PROFILE="production", TENANT_MODE=tenant, E2E_MODE=True, SECRET_KEY="synthetic-do-not-log")
    assert "synthetic-do-not-log" not in str(exc.value)
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p: str(p) == "/etc/openqms-production" or exists(p))
    with pytest.raises(ValidationError, match="E2E features"):
        Settings(OPENQMS_PROFILE="e2e", TENANT_MODE=tenant, E2E_MODE=True, OPENQMS_E2E_TOKEN=token_hex(32))
    assert Settings(OPENQMS_PROFILE="standard", TENANT_MODE=tenant).OPENQMS_PROFILE == "production"
    assert not any(r.path.startswith("/api/e2e/") for r in app.routes)


def test_compose_always_selects_production_image_and_settings():
    services = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())["services"]
    assert services["backend"]["build"]["args"]["OPENQMS_BUILD_PROFILE"] == "production"
    for service in services.values():
        if service.get("image") == services["backend"]["image"]:
            assert service["environment"]["OPENQMS_PROFILE"] == "production"
    dockerfile = (ROOT / "backend/Dockerfile").read_text()
    assert "touch /etc/openqms-production" in dockerfile and "rm -f app/api/e2e.py" in dockerfile


def test_e2e_routes_require_run_capability_and_exact_test_identifiers(monkeypatch):
    token = token_hex(32)
    with pytest.raises(ValidationError):
        Settings(OPENQMS_PROFILE="e2e", E2E_MODE=True, OPENQMS_E2E_TOKEN="")
    monkeypatch.setattr(settings, "OPENQMS_PROFILE", "e2e")
    monkeypatch.setattr(settings, "E2E_MODE", True)
    monkeypatch.setattr(settings, "OPENQMS_E2E_TOKEN", SecretStr(token))
    demo = FastAPI()
    demo.include_router(e2e.router)
    demo.dependency_overrides[e2e.get_db] = lambda: None
    with TestClient(demo) as client:
        for headers in ({}, {"X-OpenQMS-E2E": token_hex(32)}):
            assert client.get("/api/e2e/seed-state", headers=headers).status_code == 403
            assert client.post("/api/e2e/cleanup?prefix=E2E-AI-CAPA", headers=headers).status_code == 403
        for prefix in ["E2E-", "FMEA", "PF-GATE-abc%", "DF11-12345678-abcZ", "PFMEA-E2E-001"]:
            assert client.post("/api/e2e/cleanup", params={"prefix": prefix},
                               headers={"X-OpenQMS-E2E": token}).status_code == 422
