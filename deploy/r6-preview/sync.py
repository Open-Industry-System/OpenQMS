"""Trusted shared host. A gateway wakeup is never evidence of a committed write."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import select
import signal
import sqlite3
import subprocess
import tempfile
import time

RECEIVER = '/usr/local/sbin/openqms-deploy-receiver'
REPO = 'Open-Industry-System/OpenQMS'
WORKFLOW = 'oracle-shared-test.yml'
SIGNAL = b'openqms-r6-write\n'


def r6_event(slot, evidence):
    binding = [slot[key] for key in ('pr', 'head', 'merge', 'plan', 'lease')]
    payload = json.dumps([binding, evidence], sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode()).hexdigest()


def github(path, payload=None):
    # Never forward credentials via redirects, candidate environments or argv.
    key = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'dispatch').read_text().strip()
    conn = http.client.HTTPSConnection('api.github.com', timeout=15)
    try:
        conn.request('POST' if payload else 'GET', f'/repos/{REPO}/actions/{path}',
                     body=json.dumps(payload) if payload else None, headers={
                         'Authorization': 'Bearer ' + key, 'User-Agent': 'openqms-shared-preview',
                         'Content-Type': 'application/json', 'Accept': 'application/vnd.github+json',
                         'X-GitHub-Api-Version': '2026-03-10',
                     })
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f'GitHub HTTP {response.status}')
            return json.loads(response.read(1024 * 1024))
    finally:
        conn.close()


def save(path, state):
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        pending = Path(directory) / 'pending'
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
            json.dump(state, stream)
        pending.replace(path)


def deliver(path, event, now, request=github):
    """Only a successful refresh job (including the bot edit) acknowledges an event."""
    state = json.loads(path.read_text()) if path.exists() else {}
    if state.get('run'):
        run = request(f'runs/{state["run"]}')
        if (run.get('id') != state['run'] or run.get('event') != 'workflow_dispatch'
                or run.get('path') != '.github/workflows/' + WORKFLOW
                or run.get('head_branch') != 'main' or run.get('repository', {}).get('full_name') != REPO):
            raise ValueError('unexpected workflow identity')
        if run.get('status') != 'completed':
            return
        if run.get('conclusion') == 'success':
            state = dict(ack=state['sent'])
        else:
            # A failed job may already have changed a comment. Reconcile the latest state.
            state.pop('run')
        save(path, state)
    if state.get('ack') == event or now < state.get('retry', 0):
        return
    # Persist before sending, so an ambiguous timeout or restart can't cause a dispatch storm.
    failures = state.get('failures', 0) if state.get('sent') == event else 0
    state = dict(sent=event, failures=failures + 1, retry=now + min(60 * 2**min(failures, 4), 900))
    save(path, state)
    result = request(f'workflows/{WORKFLOW}/dispatches',
                     dict(ref='main', inputs={'r6_refresh': event}))
    run_id = result.get('workflow_run_id')
    if type(run_id) is not int or run_id <= 0:
        raise ValueError('missing workflow run')
    save(path, dict(state, run=run_id))
    print(f'R6 refresh dispatched, workflow run {run_id}', flush=True)


def active(remote, queue):
    db = remote.state_database()
    if not db.exists():
        return None
    with sqlite3.connect(db.as_uri() + '?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        slot = queue.describe(queue.slot(conn))
    if slot['phase'] != 'testing' or not remote.LEASE.fullmatch(slot['lease']):
        return None
    if (remote.MODE / 'r6' / slot['lease'] / 'grant.json').is_file():
        return slot


def observe(remote, queue, preview):
    slot = active(remote, queue)
    if slot is None:
        return None
    # Do not hold either deployment lock across Docker or GitHub I/O. This is
    # advisory. The workflow reads the evidence again under both SSH locks.
    route = preview.helper.ROUTES / 'shared-test.caddy'
    remote.owned_route(route, slot, 'r6-chat-evidence', mac=preview.helper.mac_shared_profile())
    if not remote.exists(route):
        return None
    evidence = remote.r6_chat_evidence(preview, slot, int(time.time()))
    if active(remote, queue) != slot:
        return None
    path = remote.MODE / 'r6' / slot['lease'] / 'sync.json'
    # Initial readiness is already published by deployment. Loss of previously
    # published evidence must also wake the workflow to withdraw the template.
    if path.exists() or (evidence and evidence.get('stage') != 'ready'):
        deliver(path, r6_event(slot, evidence), int(time.time()))
    return slot['pr']


def wait_for_write(pr, timeout=60):
    # Only the fixed forward-auth sidecar is observed. Never inspect backend access logs.
    if not pr:
        time.sleep(15)
        return
    with subprocess.Popen(['docker', 'logs', '--follow', '--tail', '0', f'openqms-pr-{pr}-r6-access-1'],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as stream:
        try:
            if not select.select([stream.stdout], [], [], timeout)[0]:
                return
            signal = stream.stdout.readline(64)
        finally:
            stream.kill()
    # Forward auth precedes the transaction. Debounce, then verify committed
    # rows. The timeout also covers slow commits, lost hints and older gateways.
    time.sleep(3 if signal == SIGNAL else 15)


def main():
    os.umask(0o077)
    receiver = runpy.run_path(RECEIVER)
    # The SSH receiver normally handles termination by throwing RuntimeError.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    remote, queue = receiver['shared_modules']()
    preview = receiver['installed']('preview')
    while True:
        try:
            wait_for_write(observe(remote, queue, preview))
        except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError,
                http.client.HTTPException) as error:
            print(f'R6 refresh pending, retrying ({type(error).__name__})', flush=True)
            time.sleep(30)


if __name__ == '__main__':
    main()
