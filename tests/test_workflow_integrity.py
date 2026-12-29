"""Run in the ordinary PR lane, including for changes to the workflows themselves."""
from pathlib import Path
import os
import re
import subprocess

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'


@pytest.mark.parametrize('path', sorted(WORKFLOWS.glob('*.y*ml')), ids=lambda path: path.name)
def test_external_workflows_and_actions_are_immutable(path):
    for job in yaml.safe_load(path.read_text())['jobs'].values():
        for item in [job, *job.get('steps', [])]:
            ref = item.get('uses', '')
            if ref and not ref.startswith('./'):
                assert re.fullmatch(r'[^@]+@[0-9a-f]{40}', ref), ref


def test_live_credentials_follow_clean_frozen_checkout(tmp_path):
    steps = yaml.safe_load((WORKFLOWS / 'acceptance.yml').read_text())['jobs']['live-capa']['steps']
    index, = [i for i, step in enumerate(steps) if 'secrets.' in str(step)]
    checkout, verify, live = steps[index-2:index+1]
    assert checkout['uses'].startswith('actions/checkout@')
    assert checkout['with']['clean'] and checkout['with']['persist-credentials'] is False
    assert checkout['with']['ref'] == '${{ needs.preflight.outputs.frozen_sha }}'
    assert checkout['with']['path'] == verify['working-directory'] == live['working-directory']
    source = tmp_path / 'verified-live'
    source.mkdir()
    (tmp_path / 'frontend/node_modules').mkdir(parents=True)
    (source / 'frontend').mkdir()
    (source / 'frontend/.gitignore').write_text('.env\n')

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=source, text=True).strip()

    git('init', '-q')
    git('add', 'frontend')
    git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
    sha = git('rev-parse', 'HEAD')

    def check(revision):
        return subprocess.run(['bash', '-c', verify['run']], cwd=source,
                              env={**os.environ, 'OPENQMS_CI_SHA': revision}).returncode

    assert check('0' * 40) != 0
    for name in ('frontend/.env', 'untracked.py', 'frontend/.gitignore'):
        (source / name).write_text('changed')
        assert check(sha) != 0
        git('reset', '--hard', 'HEAD')
        git('clean', '-fdx')
    assert check(sha) == 0


def test_native_host_proof_precedes_all_actions():
    native = yaml.safe_load((WORKFLOWS / 'r5-native.yml').read_text())['jobs']['r5-native']
    assert 'r5-${{ github.run_id }}-${{ github.run_attempt }}' in native['runs-on']
    guard = native['steps'][0]['run']
    for value in ('0:444', '$RUNNER_NAME', '$GITHUB_SHA', '$GITHUB_RUN_ID', '$GITHUB_RUN_ATTEMPT',
                  '$GITHUB_JOB', '$GITHUB_REPOSITORY', '$GITHUB_WORKSPACE', '! -L'):
        assert value in guard
    subprocess.run(['bash', '-n', '-c', guard], check=True)
