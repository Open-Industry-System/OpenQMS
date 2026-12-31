"""Run the approved module acceptance cases against isolated test environments."""

from __future__ import annotations

import argparse
from http.client import HTTPException
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
AGENT_ROOT = ROOT
COLLECTION_DB = "postgresql+asyncpg://qms:collection@127.0.0.1:1/openqms_collection_test"
LAYERS = ("backend", "frontend", "browser")
AGENT_BROWSER = "tests/e2e/test_quality_agent_product_browser.py"
AGENT_BACKEND = "tests/quality_agent_gates"
AGENT_FRONTEND = (
    "src/components/agent/AssistantChat.test.tsx",
    "src/components/agent/AgentSidebar.test.tsx",
    "src/components/agent/PfmeaImpactPanel.test.tsx",
    "src/api/pfmeaImpact.test.ts",
    "src/components/agent/AgentInvestigationDrafts.gate.test.tsx",
    "src/components/capa/R6ReportAssistant.test.tsx",
)


@dataclass(frozen=True)
class ModuleGate:
    backend: tuple[str, ...]
    browser: tuple[str, ...]
    frontend: tuple[str, ...] = ()
    seed: str | None = None


def module(name: str, backend: str, *, seed: bool = False, frontend: tuple[str, ...] = ()) -> ModuleGate:
    return ModuleGate(
        (f"tests/{backend}",),
        (f"{name}-gates.spec.ts",),
        frontend,
        f"tests.{backend}.seed_browser" if seed else None,
    )


MODULES = {
    "dfmea": ModuleGate(
        ("tests/fmea/test_dfmea_*_contract.py",),
        ("dfmea-resubmit.spec.ts", "dfmea-result-file.spec.ts"),
        ("src/utils/dfmeaScores.contract.test.ts", "src/pages/planning/fmea/dfmeaChains.contract.test.tsx"),
    ),
    "pfmea": ModuleGate(
        ("tests/fmea/test_pfmea_*.py", "tests/fmea/test_fmea_impact_projection.py"),
        ("pfmea-gates.spec.ts",),
        ("src/utils/pfmeaScores.contract.test.ts", "src/pages/planning/fmea/pfmeaChains.contract.test.tsx",
         "src/pages/planning/fmea/FMEAListPage.test.tsx",
         "src/pages/planning/fmea/FMEAEditorPage.test.tsx", "src/utils/fmeaError.test.ts",
         "src/components/agent/AgentPFMEADrafts.gate.test.tsx"),
    ),
    "control-plan": module("control-plan", "control_plan", frontend=(
        "src/pages/planning/control-plan/controlPlanMeasurement.contract.test.tsx",
    )),
    "msa": module("msa", "msa"),
    "spc": module("spc", "spc"),
    "ppap": module("ppap", "ppap"),
    "apqp": module("apqp", "apqp"),
    "supplier": module("supplier", "supplier"),
    "supplier-risk": module("supplier-risk", "supplier_risk"),
    "iqc": module("iqc", "iqc_gates", frontend=("src/pages/iqc/IqcInvestigationDrawer.test.tsx",)),
    "scar": module("scar", "scar_gates", frontend=("src/components/agent/AgentSCARDrafts.gate.test.tsx",)),
    "complaint-rma": module("complaint-rma", "complaint_rma_gates", seed=True),
    "customer-audit": module("customer-audit", "customer_audit_gates", seed=True),
    "capa-8d": ModuleGate(
        ("tests/capa_8d_gates", "tests/test_capa_draft_api.py", "tests/capa/test_r6_d5_corrections.py"),
        ("capa-8d-gates.spec.ts",),
        (
            "src/pages/capa/CAPADetailPage.r6.test.tsx", "src/components/capa/R6ReportAssistant.test.tsx",
            "src/components/capa/R6ResultPanel.test.tsx", "src/components/capa/D4VerificationCard.test.tsx",
            "src/components/capa/__tests__/D4VerificationCard.cause.test.tsx",
            "src/components/capa/CapaStageEvidence.test.tsx", "src/components/capa/D5MeasureCorrection.test.tsx",
            "src/components/capa/D4TextRedactionPreview.test.tsx", "src/api/capaD4TextPreview.test.ts",
            "src/components/capa/FmeaImpactCard.test.tsx",
        ),
        "tests.capa_8d_gates.seed_browser",
    ),
    "internal-audit": module("internal-audit", "internal_audit_gates", seed=True, frontend=(
        "src/pages/internalAudit/InternalAuditDetailPage.test.tsx",
    )),
    "quality-goal": module("quality-goal", "quality_goal_gates", seed=True),
    "management-review": module("management-review", "management_review_gates", seed=True),
    "quality-workbench": module("quality-workbench", "quality_workbench_gates", seed=True),
    "account-access": module("account-access", "account_access_gates", seed=True),
}


