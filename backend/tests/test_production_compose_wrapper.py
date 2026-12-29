import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "production-compose.sh"
COMPOSE = ROOT / "docker-compose.prod.yml"
EXAMPLE = ROOT / ".env.production.example"

ENV_KEYS = (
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
    "VITE_PUBLIC_DEMO_ENABLED",
    "VITE_PUBLIC_DEMO_USERNAME",
    "VITE_PUBLIC_DEMO_PASSWORD",
)
REQUIRED_NONEMPTY_KEYS = set(ENV_KEYS) - {
    "LLM_PROVIDER",
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_BASE_URL",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_API_KEY",
    "EMBEDDING_MODEL",
    "EMBEDDING_BASE_URL",
}
POISON = "AMBIENT_POISON_MUST_NOT_REACH_DOCKER"
RELEASE_SHA = "0123456789abcdef0123456789abcdef01234567"
INTERNAL_STATE_KEYS = (
    "production_keys",
    "expected_database_url",
    "expected_redis_url",
    "line",
    "key",
    "value",
    "seen_var",
    "value_var",
    "seen_SECRET_KEY",
    "value_SECRET_KEY",
    "seen_E2E_MODE",
    "value_E2E_MODE",
)


def _require(condition: bool, fixed_message: str) -> None:
    if not condition:
        pytest.fail(fixed_message, pytrace=False)


def _valid_values() -> dict[str, str]:
    postgres_password = "a" * 48
    redis_password = "b" * 48
    neo4j_password = "c" * 48
    values = {
        "SITE_ADDRESS": "qms.example.test",
        "TAILSCALE_IP": "100.64.0.10",
        "POSTGRES_USER": "qms",
        "POSTGRES_PASSWORD": postgres_password,
        "POSTGRES_DB": "qms",
        "DATABASE_URL": (
            f"postgresql+asyncpg://qms:{postgres_password}@db:5432/qms"
        ),
        "REDIS_PASSWORD": redis_password,
        "REDIS_URL": f"redis://:{redis_password}@redis:6379/0",
        "NEO4J_USER": "neo4j",
        "NEO4J_PASSWORD": neo4j_password,
        "NEO4J_URI": "bolt://neo4j:7687",
        "NEO4J_DATABASE": "neo4j",
        "SECRET_KEY": "d" * 96,
        "ACCESS_TOKEN_EXPIRE_MINUTES": "120",
        "REFRESH_TOKEN_EXPIRE_DAYS": "7",
        "ALGORITHM": "HS256",
        "GRAPH_REPOSITORY": "neo4j",
        "TENANT_MODE": "single",
        "E2E_MODE": "false",
        "LLM_PROVIDER": "",
        "LLM_API_KEY": "",
        "LLM_MODEL": "",
        "LLM_BASE_URL": "",
        "EMBEDDING_PROVIDER": "",
        "EMBEDDING_API_KEY": "",
        "EMBEDDING_MODEL": "",
        "EMBEDDING_BASE_URL": "",
        "VITE_PUBLIC_DEMO_ENABLED": "true",
        "VITE_PUBLIC_DEMO_USERNAME": "viewer",
        "VITE_PUBLIC_DEMO_PASSWORD": "Viewer@2026",
    }
    assert set(values) == set(ENV_KEYS)
    return values


def _env_text(
    *,
    overrides: dict[str, str] | None = None,
    omit: set[str] | None = None,
    duplicate: str | None = None,
) -> str:
    values = _valid_values()
    values.update(overrides or {})
    omitted = omit or set()
    lines = [f"{key}={values[key]}" for key in ENV_KEYS if key not in omitted]
    if duplicate is not None:
        lines.append(f"{duplicate}={values[duplicate]}")
    return "# generated non-secret test environment\n" + "\n".join(lines) + "\n"


def _make_repo(
    tmp_path: Path, env_text: str, marker_text: str | None = RELEASE_SHA
) -> Path:
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(SCRIPT, scripts / SCRIPT.name)
    shutil.copy2(COMPOSE, repo / COMPOSE.name)
    (repo / ".env.production").write_text(env_text)
    if marker_text is not None:
        (repo / ".release-sha").write_text(marker_text + "\n")
    return repo


def _write_fake_docker(tmp_path: Path) -> tuple[Path, Path]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    capture = tmp_path / "docker-capture.json"
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

