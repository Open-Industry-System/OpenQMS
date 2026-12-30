"""Release inputs are reviewed in git and require no live registry for these checks."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def test_release_lock_only_accepts_exact_versions_and_wheel_hashes():
    packages = {}
    for raw in (ROOT / 'backend/requirements.lock').read_text().splitlines():
        if not raw or raw.startswith('#'):
            continue
        match = re.fullmatch(r'([a-z0-9-]+)==([0-9.]+)(?: --hash=sha256:[0-9a-f]{64})+', raw)
        assert match and match[1] not in packages, raw
        packages[match[1]] = match[2]
    assert not {'pytest', 'pytest-asyncio'} & packages.keys()
    for spec in (ROOT / 'backend/requirements.txt').read_text().splitlines():
        if not spec or spec.startswith(('#', 'pytest')):
            continue
        name = re.split(r'[<>=\[]', spec)[0]
        assert name in packages
        if '==' in spec:
            assert packages[name] == spec.split('==')[1]
    assert {'psycopg-binary', 'pydantic-core', 'starlette', 'bcrypt'} <= packages.keys()


def test_external_build_images_are_pinned_and_stages_are_local():
    for filename in ('backend/Dockerfile', 'frontend/Dockerfile.prod'):
        stages = {'scratch'}
        for line in (ROOT / filename).read_text().splitlines():
            if line.upper().startswith('FROM '):
                parts = line.split()
                assert len(parts) in (2, 4)
                assert parts[1] in stages or re.fullmatch(r'[^@\s]+@sha256:[0-9a-f]{64}', parts[1])
                if len(parts) == 4:
                    assert parts[2].lower() == 'as'
                    stages.add(parts[3])
            for source in re.findall(r'--from=(\S+)', line):
                assert source in stages


def test_deployment_compose_external_images_are_pinned():
    import runpy
    import yaml

    def services(file):
        return yaml.safe_load((ROOT / file).read_text())['services']

    prod = services('docker-compose.prod.yml')
    preview = services('compose.preview.yml')
    overlay = services('deploy/r6-preview/compose.yml')
    for group in (prod, preview, services('deploy/mac-preview-edge.compose.yml'), overlay):
        for name, service in group.items():
            if group is overlay and name in ('backend', 'web'):
                assert 'image' not in service  # inherit immutable preview IDs
                continue
            image = service['image']
            if group is prod and name in ('backend', 'graph-worker', 'web'):
                assert image == ('openqms-web:prod' if name == 'web' else 'openqms-backend:prod')
                assert service['pull_policy'] == 'never'
            elif group is preview and name in ('backend', 'graph-worker', 'web'):
                key = 'WEB_IMAGE' if name == 'web' else 'BACKEND_IMAGE'
                assert image == '${' + key + ':?immutable image ID required}'
            else:
                assert re.fullmatch(r'[^@\s]+@sha256:[a-f0-9]{64}', image), (name, image)
    for service in ('db', 'redis', 'neo4j'):
        assert prod[service]['image'] == preview[service]['image']
    sender = runpy.run_path(str(ROOT / 'scripts/deploy-oracle-release.py'))
    assert sender['TEST_DATABASE_IMAGE'] == prod['db']['image']
