import hmac
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = ROOT / "docker-compose.prod.yml"
ENV_EXAMPLE_PATH = ROOT / ".env.production.example"
PRODUCTION_COMPOSE_SCRIPT = ROOT / "scripts" / "production-compose.sh"
RELEASE_SHA = "0123456789abcdef0123456789abcdef01234567"

REQUIRED_ENV_KEYS = {
    "SITE_ADDRESS",
    "TAILSCALE_IP",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "DATABASE_URL",
    "REDIS_PASSWORD",
    "REDIS_URL",
    "NEO4J_USER",
    "NEO4J_PASSWORD",
    "NEO4J_URI",
    "NEO4J_DATABASE",
    "SECRET_KEY",
    "ACCESS_TOKEN_EXPIRE_MINUTES",
    "REFRESH_TOKEN_EXPIRE_DAYS",
    "ALGORITHM",
    "GRAPH_REPOSITORY",
    "TENANT_MODE",
    "E2E_MODE",
    "LLM_PROVIDER",
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_BASE_URL",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_API_KEY",
    "EMBEDDING_MODEL",
    "EMBEDDING_BASE_URL",
    "ERP_ALLOWED_ORIGINS",
    "MES_ALLOWED_ORIGINS",
    "DEMO_ACCOUNT_MODE",
    "VITE_A7S_ENABLED",
    "VITE_PUBLIC_DEMO_ENABLED",
    "VITE_PUBLIC_DEMO_USERNAME",
    "VITE_PUBLIC_DEMO_PASSWORD",
    "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS",
}
EXPECTED_SERVICES = {"db", "redis", "neo4j", "backend", "graph-worker", "web", "model-relay", "clamav"}
EXPECTED_IPS = {
    "web": "172.30.0.10",
    "backend": "172.30.0.20",
    "db": "172.30.0.30",
    "redis": "172.30.0.40",
    "neo4j": "172.30.0.50",
    "graph-worker": "172.30.0.60",
}


def _service_block(compose: str, service: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(service)}:\n(?P<body>.*?)(?=^  [\w-]+:\n|^\S|\Z)",
        compose,
    )
    assert match, f"missing {service} service"
    return match.group("body")


def _short_ports(service: str, block: str) -> list[str]:
    match = re.search(
        r"(?ms)^    ports:\n(?P<body>.*?)(?=^    [\w-]+:|^  [\w-]+:|^\S|\Z)",
        block,
    )
    assert match, f"missing ports for {service}"
    return re.findall(r'''(?m)^\s*-\s*["']?([^"'\n]+)["']?\s*$''', match.group("body"))


def _forwarded_allow_ips(backend_block: str) -> list[str]:
    return re.findall(r"--forwarded-allow-ips=([^\s'\"\]]+)", backend_block)


def _has_single_forwarded_allow_ips_option(backend_block: str) -> bool:
    return backend_block.count("--forwarded-allow-ips") == 1


def _mapping_block(block: str, key: str) -> dict[str, str]:
    match = re.search(
        rf"(?ms)^    {re.escape(key)}:\n(?P<body>.*?)(?=^    [\w-]+:|^  [\w-]+:|^\S|\Z)",
        block,
    )
    assert match, f"missing {key} mapping"
    return dict(
        re.findall(r"(?m)^      ([A-Za-z0-9_]+):\s*(.*?)\s*$", match.group("body"))
    )


def _depends_on_conditions(block: str) -> dict[str, str]:
    match = re.search(
        r"(?ms)^    depends_on:\n(?P<body>.*?)(?=^    [\w-]+:|^  [\w-]+:|^\S|\Z)",
        block,
    )
    assert match
    return dict(
        re.findall(
            r"(?m)^      ([\w-]+):\n        condition:\s*([^\s]+)\s*$",
            match.group("body"),
        )
    )


def _assert_exact_environment(actual: dict[str, str], expected: dict[str, str]) -> None:
    assert actual == expected


def _assert_healthy_dependencies(
    actual: dict[str, dict[str, object]], expected_names: set[str]
) -> None:
    assert set(actual) == expected_names
    assert {name: config.get("condition") for name, config in actual.items()} == {
        name: "service_healthy" for name in expected_names
    }


def _dotenv(path: Path) -> tuple[Counter[str], dict[str, str]]:
    entries = [
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if line and not line.startswith("#")
    ]
    return Counter(key for key, _ in entries), dict(entries)


def _compose_cli_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "compose", "version"],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _valid_render_environment() -> dict[str, str]:
    _, values = _dotenv(ENV_EXAMPLE_PATH)
    postgres_password = "a" * 48
    redis_password = "b" * 48
    neo4j_password = "c" * 48
    values.update(
        {
            "POSTGRES_PASSWORD": postgres_password,
            "DATABASE_URL": (
                f"postgresql+asyncpg://{values['POSTGRES_USER']}:"
                f"{postgres_password}@db:5432/{values['POSTGRES_DB']}"
            ),
            "REDIS_PASSWORD": redis_password,
            "REDIS_URL": f"redis://:{redis_password}@redis:6379/0",
            "NEO4J_PASSWORD": neo4j_password,
            "SECRET_KEY": "d" * 96,
        }
    )
    return values