keys = os.environ["CHECK_ENV_KEYS"].split(",")
Path(os.environ["DOCKER_CAPTURE"]).write_text(json.dumps({
    "argv": sys.argv[1:],
    "present_keys": sorted(key for key in keys if key in os.environ),
    "poison_present": any(
        "POISON_MUST_NOT_REACH_DOCKER" in value
        for value in os.environ.values()
    ),
    "docker_host": os.environ.get("DOCKER_HOST"),
    "release_sha": os.environ.get("RELEASE_SHA"),
    "erp_allowed_origins": os.environ.get("ERP_ALLOWED_ORIGINS"),
    "mes_allowed_origins": os.environ.get("MES_ALLOWED_ORIGINS"),
}))
"""
    )
    docker.chmod(0o755)
    return fake_bin, capture


def _run_wrapper(
    tmp_path: Path,
    env_text: str,
    *arguments: str,
    bash_env: Path | None = None,
    extra_env: dict[str, str] | None = None,
    marker_text: str | None = RELEASE_SHA,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    repo = _make_repo(tmp_path, env_text, marker_text)
    fake_bin, capture = _write_fake_docker(tmp_path)
    checked_keys = (
        *ENV_KEYS,
        "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS",
        "DEMO_ACCOUNT_MODE",
        "COMPOSE_FILE",
        "COMPOSE_ENV_FILES",
        "COMPOSE_PROJECT_NAME",
        "OPENQMS_ENV_FILE",
        *INTERNAL_STATE_KEYS,
    )
    alternate_env = tmp_path / "must-not-be-used.env"
    alternate_env.write_text(_env_text(overrides={"SECRET_KEY": "e" * 96}))
    environment = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "OPENQMS_ENV_FILE": str(alternate_env),
        "DOCKER_CAPTURE": str(capture),
        "CHECK_ENV_KEYS": ",".join(checked_keys),
        "DOCKER_HOST": "unix:///tmp/non-secret-docker.sock",
        "COMPOSE_FILE": "/tmp/attacker-compose.yml",
        "COMPOSE_ENV_FILES": "/tmp/attacker.env",
        "COMPOSE_PROJECT_NAME": "attacker-project",
    }
    environment.update({key: f"{POISON}_{key}" for key in ENV_KEYS})
    environment.update(extra_env or {})
    if bash_env is not None:
        environment["BASH_ENV"] = str(bash_env)
    result = subprocess.run(
        ["bash", str(repo / "scripts" / SCRIPT.name), *arguments],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    return result, capture, repo


def test_production_compose_wrapper_is_executable_valid_and_non_sourcing():
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111 == 0o111
    source = SCRIPT.read_text()
    assert source.splitlines()[:3] == [
        "#!/usr/bin/env bash",
        "set +x",
        "set -euo pipefail",
    ]
    assert 'ENV_FILE=${OPENQMS_ENV_FILE' not in source
    assert "source " not in source
    assert "eval " not in source
    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        text=True,
        capture_output=True,
        check=False,
    )
    _require(result.returncode == 0, "wrapper syntax check failed")


def test_wrapper_uses_fixed_env_compose_and_project_arguments(tmp_path):
    result, capture, repo = _run_wrapper(
        tmp_path,
        _env_text(),
        "config",
        "--format",
        "json",
        extra_env={"RELEASE_SHA": f"{POISON}_RELEASE_SHA"},
    )

    _require(result.returncode == 0, "wrapper command failed")
    _require(result.stdout == "", "wrapper wrote unexpected stdout")
    _require(result.stderr == "", "wrapper wrote unexpected stderr")
    recorded = json.loads(capture.read_text())
    assert recorded["present_keys"] == []
    assert recorded["poison_present"] is False
    assert recorded["docker_host"] == "unix:///tmp/non-secret-docker.sock"
    assert recorded["release_sha"] == RELEASE_SHA
    assert recorded["argv"] == [
        "compose",
        "--project-name",
        "openqms",
        "--project-directory",
        str(repo),
        "--env-file",
        str(repo / ".env.production"),
        "-f",
        str(repo / "docker-compose.prod.yml"),
        "config",
        "--format",
        "json",
    ]


def test_optional_public_demo_accounts_come_only_from_file(tmp_path):
    optional_key = "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS"
    public_value = json.dumps([
        {"username": "engineer", "password": "public-test-value"},
        {"username": "manager", "password": "public-test-value"},
    ], separators=(",", ":"))
    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text() + f"{optional_key}={public_value}\n",
        "config",
        extra_env={optional_key: POISON, "DEMO_ACCOUNT_MODE": "public"},
    )

    _require(result.returncode == 0, "optional public demo config was rejected")
    recorded = json.loads(capture.read_text())
    _require(recorded["present_keys"] == [], "optional demo value leaked as ambient env")
    _require(recorded["poison_present"] is False, "ambient demo value reached Docker")
    _require(public_value not in result.stdout + result.stderr, "public demo value printed")


def test_production_cannot_opt_into_preview_accounts(tmp_path):
    result, capture, _repo = _run_wrapper(tmp_path, _env_text() + "DEMO_ACCOUNT_MODE=preview\n", "config")
    _require(result.returncode != 0, "preview account mode accepted")
    _require(not capture.exists(), "Docker called after invalid demo mode")


@pytest.mark.parametrize("value", ["", "1", "TRUE", "true # opt-in"])
def test_analytics_flag_rejects_non_boolean_values(tmp_path, value):
    result, capture, _ = _run_wrapper(tmp_path, _env_text() + f"VITE_A7S_ENABLED={value}\n", "config")
    assert result.returncode != 0
    assert "invalid VITE_A7S_ENABLED" in result.stderr
    assert not capture.exists()


def test_optional_public_demo_accounts_reject_duplicate_key(tmp_path):
    key = "VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS"
    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text() + f"{key}=[]\n{key}=[]\n",
        "config",
    )

    _require(result.returncode != 0, "duplicate optional demo key was accepted")
    _require(not capture.exists(), "Docker was called after duplicate demo key")
    _require(result.stderr == "error: duplicate production environment key\n", "duplicate error category invalid")


def test_missing_secret_cannot_use_ambient_validator_state(tmp_path):
    forged_secret = "e" * 96
    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text(omit={"SECRET_KEY"}),
        "config",
        extra_env={
            "seen_SECRET_KEY": "1",
            "value_SECRET_KEY": forged_secret,
        },
    )

    _require(result.returncode != 0, "ambient validator state bypassed missing key")
    assert not capture.exists()
    _require(result.stdout == "", "state-poison rejection wrote stdout")
    _require(
        result.stderr == "error: production environment is incomplete\n",
        "state-poison rejection category invalid",
    )
    _require(
        forged_secret not in result.stdout + result.stderr,
        "forged validator value leaked",
    )


@pytest.mark.parametrize(
    "unknown_key",
    ("production_keys", "seen_SECRET_KEY", "value_SECRET_KEY", "OTHER_VALID_KEY"),
    ids=("array-name", "seen-state", "value-state", "other-valid-key"),
)
def test_wrapper_rejects_unknown_and_internal_dotenv_keys(tmp_path, unknown_key):
    poisoned_value = "INTERNAL_KEY_POISON_MUST_NOT_REACH_DOCKER"
    env_text = _env_text() + f"{unknown_key}={poisoned_value}\n"

    result, capture, _repo = _run_wrapper(tmp_path, env_text, "config")

    _require(result.returncode != 0, "wrapper accepted unknown dotenv key")
    assert not capture.exists()
    _require(result.stdout == "", "unknown-key rejection wrote stdout")
    _require(
        result.stderr == "error: unknown production environment key\n",
        "unknown-key rejection category invalid",
    )
    _require(
        poisoned_value not in result.stdout + result.stderr,
        "unknown dotenv value leaked",
    )


def test_ambient_internal_state_cannot_affect_or_leak_from_valid_file(tmp_path):
    internal_poison = "INTERNAL_STATE_POISON_MUST_NOT_REACH_DOCKER"
    ambient_state = {key: f"{internal_poison}_{key}" for key in INTERNAL_STATE_KEYS}
    ambient_state.update(
        {
            "seen_SECRET_KEY": "0",
            "value_SECRET_KEY": "f" * 96,
            "seen_E2E_MODE": "1",
            "value_E2E_MODE": "true",
        }
    )

    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text(),
        "config",
        extra_env=ambient_state,
    )

    _require(result.returncode == 0, "valid file was affected by ambient state")
    recorded = json.loads(capture.read_text())
    assert recorded["present_keys"] == []
    assert recorded["poison_present"] is False
    _require(
        internal_poison not in result.stdout + result.stderr,
        "ambient internal state leaked to output",
    )


def test_wrapper_forwards_subcommand_arguments_exactly(tmp_path):
    forwarded = ("config", "--services", "value with spaces", "--quiet")

    result, capture, _repo = _run_wrapper(tmp_path, _env_text(), *forwarded)

    _require(result.returncode == 0, "wrapper command failed")
    recorded = json.loads(capture.read_text())
    assert recorded["argv"][-len(forwarded) :] == list(forwarded)


@pytest.mark.parametrize(
    "option",
    ["-f", "--file", "--env-file", "--project-name", "--project-directory"],
)
def test_wrapper_rejects_compose_root_option_as_first_argument(tmp_path, option):
    result, capture, _repo = _run_wrapper(
        tmp_path, _env_text(), option, "/tmp/attacker"
    )

    assert result.returncode != 0
    assert not capture.exists()
    _require(result.stdout == "", "root-option rejection wrote stdout")
    _require(
        result.stderr == "error: invalid Compose subcommand\n",
        "root-option rejection category invalid",
    )


def test_wrapper_requires_compose_subcommand(tmp_path):
    result, capture, _repo = _run_wrapper(tmp_path, _env_text())

    assert result.returncode != 0
    assert not capture.exists()
    _require(result.stdout == "", "missing-subcommand rejection wrote stdout")
    _require(
        result.stderr == "error: Compose subcommand is required\n",
        "missing-subcommand category invalid",
    )


@pytest.mark.parametrize(
    ("env_text", "expected_error"),
    [
        (
            _env_text(overrides={"LLM_API_KEY": "must-stay-off-app"}),
            "error: move direct AI settings to the protected model relay\n",
        ),
        (_env_text(omit={"SECRET_KEY"}), "error: production environment is incomplete\n"),
        (
            _env_text(duplicate="SECRET_KEY"),
            "error: duplicate production environment key\n",
        ),
        (
            _env_text(overrides={"SITE_ADDRESS": ""}),
            "error: required production environment value is empty\n",
        ),
        (
            _env_text(overrides={"SECRET_KEY": "REQUIRED_GENERATED_ON_SERVER"}),
            "error: invalid production secret\n",
        ),
        (
            _env_text(overrides={"POSTGRES_PASSWORD": "A" * 48}),
            "error: invalid production secret\n",
        ),
        (
            _env_text(overrides={"DATABASE_URL": "postgresql+asyncpg://invalid"}),
            "error: invalid internal database URL\n",
        ),
        (
            _env_text(overrides={"REDIS_URL": "redis://invalid"}),
            "error: invalid internal Redis URL\n",
        ),
        (
            _env_text(overrides={"VITE_PUBLIC_DEMO_PASSWORD": "${SECRET_KEY}"}),
            "error: production environment interpolation is not allowed\n",
        ),
    ],
    ids=(
        "direct-ai-credential",
        "missing-required-key",
        "duplicate-required-key",
        "empty-runtime-value",
        "placeholder-secret",
        "invalid-password-format",
        "database-url-mismatch",
        "redis-url-mismatch",
        "compose-interpolation",
    ),
)
def test_wrapper_rejects_invalid_production_environment(
    tmp_path, env_text, expected_error
):
    result, capture, _repo = _run_wrapper(tmp_path, env_text, "config")

    _require(
        result.returncode != 0,
        "wrapper accepted invalid production environment",
    )
    assert not capture.exists()
    _require(result.stdout == "", "invalid environment wrote stdout")
    _require(result.stderr == expected_error, "environment error category invalid")
    _require(POISON not in result.stdout + result.stderr, "ambient poison leaked")


@pytest.mark.parametrize(
    ("key", "invalid_value", "expected_error"),
    [
        ("E2E_MODE", "true", "error: invalid E2E_MODE\n"),
        ("E2E_MODE", "1", "error: invalid E2E_MODE\n"),
        ("E2E_MODE", "False", "error: invalid E2E_MODE\n"),
        ("TENANT_MODE", "dev", "error: invalid TENANT_MODE\n"),
        ("TENANT_MODE", "production", "error: invalid TENANT_MODE\n"),
        ("TENANT_MODE", "other", "error: invalid TENANT_MODE\n"),
        ("ALGORITHM", "HS384", "error: invalid ALGORITHM\n"),
        ("ALGORITHM", "none", "error: invalid ALGORITHM\n"),
        ("ALGORITHM", "", "error: invalid ALGORITHM\n"),
        ("GRAPH_REPOSITORY", "postgre", "error: invalid GRAPH_REPOSITORY\n"),
    ],
    ids=(
        "e2e-true",
        "e2e-one",
        "e2e-noncanonical-false",
        "tenant-dev",
        "tenant-production",
        "tenant-other",
        "algorithm-hs384",
        "algorithm-none",
        "algorithm-empty",
        "graph-typo",
    ),
)
def test_wrapper_rejects_unsafe_production_modes(
    tmp_path, key, invalid_value, expected_error
):
    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text(overrides={key: invalid_value}),
        "config",
    )

    _require(result.returncode != 0, "wrapper accepted unsafe production mode")
    assert not capture.exists()
    _require(result.stdout == "", "unsafe-mode rejection wrote stdout")
    _require(result.stderr == expected_error, "unsafe-mode error category invalid")


def test_wrapper_rejects_example_placeholders_before_docker(tmp_path):
    result, capture, _repo = _run_wrapper(
        tmp_path, EXAMPLE.read_text(), "config", "--format", "json"
    )

    assert result.returncode != 0
    assert not capture.exists()
    _require(result.stdout == "", "placeholder rejection wrote stdout")
    _require(
        result.stderr == "error: invalid production secret\n",
        "placeholder rejection category invalid",
    )


def test_wrapper_rejects_invalid_dotenv_key_without_printing_value(tmp_path):
    secret_sentinel = "VALUE_MUST_NOT_BE_PRINTED"
    env_text = _env_text() + f"INVALID-KEY={secret_sentinel}\n"

    result, capture, _repo = _run_wrapper(tmp_path, env_text, "config")

    assert result.returncode != 0
    assert not capture.exists()
    _require(result.stdout == "", "invalid env file wrote stdout")
    _require(
        result.stderr == "error: invalid production environment key\n",
        "invalid-key error category invalid",
    )
    _require(
        secret_sentinel not in result.stdout + result.stderr,
        "invalid env value leaked to output",
    )


@pytest.mark.parametrize(
    ("marker_text", "expected_error"),
    [
        (None, "error: release marker is not readable\n"),
        ("", "error: invalid release marker\n"),
        ("A" * 40, "error: invalid release marker\n"),
        ("a" * 39, "error: invalid release marker\n"),
        ("a" * 41, "error: invalid release marker\n"),
        ("a" * 40 + "\nextra", "error: invalid release marker\n"),
    ],
    ids=("missing", "empty", "uppercase", "short", "long", "multiline"),
)
def test_wrapper_rejects_missing_or_invalid_release_marker_before_docker(
    tmp_path, marker_text, expected_error
):
    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text(),
        "config",
        marker_text=marker_text,
        extra_env={"RELEASE_SHA": f"{POISON}_RELEASE_SHA"},
    )

    assert result.returncode != 0
    assert not capture.exists()
    _require(result.stdout == "", "release-marker rejection wrote stdout")
    _require(result.stderr == expected_error, "release-marker error category changed")
    _require(POISON not in result.stdout + result.stderr, "ambient release SHA leaked")


def test_wrapper_requires_repo_env_file_with_fixed_error(tmp_path):
    repo = _make_repo(tmp_path, _env_text())
    (repo / ".env.production").unlink()
    fake_bin, capture = _write_fake_docker(tmp_path)
    environment = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "DOCKER_CAPTURE": str(capture),
        "CHECK_ENV_KEYS": ",".join(ENV_KEYS),
    }

    result = subprocess.run(
        ["bash", str(repo / "scripts" / SCRIPT.name), "config"],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )

    assert result.returncode != 0
    assert not capture.exists()
    _require(result.stdout == "", "missing env file wrote stdout")
    _require(
        result.stderr == "error: production environment file is not readable\n",
        "missing-env error category invalid",
    )


def test_wrapper_disables_inherited_xtrace_before_parsing_values(tmp_path):
    secret_sentinel = "e" * 96
    bash_env = tmp_path / "bash-env"
    bash_env.write_text("set -x\n")

    result, capture, _repo = _run_wrapper(
        tmp_path,
        _env_text(overrides={"SECRET_KEY": secret_sentinel}),
        "config",
        bash_env=bash_env,
    )

    _require(result.returncode == 0, "xtrace wrapper command failed")
    assert capture.exists()
    _require(
        secret_sentinel not in result.stdout + result.stderr,
        "wrapper env value leaked under xtrace",
    )
    _require(
        POISON not in result.stdout + result.stderr,
        "ambient poison leaked under xtrace",
    )


@pytest.mark.parametrize("policy", [None, '{"https://erp.internal":["10.20.0.10/32"]}'])
def test_optional_erp_policy_is_file_controlled_with_closed_legacy_default(tmp_path, policy):
    text = _env_text()
    if policy is not None:
        text += f"ERP_ALLOWED_ORIGINS={policy}\nMES_ALLOWED_ORIGINS={policy}\n"
    result, capture, _ = _run_wrapper(tmp_path, text, "config", extra_env={"ERP_ALLOWED_ORIGINS": POISON, "MES_ALLOWED_ORIGINS": POISON})
    assert result.returncode == 0
    recorded = json.loads(capture.read_text())
    assert recorded["erp_allowed_origins"] == (policy if policy is not None else "{}")
    assert recorded["mes_allowed_origins"] == (policy if policy is not None else "{}")
    assert recorded["poison_present"] is False
    assert result.stdout == result.stderr == ""