def run(args: list[str], cwd: Path, env: dict[str, str]) -> int:
    return subprocess.run(args, cwd=cwd, env=env, check=False).returncode


def test_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL", "EMBEDDING_PROVIDER"):
        env[key] = ""
    env.setdefault("SECRET_KEY", "module-gate-test-only")
    return env


def database_environment(
    key: str, collect: bool, *, backend: Path = ROOT / "backend", resource: str | None = None,
) -> dict[str, str]:
    env = test_environment()
    url = COLLECTION_DB if collect else env.get(key, "")
    if not url:
        raise ValueError(f"{key} is required for the migrated test database")
    if not urlsplit(url).path.rsplit("/", 1)[-1].endswith("_test"):
        raise ValueError(f"{key} must identify a dedicated database ending in _test")
    if resource:
        env["OPENQMS_TEST_RESOURCE_FILE"] = str(Path(resource).expanduser().resolve())
    env.update(DATABASE_URL=url, TEST_DATABASE_URL=url, TENANT_MODE="single")
    if not collect:
        verify_database(backend, env)
    return env


def verify_database(backend: Path, env: dict[str, str]) -> None:
    verification = (
        "import os\n"
        "from tests.ci.owned_resources import verify_owned_database, verify_owned_instance\n"
        "verify_owned_database(verify_owned_instance(os.environ))\n"
    )
    result = subprocess.run([sys.executable, "-c", verification], cwd=backend, env=env, capture_output=True)
    if result.returncode:
        raise ValueError("The module gate requires a reachable disposable PostgreSQL registration matching its test URL")


def backend_paths(gate: ModuleGate) -> list[str]:
    root = ROOT / "backend"
    paths = []
    for pattern in gate.backend:
        matches = sorted(root.glob(pattern))
        if not matches:
            raise ValueError(f"Missing backend gate path {pattern}")
        paths.extend(str(path.relative_to(root)) for path in matches)
    return paths


def backend_boundary_tests() -> tuple[str, ...]:
    rules = json.loads((ROOT / "scripts/backend-auto-acceptance.json").read_text())
    return tuple(sorted({rule["test_path"] for rule in rules.values()}))


def ci_backend_groups() -> dict[str, tuple[str, ...]]:
    """Expand the same module targets into files for the CI execution manifest."""
    root = ROOT / "backend"
    paths = {name: backend_paths(gate) for name, gate in MODULES.items()}
    paths["agent"] = [AGENT_BACKEND]
    paths["internal-boundaries"] = backend_boundary_tests()
    groups = {}
    for name, targets in paths.items():
        files = set()
        for target in targets:
            path = root / target
            matches = sorted(path.rglob("test_*.py")) if path.is_dir() else [path]
            if not matches or not all(file.is_file() for file in matches):
                raise ValueError(f"Empty backend module gate: {name}/{target}")
            files.update(file.relative_to(root).as_posix() for file in matches)
        groups[name] = tuple(sorted(files))
    return groups


def browser_args(gate: ModuleGate, collect: bool) -> list[str]:
    return [
        "npx", "--no-install", "playwright", "test", "--project=chromium", "--retries=0",
        *(["--list"] if collect else []),
        *(f"e2e/specs/m1-core/{spec}" for spec in gate.browser),
    ]


def wait_for_browser_services() -> None:
    opener = build_opener(ProxyHandler({}))
    for url in ("http://127.0.0.1:8001/api/health", "http://127.0.0.1:5174"):
        deadline = monotonic() + 30
        while monotonic() < deadline:
            try:
                with opener.open(url, timeout=2) as response:
                    if response.status == 200:
                        break
            except (OSError, HTTPException):
                sleep(0.25)
        else:
            raise ValueError(f"Module browser service did not become ready at {url}")


def run_browser(gate: ModuleGate, collect: bool, project: str) -> int:
    env = test_environment()
    frontend = ROOT / "frontend"
    if collect:
        return run(browser_args(gate, collect=True), frontend, env)

    env["OPENQMS_E2E_TOKEN"] = secrets.token_hex(32)
    env["E2E_API_BASE_URL"] = "http://127.0.0.1:8001/api"
    # Supplier admission and the risk dashboard also submit PPAP evidence.
    needs_scanner = gate in (MODULES["ppap"], MODULES["supplier"], MODULES["supplier-risk"])
    make = ["make", f"E2E_PROJECT={project}", f"E2E_PPAP_SCAN={int(needs_scanner)}"]
    result = 1
    try:
        result = run([*make, "e2e-up"], ROOT, env)
        if not result:
            extra_seed = [f"E2E_GATE_SEED={gate.seed}"] if gate.seed else []
            result = run([*make, *extra_seed, "e2e-seed"], ROOT, env)
        if not result:
            wait_for_browser_services()
            result = run(browser_args(gate, collect=False), frontend, env)
    finally:
        cleanup = run([*make, "e2e-down"], ROOT, env)
    return result or cleanup


