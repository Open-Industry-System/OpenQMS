#!/usr/bin/env python3
"""Verify the latest shared Mac preview and its live model adapters."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import Request, urlopen


REPOSITORY = 'Open-Industry-System/OpenQMS'
ORIGIN = 'https://test-openqms.smartindustry.world'
BACKEND_PROBE = """
import asyncio
import logging

logging.disable(logging.CRITICAL)
from app.database import async_session
from app.services.agent import provider_adapter
from app.services.ai_config_service import _build_snapshot, get_ai_config, get_raw_ai_config
from app.services.embedding_provider import create_embedding_provider
from app.services.egress_guard import with_delivery_guard

async def main():
    async with async_session() as db:
        masked = await get_ai_config(db)
        raw = await get_raw_ai_config(db)
        chat = await provider_adapter.build_client(db)
    if (masked.llm_provider, masked.llm_model, masked.llm_api_key) != ('openai', 'gpt-6.1-terra', '********'):
        raise ValueError('unexpected chat configuration')
    if (masked.embedding_provider, masked.embedding_model, masked.embedding_api_key) != ('openai', 'text-embedding-3-small', '********'):
        raise ValueError('unexpected embedding configuration')
    embedding = create_embedding_provider(_build_snapshot(raw.model_dump()))
    async def synthetic_guard():
        pass
    try:
        result = await asyncio.wait_for(
            provider_adapter.complete_json(chat, 'Return only the JSON object {"ok":true}.', {'type': 'object'}), 16)
        if result != {'ok': True}:
            raise ValueError('chat response did not match')
        vectors = await asyncio.wait_for(with_delivery_guard(
            synthetic_guard, lambda: embedding.embed(['OpenQMS synthetic release gate'])), 12)
        if len(vectors) != 1 or len(vectors[0]) != embedding.dimensions or embedding.dimensions != 1536:
            raise ValueError('embedding dimensions did not match')
    finally:
        await chat.client.close()
        if embedding is not None:
            await embedding.aclose()

asyncio.run(main())
"""


def github_target(pr):
    response = subprocess.run(
        ['gh', 'api', f'repos/{REPOSITORY}/pulls/{pr}'], capture_output=True, text=True, check=True, timeout=20,
    )
    data = json.loads(response.stdout)
    head, merge = data['head']['sha'], data['merge_commit_sha']
    if (data['state'] != 'open' or data['base']['ref'] != 'main' or data['mergeable'] is not True
            or any(not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha) for sha in (head, merge))):
        raise ValueError('GitHub has no current merge candidate for this open PR')
    return head, merge


def check_public_version(pr, merge):
    url = ORIGIN + '/api/health'
    # These are public read-only metadata. No model data or token travels here.
    request = Request(url, headers={'User-Agent': 'OpenQMS-Preview-Health/1.0'})
    with urlopen(request, timeout=12) as response:
        if (response.url != url or response.status != 200
                or response.headers.get('X-OpenQMS-Test-PR') != str(pr)
                or response.headers.get('X-OpenQMS-Test-Version') != merge
                or json.loads(response.read(4096)).get('status') != 'ok'):
            raise ValueError('public shared preview does not serve the latest GitHub merge')


def check_host_models(pr, merge, ssh_config):
    source = (
        f'pr={pr!r}\nmerge={merge!r}\nprobe={BACKEND_PROBE!r}\n'
        + """import fcntl
import json
from pathlib import Path
import subprocess

lock = Path('/run/lock/openqms-deploy.lock').open('rb')
fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
name = f'openqms-pr-{pr}-backend-1'
release = json.loads(Path(f'/var/lib/openqms-previews/pr-{pr}/current-release.json').read_text())
if release.get('sha') != merge or not release.get('shared_lease'):
    raise SystemExit(1)
rows = json.loads(subprocess.check_output(['docker','inspect',name], stderr=subprocess.DEVNULL))
row = rows[0]
if (row['Config']['Labels'].get('org.opencontainers.image.revision') != merge
        or row['State']['Health']['Status'] != 'healthy'
        or row['Image'] != release['images']['backend']):
    raise SystemExit(1)
result = subprocess.run(['docker','exec',name,'python','-c',probe],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=35)
raise SystemExit(result.returncode)
"""
    )
    result = subprocess.run(
        ['ssh', '-F', str(ssh_config), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
         'lima-openqms-preview-pilot', 'sudo -n python3 -'],
        input=source, text=True, capture_output=True, timeout=50,
    )
    if result.returncode:
        raise ValueError('current shared backend failed the model readiness probe')


def check(pr, ssh_config):
    head, merge = github_target(pr)
    check_public_version(pr, merge)
    check_host_models(pr, merge, ssh_config)
    if github_target(pr) != (head, merge):
        raise ValueError('GitHub candidate changed during model verification')
    check_public_version(pr, merge)
    return merge


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pr', type=int, required=True)
    parser.add_argument('--ssh-config', type=Path, default=Path.home() / '.lima/openqms-preview-pilot/ssh.config')
    args = parser.parse_args()
    if args.pr <= 0:
        parser.error('--pr must be positive')
    try:
        merge = check(args.pr, args.ssh_config)
    except ValueError as exc:
        # Avoid exposing response bodies or command stderr.
        if type(exc) is ValueError:
            print(f'Shared preview gate failed: {exc}', file=sys.stderr)
        else:
            print('Shared preview gate failed: invalid verification response', file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, KeyError, AttributeError, TypeError):
        print('Shared preview gate failed: could not verify the site, GitHub, or test host', file=sys.stderr)
        return 1
    print(f'PR #{args.pr} {merge}: current, Terra OK, embeddings 1536 dimensions')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
