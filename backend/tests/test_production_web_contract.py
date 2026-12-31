import re
import shlex
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
DEPLOY = ROOT / "deploy"


def _dockerignore_patterns(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _glob_matches(path: str, pattern: str, include_descendants: bool = False) -> bool:
    pattern = pattern.lstrip("/").rstrip("/")
    if not pattern:
        return False

    regex = ""
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*" and pattern[index : index + 2] == "**":
            if index + 2 < len(pattern) and pattern[index + 2] == "/":
                regex += "(?:.*/)?"
                index += 3
            else:
                regex += ".*"
                index += 2
        elif char == "*":
            regex += "[^/]*"
            index += 1
        elif char == "?":
            regex += "[^/]"
            index += 1
        else:
            regex += re.escape(char)
            index += 1

    if "/" not in pattern:
        if re.fullmatch(regex, path) is not None:
            return True
        return include_descendants and path.startswith(f"{pattern}/")
    if re.fullmatch(regex, path) is not None:
        return True
    return include_descendants and path.startswith(f"{pattern}/")


def _included_in_docker_context(path: str, patterns: list[str]) -> bool:
    included = True
    for raw_pattern in patterns:
        negated = raw_pattern.startswith("!")
        pattern = raw_pattern[1:] if negated else raw_pattern
        if _glob_matches(path, pattern, include_descendants=not negated):
            included = negated
    return included


def test_frontend_context_ignore_excludes_generated_content_without_raw_order_dependence():
    patterns = _dockerignore_patterns((FRONTEND / ".dockerignore").read_text())

    for excluded_path in (
        "node_modules/esbuild/bin/esbuild",
        "dist/assets/app.js",
        "test-results/results.json",
        "e2e/.storage-state/viewer.json",
        "frontend.log",
    ):
        assert not _included_in_docker_context(excluded_path, patterns)


def test_root_context_allowlist_admits_only_required_production_build_inputs():
    patterns = _dockerignore_patterns((FRONTEND / "Dockerfile.prod.dockerignore").read_text())

    for required_path in (
        "frontend",
        "frontend/package.json",
        "frontend/package-lock.json",
        "frontend/index.html",
        "frontend/tsconfig.json",
        "frontend/tsconfig.node.json",
        "frontend/vite.config.ts",
        "frontend/src",
        "frontend/src/main.tsx",
        "frontend/src/App.test.tsx",
        "frontend/e2e/helpers/characteristic-diagnostics.ts",
        "frontend/public",
        "frontend/public/logo.svg",
        "deploy",
        "deploy/Caddyfile",
    ):
        assert _included_in_docker_context(required_path, patterns)

    for excluded_path in (
        ".env.production",
        "frontend/.env.production.local",
        "backend/.env",
        ".git/config",
        ".claude/settings.json",
        ".superpowers/sdd/task-9-report.md",
        "frontend/src/vendor/.git/config",
        "frontend/public/.claude/settings.json",
        "frontend/src/vendor/.superpowers/state.json",
        "frontend/src/vendor/.worktrees/other/secret",
        "backend/app/main.py",
        "docs/deploy.md",
        "scripts/release.sh",
        "frontend/node_modules/esbuild/bin/esbuild",
        "frontend/dist/assets/app.js",
        "frontend/tsconfig.tsbuildinfo",
        "frontend/test-results/results.json",
        "frontend/coverage/lcov.info",
        "frontend/playwright-report/index.html",
        "frontend/blob-report/report.zip",
        "frontend/e2e/smoke.spec.ts",
        "frontend/e2e/helpers/api-client.ts",
        "frontend/e2e/helpers/helper.env",
        "frontend/e2e/helpers/.storage-state/viewer.json",
        "frontend/e2e/helpers/private.key",
        "frontend/e2e/.storage-state/viewer.json",
        "frontend/debug.log",
        "deploy/private.key",
    ):
        assert not _included_in_docker_context(excluded_path, patterns)

    assert not _included_in_docker_context("frontend/package.json", [*patterns, "**"])
    assert _included_in_docker_context("frontend/package.json", [*patterns, "**", "!frontend/package.json"])

    recursive_metadata_rules = {
        "**/.git",
        "**/.git/**",
        "**/.claude",
        "**/.claude/**",
        "**/.superpowers",
        "**/.superpowers/**",
        "**/.worktrees",
        "**/.worktrees/**",
    }
    without_recursive_rules = [pattern for pattern in patterns if pattern not in recursive_metadata_rules]
    assert _included_in_docker_context("frontend/src/vendor/.git/config", without_recursive_rules)


def test_production_dockerfile_keeps_disabled_demo_credentials_out_of_vite_and_final_stage_minimal():
    dockerfile = (FRONTEND / "Dockerfile.prod").read_text()

    assert re.search(r"^FROM node:20-alpine@sha256:[a-f0-9]{64} AS build$", dockerfile, re.M)
    assert "RUN npm ci --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org/" in dockerfile
    # All RUNs that can see candidate source (including both demo variants)
    # must execute offline, irrespective of the selected builder.
    compiled = dockerfile.split("COPY frontend/ ./", 1)[1]
    commands = re.findall(r"^RUN .*", compiled, re.M)
    assert commands and all(command.startswith("RUN --network=none ") for command in commands)
    assert "COPY frontend/package.json frontend/package-lock.json ./" in dockerfile
    assert "COPY frontend/ ./" in dockerfile
    assert "EXPOSE 80 443 8080" in dockerfile
    assert "ENV VITE_PUBLIC_DEMO_" not in dockerfile
    assert "ARG VITE_A7S_ENABLED=false" in dockerfile
    assert "VITE_A7S_ENABLED=false VITE_PUBLIC_DEMO_ENABLED=false " in dockerfile
    assert 'if [ "$VITE_PUBLIC_DEMO_ENABLED" = "true" ]' in dockerfile
    assert "VITE_PUBLIC_DEMO_USERNAME=$VITE_PUBLIC_DEMO_USERNAME" in dockerfile
    assert "VITE_PUBLIC_DEMO_PASSWORD=$VITE_PUBLIC_DEMO_PASSWORD" in dockerfile
    assert "ARG VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=" in dockerfile
    assert 'VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS="$VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS"' in dockerfile
    assert "VITE_PUBLIC_DEMO_ENABLED=false VITE_PUBLIC_DEMO_USERNAME= VITE_PUBLIC_DEMO_PASSWORD= VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS= npm run build" in dockerfile

    final_stage = dockerfile.split("FROM caddy:2-alpine", maxsplit=1)[1]
    assert "ARG RELEASE_SHA" in final_stage
    assert "LABEL org.opencontainers.image.revision=$RELEASE_SHA" in final_stage
    assert re.findall(r"(?m)^COPY .+$", final_stage) == [
        "COPY deploy/Caddyfile /etc/caddy/Caddyfile",
        "COPY --from=build /app/dist /srv",
    ]


def test_caddy_serves_api_before_spa_fallback_on_all_required_listeners():
    caddyfile = (DEPLOY / "Caddyfile").read_text()

    assert "admin off" in caddyfile
    assert "(openqms_app)" in caddyfile
    assert "encode zstd gzip" in caddyfile
    for name in ("Caddyfile", "production-edge-Caddyfile"):
        config = (DEPLOY / name).read_text()
        assert re.search(
            r"handle /api/\* \{\s+(?:#[^\n]+\s+)?@reads method GET HEAD\s+"
            r"reverse_proxy @reads backend:8000\s+reverse_proxy backend:8000 \{\s+"
            r"unhealthy_request_count 80\s+transport http \{\s+keepalive off\s+\}\s+\}\s+\}",
            config,
        )
    assert "root * /srv" in caddyfile
    assert "try_files {path} /index.html" in caddyfile
    assert "file_server" in caddyfile
    assert "X-Content-Type-Options nosniff" in caddyfile
    assert "Referrer-Policy strict-origin-when-cross-origin" in caddyfile
    assert "X-Frame-Options SAMEORIGIN" in caddyfile
    assert re.search(r"\{\$SITE_ADDRESS\} \{\s+header Strict-Transport-Security [^\n]+\s+import openqms_app\s+\}", caddyfile)
    assert re.search(r"http://\{\$TAILSCALE_IP\} \{\s+import openqms_app\s+\}", caddyfile)
    assert re.search(r":8080 \{\s+import openqms_app\s+\}", caddyfile)
    assert "trusted_proxies" not in caddyfile


def test_frontend_build_keeps_memory_budget_out_of_runtime_image():
    dockerfile = (FRONTEND / "Dockerfile.prod").read_text()
    build_stage, final_stage = dockerfile.split("FROM caddy:2-alpine", maxsplit=1)
    build_stage = build_stage.replace("\\\n", " ")
    build_env = re.search(r"(?m)^ENV (NODE_OPTIONS=.*)$", build_stage)
    assert build_env is not None, "build stage must set its memory budget"
    budget = dict(assignment.split("=", maxsplit=1) for assignment in shlex.split(build_env.group(1)))
    node_options = budget["NODE_OPTIONS"]
    heap = re.search(r"(?:^|\s)--max-old-space-size=(\d+)(?:\s|$)", node_options)
    semi_space = re.search(r"(?:^|\s)--max-semi-space-size=(\d+)(?:\s|$)", node_options)
    go_memory = re.fullmatch(r"(\d+)MiB", budget.get("GOMEMLIMIT", ""))

    assert heap is not None and 0 < int(heap.group(1)) <= 1408
    assert semi_space is not None and 0 < int(semi_space.group(1)) <= 8
    assert go_memory is not None and 0 < int(go_memory.group(1)) <= 128
    assert budget.get("GOMAXPROCS") == "2"
    assert build_stage.index("RUN npm ci") < build_stage.index("COPY frontend/ ./") < build_env.start()
    assert build_env.end() < build_stage.index('RUN --network=none if [ "$VITE_PUBLIC_DEMO_ENABLED"')
    assert all(name not in final_stage for name in ("NODE_OPTIONS", "GOMEMLIMIT", "GOMAXPROCS"))


def test_hsts_is_limited_to_the_public_site():
    for name in ("Caddyfile", "production-edge-Caddyfile"):
        config = (DEPLOY / name).read_text()
        site = config.split("{$SITE_ADDRESS} {", 1)[1].split("}", 1)[0]
        assert 'header Strict-Transport-Security "max-age=31536000"' in site
        assert config.count("Strict-Transport-Security") == 1