def run_agent(layer: str, collect: bool) -> int:
    root = Path(os.environ.get("AGENT_GATE_ROOT", str(AGENT_ROOT))).expanduser().resolve()
    if layer == "frontend":
        return run_frontend(root, AGENT_FRONTEND, collect)
    key = "AGENT_TEST_DATABASE_URL" if os.environ.get("AGENT_TEST_DATABASE_URL") else "TEST_DATABASE_URL"
    resource = os.environ.get("AGENT_TEST_RESOURCE_FILE") or os.environ.get("OPENQMS_TEST_RESOURCE_FILE")
    env = database_environment(key, collect, backend=root / "backend", resource=resource)
    if layer == "browser" and not collect:
        if not resource:
            raise ValueError("AGENT_TEST_RESOURCE_FILE is required for the owned Agent browser environment")
        env["OPENQMS_AGENT_PRODUCT_FULL"] = "1"
    target = AGENT_BACKEND if layer == "backend" else AGENT_BROWSER
    return run([sys.executable, "-m", "pytest", "-q", *(["--collect-only"] if collect else []), target],
               root / "backend", env)


def run_frontend(root: Path, paths: tuple[str, ...], collect: bool) -> int:
    args = ["npx", "--no-install", "vitest", "list" if collect else "run", *paths]
    return run(args, root / "frontend", test_environment())


def run_module(name: str, layer: str, collect: bool, browser_project: str) -> int:
    if name == "agent":
        return run_agent(layer, collect)
    gate = MODULES[name]
    if layer == "browser":
        return run_browser(gate, collect, browser_project)
    if layer == "frontend":
        return run_frontend(ROOT, gate.frontend, collect)
    env = database_environment("TEST_DATABASE_URL", collect)
    args = [sys.executable, "-m", "pytest", "-q", *(["--collect-only"] if collect else []), *backend_paths(gate)]
    return run(args, ROOT / "backend", env)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", action="append", choices=(*MODULES, "agent"), help="repeat to select modules")
    parser.add_argument("--layer", choices=(*LAYERS, "all"), default="all")
    parser.add_argument("--compose-browser", action="store_true", help="run the modules that use the Compose browser environment")
    parser.add_argument("--shard", metavar="INDEX/TOTAL", help="select a Compose browser shard, starting at 1")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect", action="store_true", help="collect cases only")
    mode.add_argument("--list", action="store_true", help="show the module and layer inventory")
    args = parser.parse_args()
    if args.shard is not None and not args.compose_browser:
        parser.error("--shard requires --compose-browser")
    if args.compose_browser:
        if args.module or args.layer != "all":
            parser.error("--compose-browser selects its own modules and layer")
        names, layers = tuple(MODULES), ("browser",)
        if args.shard is not None:
            try:
                index, total = map(int, args.shard.split("/"))
            except ValueError:
                parser.error("--shard must be INDEX/TOTAL, e.g. 1/4")
            if not 1 <= index <= total <= len(names):
                parser.error(f"--shard requires 1 <= INDEX <= TOTAL <= {len(names)}")
            # Keep each module's seed, tests and cleanup together on one runner.
            names = tuple(sorted(names)[index - 1::total])
    else:
        names = tuple(dict.fromkeys(args.module or (*MODULES, "agent")))
        layers = LAYERS if args.layer == "all" else (args.layer,)
    selected = [
        (name, layer)
        for name in names
        for layer in layers
        if layer != "frontend" or name == "agent" or MODULES[name].frontend
    ]
    if not selected:
        parser.error("No gate test layer matches the selected modules")
    browser_project = f"openqms-gates-{uuid4().hex[:12]}"
    results = {}
    for name, layer in selected:
        print(f"{name} / {layer}", flush=True)
        if args.list:
            continue
        try:
            results[name, layer] = run_module(name, layer, args.collect, browser_project)
        except (ImportError, OSError, ValueError) as exc:
            print(f"{name} / {layer}: {exc}", file=sys.stderr, flush=True)
            results[name, layer] = 1
    if not args.list:
        failures = [f"{name}/{layer} ({status})" for (name, layer), status in results.items() if status]
        print(f"Module gates: {len(results) - len(failures)}/{len(results)} selections passed", flush=True)
        if failures:
            print("Failed: " + ", ".join(failures), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