def _temporary_render_repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "render-repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(PRODUCTION_COMPOSE_SCRIPT, scripts / PRODUCTION_COMPOSE_SCRIPT.name)
    shutil.copy2(COMPOSE_PATH, repo / COMPOSE_PATH.name)
    values = _valid_render_environment()
    (repo / ".env.production").write_text(
        "".join(f"{key}={value}\n" for key, value in values.items())
    )
    (repo / ".release-sha").write_text(RELEASE_SHA + "\n")
    return repo, values


def _render_compose(
    tmp_path: Path, **overrides: str
) -> tuple[dict[str, object], Path, dict[str, str]]:
    assert PRODUCTION_COMPOSE_SCRIPT.is_file(), "missing production Compose wrapper"
    repo, values = _temporary_render_repo(tmp_path)
    environment = {**os.environ, **overrides}
    result = subprocess.run(
        [
            str(repo / "scripts" / PRODUCTION_COMPOSE_SCRIPT.name),
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout), repo, values


def test_forwarded_allow_ips_preserves_comma_separated_values():
    backend = "command: --forwarded-allow-ips=172.30.0.10,203.0.113.1 --proxy-headers"

    assert _forwarded_allow_ips(backend) == ["172.30.0.10,203.0.113.1"]


def test_forwarded_allow_ips_rejects_spaced_wildcard_after_safe_option():
    backend = "command: --forwarded-allow-ips=172.30.0.10 --forwarded-allow-ips '*'"

    assert _forwarded_allow_ips(backend) == ["172.30.0.10"]
    assert not _has_single_forwarded_allow_ips_option(backend)


def test_exact_environment_contract_rejects_removed_auth_and_hardcoded_secret():
    expected = {
        "REDIS_PASSWORD": "REQUIRED_GENERATED_ON_SERVER",
        "SECRET_KEY": "REQUIRED_GENERATED_ON_SERVER",
    }

    with pytest.raises(AssertionError):
        _assert_exact_environment(
            {"SECRET_KEY": "REQUIRED_GENERATED_ON_SERVER"}, expected
        )
    with pytest.raises(AssertionError):
        _assert_exact_environment(
            {
                "REDIS_PASSWORD": "REQUIRED_GENERATED_ON_SERVER",
                "SECRET_KEY": "hardcoded-default",
            },
            expected,
        )


def test_healthy_dependency_contract_rejects_removed_dependency():
    actual = {
        "db": {"condition": "service_healthy"},
        "redis": {"condition": "service_healthy"},
    }

    with pytest.raises(AssertionError):
        _assert_healthy_dependencies(actual, {"db", "redis", "neo4j"})


def test_production_compose_and_caddy_trusted_proxy_contract():
    compose = COMPOSE_PATH.read_text()
    caddy = (ROOT / "deploy" / "Caddyfile").read_text()

    web = _service_block(compose, "web")
    backend = _service_block(compose, "backend")
    db = _service_block(compose, "db")

    assert re.search(r"(?m)^\s*context:\s*\.\s*$", web)
    assert re.search(r"(?m)^\s*dockerfile:\s*frontend/Dockerfile\.prod\s*$", web)
    assert re.search(r"(?m)^\s*ipv4_address:\s*172\.30\.0\.10\s*$", web)
    assert _short_ports("web", web) == ["80:80", "443:443"]
    assert "--proxy-headers" in backend
    assert _has_single_forwarded_allow_ips_option(backend)
    assert _forwarded_allow_ips(backend) == ["172.30.0.10"]
    assert "--forwarded-allow-ips=*" not in backend

    assert _short_ports("db", db) == ["127.0.0.1:5432:5432"]
    assert "published:" not in db
    for service in ("redis", "neo4j", "backend", "graph-worker"):
        assert "ports:" not in _service_block(compose, service)
    assert "ollama" not in compose.lower()
    assert "--reload" not in compose
    assert "env_file:" not in compose
    assert "./backend:/app" not in compose
    assert "./frontend:/app" not in compose
    for secret_key in (
        "POSTGRES_PASSWORD",
        "REDIS_PASSWORD",
        "NEO4J_PASSWORD",
        "SECRET_KEY",
        "DATABASE_URL",
        "REDIS_URL",
    ):
        assert secret_key not in web
    assert "trusted_proxies" not in caddy


def test_production_images_require_release_revision_build_arg_and_label():
    compose = COMPOSE_PATH.read_text()
    backend_block = _service_block(compose, "backend")
    graph_worker_block = _service_block(compose, "graph-worker")
    web_block = _service_block(compose, "web")
    backend_dockerfile = (ROOT / "backend" / "Dockerfile").read_text()
    frontend_dockerfile = (ROOT / "frontend" / "Dockerfile.prod").read_text()
    frontend_final = frontend_dockerfile.split("FROM caddy:2-alpine", 1)[1]

    assert "ARG RELEASE_SHA" in backend_dockerfile
    assert "ARG RELEASE_SHA=" not in backend_dockerfile
    assert "LABEL org.opencontainers.image.revision=$RELEASE_SHA" in backend_dockerfile
    assert "ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple" in backend_dockerfile
    assert 'COPY requirements.lock /requirements.lock' in backend_dockerfile
    assert 'RUN python -m pip download' in backend_dockerfile
    assert 'RUN --network=none python -m pip install' in backend_dockerfile
    assert '--no-index --find-links=/wheels' in backend_dockerfile
    assert backend_dockerfile.count('--only-binary=:all: --require-hashes --no-deps') == 2
    assert 'COPY --from=installed /runtime/ /usr/local/' in backend_dockerfile
    assert '-r requirements.txt' not in backend_dockerfile
    assert not re.search(r"https?://[^\s\"']+@[^\s\"']+", backend_dockerfile)
    assert re.search(
        r"(?ms)^    build:.*?^      args:.*?^        PIP_INDEX_URL: https://pypi\.org/simple$",
        backend_block,
    )
    assert not re.search(r"(?m)^        PIP_INDEX_URL:.*@", backend_block)
    assert "ARG RELEASE_SHA" in frontend_final
    assert "ARG RELEASE_SHA=" not in frontend_final
    assert "LABEL org.opencontainers.image.revision=$RELEASE_SHA" in frontend_final
    assert re.search(r"(?ms)^    build:.*?^      args:\n        RELEASE_SHA: \$\{RELEASE_SHA\}", backend_block)
    assert re.search(r"(?ms)^    build:.*?^      args:.*?^        RELEASE_SHA: \$\{RELEASE_SHA\}", web_block)
    assert "build:" not in graph_worker_block
    assert "image: openqms-backend:prod" in graph_worker_block


def _relay_settings(token):
    return {
        "LLM_PROVIDER": "openai",
        "LLM_MODEL": "gpt-6.1-terra",
        "EMBEDDING_PROVIDER": "openai",
        "EMBEDDING_MODEL": "text-embedding-3-small",
        "LLM_API_KEY": token,
        "EMBEDDING_API_KEY": token,
        "LLM_BASE_URL": "http://model-relay:18564/v1",
        "EMBEDDING_BASE_URL": "http://model-relay:18564/v1",
    }


def test_static_production_stack_contract():
    compose = COMPOSE_PATH.read_text()

    assert set(re.findall(r"(?m)^  ([\w-]+):\n", compose.split("services:\n", 1)[1].split("\nnetworks:", 1)[0])) == EXPECTED_SERVICES
    assert "subnet: 172.30.0.0/24" in compose
    assert "pgdata_prod:" in compose
    assert "neo4j_data_prod:" in compose
    assert "caddy_data:" in compose
    assert "caddy_config:" in compose
    db = _service_block(compose, "db")
    redis = _service_block(compose, "redis")
    neo4j = _service_block(compose, "neo4j")
    backend = _service_block(compose, "backend")
    graph_worker = _service_block(compose, "graph-worker")
    web = _service_block(compose, "web")

    _assert_exact_environment(
        _mapping_block(db, "environment"),
        {
            "POSTGRES_USER": "${POSTGRES_USER}",
            "POSTGRES_PASSWORD": "${POSTGRES_PASSWORD}",
            "POSTGRES_DB": "${POSTGRES_DB}",
        },
    )
    _assert_exact_environment(
        _mapping_block(redis, "environment"),
        {"REDIS_PASSWORD": "${REDIS_PASSWORD}"},
    )
    _assert_exact_environment(
        _mapping_block(neo4j, "environment"),
        {
            "NEO4J_AUTH": "${NEO4J_USER}/${NEO4J_PASSWORD}",
            "NEO4J_server_memory_pagecache_size": "128M",
            "NEO4J_server_memory_heap_initial__size": "256M",
            "NEO4J_server_memory_heap_max__size": "512M",
        },
    )
    _assert_exact_environment(
        _mapping_block(backend, "environment"),
        {
            key: f"${{{key}}}"
            for key in (
                "DATABASE_URL",
                "REDIS_URL",
                "SECRET_KEY",
                "ACCESS_TOKEN_EXPIRE_MINUTES",
                "REFRESH_TOKEN_EXPIRE_DAYS",
                "ALGORITHM",
                "NEO4J_URI",
                "NEO4J_USER",
                "NEO4J_PASSWORD",
                "NEO4J_DATABASE",
                "GRAPH_REPOSITORY",
                "TENANT_MODE",
                "ERP_ALLOWED_ORIGINS",
                "MES_ALLOWED_ORIGINS",
            )
        } | {
            "E2E_MODE": "${E2E_MODE:?}",
            "OPENQMS_PROFILE": "production",
            "RISK_ENCRYPTION_KEY": "${RISK_ENCRYPTION_KEY:-}",
            "AGENT_TASK_ATTACHMENT_CLAMAV_HOST": "clamav", "DEMO_ACCOUNT_MODE": "${DEMO_ACCOUNT_MODE:-disabled}", "AI_RELAY_ONLY": "'true'"} | _relay_settings("${MODEL_RELAY_TOKEN:?}"),
    )
    _assert_exact_environment(
        _mapping_block(graph_worker, "environment"),
        {
            key: f"${{{key}}}"
            for key in (
                "DATABASE_URL",
                "SECRET_KEY",
                "NEO4J_URI",
                "NEO4J_USER",
                "NEO4J_PASSWORD",
                "NEO4J_DATABASE",
                "GRAPH_REPOSITORY",
                "TENANT_MODE",
            )
        } | {"OPENQMS_PROFILE": "production", "E2E_MODE": "${E2E_MODE:?}"},
    )
    _assert_exact_environment(
        _mapping_block(web, "environment"),
        {
            "SITE_ADDRESS": "${SITE_ADDRESS}",
            "TAILSCALE_IP": "${TAILSCALE_IP}",
        },
    )
    assert _depends_on_conditions(backend) == {
        "clamav": "service_started",
        "model-relay": "service_healthy",
        "db": "service_healthy",
        "redis": "service_healthy",
        "neo4j": "service_healthy",
    }
    assert _depends_on_conditions(graph_worker) == {
        "db": "service_healthy",
        "neo4j": "service_healthy",
    }
    assert _depends_on_conditions(web) == {"backend": "service_healthy"}

    assert "$$REDIS_PASSWORD" in redis
    assert "REDISCLI_AUTH=" in redis
    assert "redis-cli -a" not in redis
    assert "redis-cli -p" not in redis
    assert "redis-server --requirepass" not in redis
    assert "mktemp /tmp/openqms-redis." in redis
    assert "chmod 600" in redis
    assert 'exec redis-server "$$config"' in redis
    assert "$$POSTGRES_USER" in _service_block(compose, "db")
    assert "$$POSTGRES_DB" in _service_block(compose, "db")
    assert "NEO4J_USERNAME=" in neo4j
    assert "NEO4J_PASSWORD=" in neo4j
    assert "$${NEO4J_AUTH%%/*}" in neo4j
    assert "$${NEO4J_AUTH#*/}" in neo4j
    assert "cypher-shell -p" not in neo4j
    assert "cypher-shell --password" not in neo4j
    assert "http://127.0.0.1:8000/api/health" in _service_block(compose, "backend")
    assert "http://127.0.0.1:8080/api/health" in web
    assert 'test: ["CMD", "wget", "--no-verbose", "--tries=1", "--spider", "http://127.0.0.1:8080/api/health"]' in web
    assert "python" in _service_block(compose, "graph-worker")
    assert "app.services.graph_sync_worker" in _service_block(compose, "graph-worker")

    for service, address in EXPECTED_IPS.items():
        block = _service_block(compose, service)
        assert f"ipv4_address: {address}" in block
        assert "restart: unless-stopped" in block
        assert "driver: json-file" in block
        assert 'max-size: "10m"' in block
        assert 'max-file: "3"' in block


def test_backend_dockerignore_contract():
    assert (ROOT / "backend" / ".dockerignore").read_text().splitlines() == [
        ".venv",
        ".venv312",
        "venv",
        "**/__pycache__",
        ".pytest_cache",
        "tests",
        "**/*.pyc",
        "*.log",
        ".env*",
        "pi-agent/node_modules",
    ]


def test_production_env_example_and_gitignore_contract():
    counts, values = _dotenv(ENV_EXAMPLE_PATH)

    assert set(counts) == REQUIRED_ENV_KEYS
    assert all(counts[key] == 1 for key in REQUIRED_ENV_KEYS)
    for key in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "NEO4J_PASSWORD", "SECRET_KEY"):
        assert values[key] == "REQUIRED_GENERATED_ON_SERVER"
    assert values["DATABASE_URL"] == (
        "postgresql+asyncpg://qms:REQUIRED_GENERATED_ON_SERVER@db:5432/qms"
    )
    assert values["REDIS_URL"] == (
        "redis://:REQUIRED_GENERATED_ON_SERVER@redis:6379/0"
    )
    assert values["TENANT_MODE"] == "single"
    assert values["E2E_MODE"] == "false"
    assert values["LLM_PROVIDER"] == ""
    assert values["EMBEDDING_PROVIDER"] == ""
    assert values["ERP_ALLOWED_ORIGINS"] == "{}"
    assert values["MES_ALLOWED_ORIGINS"] == "{}"
    assert values["DEMO_ACCOUNT_MODE"] == "disabled"
    assert values["VITE_A7S_ENABLED"] == "false"
    assert values["VITE_PUBLIC_DEMO_ENABLED"] == "false"
    assert values["VITE_PUBLIC_DEMO_USERNAME"] == ""
    assert values["VITE_PUBLIC_DEMO_PASSWORD"] == ""
    assert values["VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS"] == ""
    assert "qms_dev_2026" not in ENV_EXAMPLE_PATH.read_text()

    gitignore = (ROOT / ".gitignore").read_text().splitlines()
    env_pattern = gitignore.index(".env.*")
    assert gitignore[env_pattern + 1 : env_pattern + 4] == [
        "!.env.example",
        "!.env.production.example",
        "backups/",
    ]


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
def test_production_compose_quiet_validation_prints_no_resolved_values(tmp_path):
    repo, _values = _temporary_render_repo(tmp_path)
    result = subprocess.run(
        [str(repo / "scripts" / PRODUCTION_COMPOSE_SCRIPT.name), "config", "--quiet"],
        cwd=tmp_path,
        env=os.environ.copy(),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, "quiet Compose validation failed"
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
def test_rendered_production_compose_contract(tmp_path):
    rendered, render_root, example = _render_compose(tmp_path)
    services = rendered["services"]

    assert rendered["name"] == "openqms"
    assert set(services) == EXPECTED_SERVICES
    assert set(rendered["volumes"]) == {
        "clamav_definitions",
        "pgdata_prod",
        "neo4j_data_prod",
        "caddy_data",
        "caddy_config",
    }
    assert rendered["networks"]["openqms_internal"]["ipam"]["config"] == [
        {"subnet": "172.30.0.0/24"}
    ]

    assert services["backend"]["mem_limit"] == "2147483648"
    assert services["backend"]["pids_limit"] == 256
    assert services["backend"]["tmpfs"] == ["/tmp:size=268435456,mode=1777,nosuid,nodev"]
    assert services["backend"]["command"] == [
        "uvicorn",
        "app.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--limit-concurrency=128",
        "--proxy-headers",
        "--forwarded-allow-ips=172.30.0.10",
    ]
    assert services["graph-worker"]["command"] == [
        "python",
        "-m",
        "app.services.graph_sync_worker",
    ]
    assert services["backend"]["image"] == services["graph-worker"]["image"]
    assert "build" not in services["graph-worker"]
    assert "PIP_INDEX_URL" not in services["graph-worker"]
    assert services["backend"]["build"]["args"] == {
        "RELEASE_SHA": RELEASE_SHA,
        "OPENQMS_BUILD_PROFILE": "production",
        "PIP_INDEX_URL": "https://pypi.org/simple",
    }
    assert Path(services["backend"]["build"]["context"]) == render_root / "backend"
    assert Path(services["web"]["build"]["context"]) == render_root
    assert services["web"]["build"]["dockerfile"] == "frontend/Dockerfile.prod"
    assert services["web"]["build"]["args"] == {
        "RELEASE_SHA": RELEASE_SHA,
        "VITE_A7S_ENABLED": "false",
        "VITE_PUBLIC_DEMO_ENABLED": "false",
        "VITE_PUBLIC_DEMO_PASSWORD": "",
        "VITE_PUBLIC_DEMO_USERNAME": "",
        "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS": "",
    }
    assert services["web"]["environment"] == {
        "SITE_ADDRESS": "qms.example.test",
        "TAILSCALE_IP": "100.64.0.10",
    }

    _assert_exact_environment(
        services["db"]["environment"],
        {
            "POSTGRES_USER": example["POSTGRES_USER"],
            "POSTGRES_PASSWORD": example["POSTGRES_PASSWORD"],
            "POSTGRES_DB": example["POSTGRES_DB"],
        },
    )
    _assert_exact_environment(
        services["redis"]["environment"],
        {"REDIS_PASSWORD": example["REDIS_PASSWORD"]},
    )
    _assert_exact_environment(
        services["neo4j"]["environment"],
        {
            "NEO4J_AUTH": f"{example['NEO4J_USER']}/{example['NEO4J_PASSWORD']}",
            "NEO4J_server_memory_pagecache_size": "128M",
            "NEO4J_server_memory_heap_initial__size": "256M",
            "NEO4J_server_memory_heap_max__size": "512M",
        },
    )
    backend_environment_keys = (
        "DATABASE_URL",
        "REDIS_URL",
        "SECRET_KEY",
        "ACCESS_TOKEN_EXPIRE_MINUTES",
        "REFRESH_TOKEN_EXPIRE_DAYS",
        "ALGORITHM",
        "NEO4J_URI",
        "NEO4J_USER",
        "NEO4J_PASSWORD",
        "NEO4J_DATABASE",
        "GRAPH_REPOSITORY",
        "TENANT_MODE",
        "E2E_MODE",
        "DEMO_ACCOUNT_MODE",
        "ERP_ALLOWED_ORIGINS",
        "MES_ALLOWED_ORIGINS",
    )
    token = hmac.digest(example["SECRET_KEY"].encode(), b"openqms/model-relay/production", "sha256").hex()
    relay = services["model-relay"]
    assert relay["environment"] == {"MODEL_RELAY_TOKEN": token}
    assert set(relay["networks"]) == {"model", "model_egress"}
    assert rendered["networks"]["model"]["internal"]
    assert {m["source"] for m in relay["volumes"] if m["read_only"]} == {
        str(render_root / "deploy/model-relay.py"), "/etc/openqms/model-relay/production"
    }
    _assert_exact_environment(
        services["backend"]["environment"],
        {key: example[key] for key in backend_environment_keys} | {
            "OPENQMS_PROFILE": "production", "RISK_ENCRYPTION_KEY": example.get("RISK_ENCRYPTION_KEY", ""),
            "AI_RELAY_ONLY": "true", "AGENT_TASK_ATTACHMENT_CLAMAV_HOST": "clamav",
        } | _relay_settings(token),
    )
    worker_environment_keys = (
        "DATABASE_URL",
        "SECRET_KEY",
        "NEO4J_URI",
        "NEO4J_USER",
        "NEO4J_PASSWORD",
        "NEO4J_DATABASE",
        "GRAPH_REPOSITORY",
        "TENANT_MODE",
        "E2E_MODE",
    )
    _assert_exact_environment(
        services["graph-worker"]["environment"],
        {key: example[key] for key in worker_environment_keys} | {"OPENQMS_PROFILE": "production"},
    )
    assert services["backend"]["environment"]["E2E_MODE"] == "false"
    assert services["backend"]["environment"]["TENANT_MODE"] == "single"
    assert services["backend"]["environment"]["ALGORITHM"] == "HS256"
    assert services["graph-worker"]["environment"]["E2E_MODE"] == "false"
    assert services["graph-worker"]["environment"]["TENANT_MODE"] == "single"
    _assert_healthy_dependencies(
        {k: v for k, v in services["backend"]["depends_on"].items() if k != "clamav"},
        {"db", "redis", "neo4j", "model-relay"}
    )
    assert services["backend"]["depends_on"]["clamav"]["condition"] == "service_started"
    assert rendered["networks"]["scan"]["internal"]
    assert {name for name, svc in services.items() if "scan" in svc["networks"]} == {"backend", "clamav"}
    assert set(services["clamav"]["networks"]) == {"scan", "scan_updates"}
    scanner_probe = services["clamav"]["healthcheck"]["test"]
    assert scanner_probe[0] == "CMD-SHELL"
    assert "127.0.0.1 3310" in scanner_probe[1] and "PONG" in scanner_probe[1]
    _assert_healthy_dependencies(
        services["graph-worker"]["depends_on"], {"db", "neo4j"}
    )
    _assert_healthy_dependencies(services["web"]["depends_on"], {"backend"})

    expected_ports = {
        "db": [
            {
                "host_ip": "127.0.0.1",
                "mode": "ingress",
                "protocol": "tcp",
                "published": "5432",
                "target": 5432,
            }
        ],
        "web": [
            {"mode": "ingress", "protocol": "tcp", "published": "80", "target": 80},
            {"mode": "ingress", "protocol": "tcp", "published": "443", "target": 443},
        ],
    }
    assert services["db"]["ports"] == expected_ports["db"]
    assert services["web"]["ports"] == expected_ports["web"]
    for service in EXPECTED_SERVICES - {"db", "web"}:
        assert not services[service].get("ports")

    for service, address in EXPECTED_IPS.items():
        assert services[service]["networks"]["openqms_internal"]["ipv4_address"] == address
        assert services[service]["restart"] == "unless-stopped"
        assert services[service]["logging"] == {
            "driver": "json-file",
            "options": {"max-file": "3", "max-size": "10m"},
        }
        for mount in services[service].get("volumes", []):
            assert mount["type"] == "volume"

    for service in ("db", "redis", "neo4j", "backend", "web"):
        healthcheck = services[service]["healthcheck"]
        assert healthcheck["interval"]
        assert healthcheck["timeout"]
        assert healthcheck["retries"] > 0
        assert healthcheck["test"]
    redis_command = " ".join(services["redis"]["command"])
    assert "--requirepass" not in redis_command
    assert "REQUIRED_GENERATED_ON_SERVER" not in redis_command
    assert "mktemp /tmp/openqms-redis." in redis_command
    assert "chmod 600" in redis_command
    assert 'redis-server "$$config"' in redis_command

    redis_health = " ".join(services["redis"]["healthcheck"]["test"])
    assert "$REDIS_PASSWORD" in redis_health
    assert "REDISCLI_AUTH=" in redis_health
    assert "redis-cli -a" not in redis_health
    assert "redis-cli -p" not in redis_health
    assert "REQUIRED_GENERATED_ON_SERVER" not in redis_health
    assert "$POSTGRES_USER" in " ".join(services["db"]["healthcheck"]["test"])
    assert "$POSTGRES_DB" in " ".join(services["db"]["healthcheck"]["test"])

    neo4j_health = services["neo4j"]["healthcheck"]["test"]
    assert neo4j_health[0] == "CMD-SHELL"
    neo4j_health_command = " ".join(neo4j_health[1:])
    assert "NEO4J_USERNAME=" in neo4j_health_command
    assert "NEO4J_PASSWORD=" in neo4j_health_command
    assert "$${NEO4J_AUTH%%/*}" in neo4j_health_command
    assert "$${NEO4J_AUTH#*/}" in neo4j_health_command
    assert " -p " not in f" {neo4j_health_command} "
    assert "--password" not in neo4j_health_command
    assert "REQUIRED_GENERATED_ON_SERVER" not in neo4j_health_command

    assert "127.0.0.1:8000/api/health" in " ".join(
        services["backend"]["healthcheck"]["test"]
    )
    assert services["web"]["healthcheck"]["test"] == [
        "CMD",
        "wget",
        "--no-verbose",
        "--tries=1",
        "--spider",
        "http://127.0.0.1:8080/api/health",
    ]


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
@pytest.mark.parametrize("configured", [None, "true", "false"])
def test_analytics_build_opt_in_only_comes_from_production_file(tmp_path, configured):
    repo, _ = _temporary_render_repo(tmp_path)
    path = repo / ".env.production"
    setting = f"VITE_A7S_ENABLED={configured}\n" if configured else ""
    path.write_text(path.read_text().replace("VITE_A7S_ENABLED=false\n", setting))
    result = subprocess.run(
        [str(repo / "scripts" / PRODUCTION_COMPOSE_SCRIPT.name), "config", "--format", "json"],
        cwd=tmp_path,
        env={**os.environ, "VITE_A7S_ENABLED": "false" if configured == "true" else "true"},
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    services = json.loads(result.stdout)["services"]
    assert services["web"]["build"]["args"]["VITE_A7S_ENABLED"] == (configured or "false")
    assert all("VITE_A7S_ENABLED" not in service.get("environment", {}) for service in services.values())


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
def test_rendered_web_build_uses_optional_public_accounts_from_file(tmp_path):
    repo, _values = _temporary_render_repo(tmp_path)
    accounts = json.dumps([
        {"username": "engineer", "password": "public-engineer-sentinel"},
        {"username": "manager", "password": "public-manager-sentinel"},
    ], separators=(",", ":"))
    env_file = repo / ".env.production"
    source = env_file.read_text()
    marker = "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=\n"
    assert source.count(marker) == 1
    env_file.write_text(source.replace(marker, f"VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS={accounts}\n"))

    result = subprocess.run(
        [str(repo / "scripts" / PRODUCTION_COMPOSE_SCRIPT.name), "config", "--format", "json"],
        cwd=tmp_path,
        env={**os.environ, "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS": "ambient-stale-value"},
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, "optional demo Compose render failed"
    rendered = json.loads(result.stdout)
    assert rendered["services"]["web"]["build"]["args"]["VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS"] == accounts


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
def test_rendered_compose_ignores_ambient_test_credentials(tmp_path, monkeypatch):
    ambient_database_url = "postgresql+asyncpg://test:test@localhost:5432/qms_test"
    ambient_secret = "ambient-test-secret"
    monkeypatch.setenv("DATABASE_URL", ambient_database_url)
    monkeypatch.setenv("SECRET_KEY", ambient_secret)
    monkeypatch.setenv("POSTGRES_PASSWORD", ambient_secret)
    monkeypatch.setenv("REDIS_PASSWORD", ambient_secret)
    monkeypatch.setenv("NEO4J_PASSWORD", ambient_secret)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "attacker-project")
    monkeypatch.setenv("COMPOSE_FILE", "/tmp/attacker-compose.yml")
    monkeypatch.setenv("COMPOSE_ENV_FILES", "/tmp/attacker.env")
    monkeypatch.setenv("OPENQMS_ENV_FILE", "/tmp/attacker-production.env")

    rendered, _render_root, example = _render_compose(tmp_path)
    services = rendered["services"]

    assert rendered["name"] == "openqms"
    assert services["backend"]["environment"]["DATABASE_URL"] == example["DATABASE_URL"]
    assert services["graph-worker"]["environment"]["DATABASE_URL"] == example["DATABASE_URL"]
    assert services["backend"]["environment"]["SECRET_KEY"] == example["SECRET_KEY"]
    assert services["graph-worker"]["environment"]["SECRET_KEY"] == example["SECRET_KEY"]
    assert services["db"]["environment"]["POSTGRES_PASSWORD"] == example["POSTGRES_PASSWORD"]
    rendered_environments = json.dumps(
        {name: service.get("environment", {}) for name, service in services.items()}
    )
    assert ambient_database_url not in rendered_environments
    assert ambient_secret not in rendered_environments


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
@pytest.mark.parametrize('policy', [None, '', '{"https://erp.factory.example":["10.20.30.15/32"]}'])
def test_local_compose_passes_optional_erp_policy_only_to_backend(tmp_path, policy):
    envfile = tmp_path / 'synthetic.env'
    envfile.write_text('' if policy is None else f'ERP_ALLOWED_ORIGINS={policy}\nMES_ALLOWED_ORIGINS={policy}\n')
    environment = {key: value for key,value in os.environ.items() if key in ('PATH','HOME','DOCKER_HOST','DOCKER_CONTEXT')}
    environment['AGENT_ATTACHMENT_BROWSER_NONCE'] = 'synthetic-config-only-nonce'
    result = subprocess.run(['docker','compose','--project-directory',str(ROOT),'--env-file',str(envfile),
        '-f',str(ROOT / 'docker-compose.yml'),'--profile','redis','config','--format','json'],
        env=environment,capture_output=True,text=True,timeout=15)
    assert result.returncode == 0
    services = json.loads(result.stdout)['services']
    assert services['backend']['environment']['ERP_ALLOWED_ORIGINS'] == (policy or '{}')
    assert 'ERP_ALLOWED_ORIGINS' not in services['graph-worker']['environment']
    assert services['backend']['environment']['MES_ALLOWED_ORIGINS'] == (policy or '{}')
    assert 'MES_ALLOWED_ORIGINS' not in services['graph-worker']['environment']
    for name in ('db', 'redis', 'neo4j', 'ollama', 'backend', 'frontend'):
        for port in services[name].get('ports', []):
            assert port['host_ip'] == '127.0.0.1'


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose CLI unavailable")
def test_development_credentials_are_private_unique_and_isolated_from_e2e(tmp_path):
    import sys

    init = [sys.executable, str(ROOT / "scripts/init-dev-env.py")]
    env_file = tmp_path / ".env"
    subprocess.run(init, cwd=tmp_path, check=True)
    original = env_file.read_text()
    assert env_file.stat().st_mode & 0o077 == 0
    assert subprocess.run(init, cwd=tmp_path).returncode != 0
    assert env_file.read_text() == original
    values = dict(item.split("=", 1) for item in original.splitlines())
    assert len(set(values.values())) == 4
    assert all(re.fullmatch("[a-f0-9]{64}", v) for v in values.values())
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(init, cwd=other, check=True)
    assert all(v not in (other / ".env").read_text() for v in values.values())

    def services(*extra):
        result = subprocess.run([
            "docker", "compose", "--env-file", str(env_file), "-f", str(ROOT / "docker-compose.yml"),
            *extra, "config", "--format", "json",
        ], env={k: os.environ[k] for k in ("HOME", "PATH") if k in os.environ},
            capture_output=True, text=True, timeout=15, check=True)
        return json.loads(result.stdout)["services"]

    assert "redis" not in services()
    dev = services("--profile", "redis")
    db = values["OPENQMS_DEV_POSTGRES_PASSWORD"]
    neo = values["OPENQMS_DEV_NEO4J_PASSWORD"]
    redis = values["OPENQMS_DEV_REDIS_PASSWORD"]
    assert dev["db"]["environment"]["POSTGRES_PASSWORD"] == db
    assert dev["neo4j"]["environment"]["NEO4J_AUTH"] == f"neo4j/{neo}"
    assert dev["redis"]["environment"]["REDISCLI_AUTH"] == redis
    assert "--requirepass" in dev["redis"]["command"][-1]
    assert dev["backend"]["environment"]["REDIS_URL"] == f"redis://:{redis}@redis:6379/0"
    for name in ("backend", "graph-worker"):
        cfg = dev[name]["environment"]
        assert cfg["SECRET_KEY"] == values["OPENQMS_DEV_SECRET_KEY"]
        assert cfg["DATABASE_URL"] == f"postgresql+asyncpg://qms:{db}@db:5432/qms"
        assert cfg["NEO4J_PASSWORD"] == neo
    e2e = services("-f", str(ROOT / "docker-compose.e2e.yml"), "--profile", "e2e", "--profile", "redis")
    assert e2e["db"]["environment"]["POSTGRES_PASSWORD"] in e2e["backend"]["environment"]["DATABASE_URL"]
    assert "REDISCLI_AUTH" not in e2e["redis"].get("environment", {})
    assert all(v not in json.dumps(e2e) for v in values.values())


@pytest.mark.skipif(not _compose_cli_available(), reason="Docker Compose is unavailable")
@pytest.mark.parametrize("keep_credentials", [False, True])
def test_postgres_compose_removes_neo4j_and_projection_secrets(tmp_path, keep_credentials):
    repo, values = _temporary_render_repo(tmp_path)
    shutil.copy2(ROOT / "docker-compose.postgres.yml", repo)
    values["GRAPH_REPOSITORY"] = "postgres"
    (repo / ".env.production").write_text("".join(
        f"{key}={value}\n" for key, value in values.items()
        if keep_credentials or not key.startswith("NEO4J_")
    ))
    result = subprocess.run(
        [str(repo / "scripts" / PRODUCTION_COMPOSE_SCRIPT.name), "config", "--format", "json"],
        env={**os.environ, "GRAPH_REPOSITORY": "neo4j", "NEO4J_PASSWORD": "ambient"},
        capture_output=True, text=True, check=True, timeout=30,
    )
    rendered = json.loads(result.stdout)
    assert set(rendered["services"]) == {"db", "redis", "model-relay", "backend", "web", "clamav"}
    assert "neo4j_data_prod" not in rendered["volumes"]
    backend = rendered["services"]["backend"]
    assert set(backend["depends_on"]) == {"db", "redis", "model-relay", "clamav"}
    assert backend["environment"]["GRAPH_REPOSITORY"] == "postgres"
    assert not any(k.startswith("NEO4J_") for k in backend["environment"])
