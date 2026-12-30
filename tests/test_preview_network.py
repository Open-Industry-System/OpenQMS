"""Offline preview admission tests. No Docker daemon or host firewall needed."""
import copy
import importlib.util
import ipaddress
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / 'deploy/preview-network.nft'


@pytest.fixture
def remote(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location('preview_network', ROOT / 'scripts/oracle-preview-remote.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'BASE', tmp_path)
    monkeypatch.setattr(module.helper, 'mac_shared_profile', lambda: False)
    return module


def result(data):
    return SimpleNamespace(stdout=json.dumps(data).encode())


def compiled():
    # Reduced nft JSON from the trusted reference compiler, including volatile handles.
    return {'nftables': [
        {'table': {'family': 'inet', 'name': 'openqms_preview_v1', 'handle': 5}},
        {'chain': {'name': 'input', 'hook': 'input', 'prio': -10}},
        {'chain': {'name': 'forward', 'hook': 'forward', 'prio': -10}},
        {'chain': {'name': 'internet'}},
        {'rule': {'chain': 'input', 'expr': [{'drop': None}]}},
        {'rule': {'chain': 'forward', 'expr': [{'jump': {'target': 'internet'}}]}},
        {'rule': {'chain': 'internet', 'expr': [{'match': {'right': {'set': [53, 80, 443]}}}, {'accept': None}]}},
        {'rule': {'chain': 'internet', 'expr': [{'drop': None}]}},
    ]}


@pytest.mark.parametrize('change', ['none', 'stale', 'hook', 'dormant', 'order', 'broadened', 'extra', 'missing'])
def test_live_policy_must_equal_isolated_reference(remote, monkeypatch, change):
    reference = compiled()
    live = copy.deepcopy(reference)
    rows = live['nftables']
    rows[0]['table']['handle'] = 4
    ports = rows[-2]['rule']['expr'][0]['match']['right']['set']
    ports.reverse()
    if change == 'stale':
        rows[0]['table']['name'] = 'openqms_preview_v0'
    elif change == 'hook':
        rows[1]['chain']['prio'] = 20
    elif change == 'dormant':
        rows[0]['table']['flags'] = ['dormant']
    elif change == 'order':
        rows[-2], rows[-1] = rows[-1], rows[-2]
    elif change == 'broadened':
        ports.append(5432)
    elif change == 'extra':
        rows.insert(4, {'rule': {'chain': 'input', 'expr': [{'accept': None}]}})
    elif change == 'missing':
        rows.pop()

    def run(argv, *, data=None):
        query = ['nft', '--json', 'list', 'table', 'inet', 'openqms_preview_v1']
        if argv == query:
            assert data is None
            return result(live)
        assert argv[:3] == ['unshare', '--net', '--'] and argv[-len(query):] == query
        assert data == RULES.read_bytes()
        return result(reference)

    monkeypatch.setattr(remote.prod, 'run', run)
    if change == 'none':
        remote.prod.require_routed_filter()
    else:
        with pytest.raises(ValueError):
            remote.prod.require_routed_filter()


def test_firewall_restricts_both_internet_bridges_and_protects_host():
    rules = RULES.read_text()
    def body(name):
        return rules.split('chain ' + name + ' {', 1)[1].split('\n    }', 1)[0].strip()

    for hook in ('input', 'forward'):
        chain = body(hook)
        scope = 'iifname { "br-oq-build", "br-oq-edge" } '
        assert f'hook {hook} priority -10' in chain
        assert chain.index(scope + 'meta nfproto ipv6 drop') < chain.index(scope + 'ct direction reply')
        assert chain.endswith(scope + ('drop' if hook == 'input' else 'jump internet'))
    internet = body('internet')
    blocked = [ipaddress.ip_network(prefix) for prefix in re.findall(r'[0-9.]+/\d+', internet)]
    for address in ('10.1.2.3', '172.17.0.1', '192.168.1.1', '127.0.0.1', '169.254.169.254', '100.100.100.200'):
        assert any(ipaddress.ip_address(address) in network for network in blocked)
    assert internet.index('ip daddr') < internet.index('ct status dnat drop') < internet.index('accept')
    assert internet.endswith('tcp dport { 53, 80, 443 } accept\n        udp dport 53 accept\n        drop')


@pytest.mark.parametrize('mutation', ['bridge', 'ipv6', 'internal', 'driver', 'legacy', 'pool', 'ipam'])
def test_named_but_unfiltered_network_cannot_be_reused(remote, monkeypatch, mutation):
    row = {'Name': 'openqms-preview-edge', 'Driver': 'bridge', 'EnableIPv6': False, 'Internal': False,
           'IPAM': {'Driver': 'default', 'Config': [remote.prod.EDGE_IPAM.copy()]},
           'Id': '1' * 64, 'Options': {'com.docker.network.bridge.name': 'br-oq-edge'}}
    monkeypatch.setattr(remote.prod, 'run', lambda argv: result([row]))
    remote.prod.checked_bridge(row['Name'], 'br-oq-edge')
    if mutation == 'bridge':
        row['Options'] = {}
    elif mutation == 'ipv6':
        row['EnableIPv6'] = True
    elif mutation == 'internal':
        row['Internal'] = True
    elif mutation == 'legacy':
        row.pop('IPAM')
    elif mutation == 'pool':
        row['IPAM']['Config'][0]['IPRange'] = '10.203.101.0/27'
    elif mutation == 'ipam':
        row['IPAM']['Driver'] = 'other'
    else:
        row['Driver'] = 'macvlan'
    with pytest.raises(ValueError):
        remote.prod.checked_bridge(row['Name'], 'br-oq-edge')


def test_recheck_before_second_build_stops_on_policy_drift(remote, monkeypatch):
    obj = remote.PreviewRelease('12', 'a' * 40, 'b' * 64, 'c' * 64)
    monkeypatch.setattr(obj, 'verify', Mock())
    monkeypatch.setattr(obj, 'provision', Mock())
    monkeypatch.setattr(remote.prod, 'digest', Mock(return_value='same'))
    monkeypatch.setattr(obj, 'require_network', Mock(side_effect=[None, ValueError('drift')]))
    monkeypatch.setattr(remote.prod, 'require_builder', Mock())
    monkeypatch.setattr(remote.prod, 'run', Mock())
    with pytest.raises(ValueError, match='drift'):
        obj.build()
    remote.prod.run.assert_called_once()
    assert remote.prod.run.call_args.args[0][:3] == ['docker', 'buildx', 'build']


@pytest.mark.parametrize('verb', ['up', 'run'])
def test_no_compose_start_when_routed_filter_unavailable(remote, monkeypatch, verb):
    obj = remote.PreviewRelease('12', 'a' * 40, 'b' * 64, 'c' * 64)
    obj.source.mkdir(parents=True)
    obj.control.mkdir()
    (obj.source / '.release-sha').write_text(obj.sha + '\n')
    (obj.control / 'controller.sha256').write_text('')
    monkeypatch.setattr(remote.prod, 'digest', lambda path: 'b' * 64 if path.name == '.release-manifest' else 'c' * 64)
    monkeypatch.setattr(remote.prod, 'run', Mock())
    monkeypatch.setattr(obj, 'require_edge_filter', Mock())
    monkeypatch.setattr(remote.prod, 'require_routed_filter', Mock(side_effect=RuntimeError('missing policy')))
    with pytest.raises(RuntimeError, match='missing policy'):
        obj.compose(verb, 'backend')
    remote.prod.run.assert_called_once()
    assert remote.prod.run.call_args.args[0][0] == 'python3'


def test_pr_images_cannot_restart_without_gates_and_internal_bridges_match_policy():
    spec = yaml.safe_load((ROOT / 'compose.preview.yml').read_text())
    for service in ('backend', 'graph-worker', 'web'):
        assert spec['services'][service]['restart'] == 'no'
    for role in ('private', 'scan', 'model'):
        bridge = spec['networks'][role]
        assert bridge['internal'] and not bridge['enable_ipv6']
        assert bridge['driver_opts']['com.docker.network.bridge.name'] == 'oqp-' + role[0] + '${PR_NUMBER:?}'
    assert 'iifname "oqp-*" drop' in RULES.read_text()


@pytest.mark.parametrize('old, new', [
    ('unix:///var/run/docker.sock', 'ssh://remote'),
    ('running', 'stopped'),
    ('docker-container', 'docker'),
    ('Name:   openqms-preview-builder0', 'Name:   other-node'),
    ('network="openqms-preview-build"', 'network="bridge"'),
    ('network="openqms-preview-build"', ''),
    ('network="openqms-preview-build"', 'network="openqms-preview-build" network="host"'),
    ('Platforms:', 'Name: second\nEndpoint: default\nStatus: running\nPlatforms:'),
])
def test_buildx_must_target_one_local_dedicated_node(remote, old, new):
    output = """Name:   openqms-preview-builder
Driver: docker-container
Last Activity: 2026-12-23 01:00:00 +0000 UTC

Nodes:
Name:   openqms-preview-builder0
Endpoint:  unix:///var/run/docker.sock
Driver Options:  memory="2048m" network="openqms-preview-build"
Status: running
Platforms: linux/arm64
"""
    remote.prod.check_builder_node(output)
    with pytest.raises(ValueError):
        remote.prod.check_builder_node(output.replace(old, new))


def test_gateway_and_web_slots_are_reserved_in_trusted_compose_and_installer(remote):
    def networks(file, service):
        return yaml.safe_load((ROOT / file).read_text())['services'][service]['networks']

    assert networks('deploy/preview-edge.override.yml', 'web') == {
        'openqms_internal': {'ipv4_address': '172.30.0.10'},
        'preview_edge': {'ipv4_address': remote.EDGE_GATEWAY},
    }
    assert networks('deploy/mac-preview-edge.compose.yml', 'gateway')['edge']['ipv4_address'] == remote.EDGE_GATEWAY
    assert networks('compose.preview.yml', 'web')['edge'] == {
        'ipv4_address': '${PREVIEW_WEB_IP:?}', 'aliases': ['openqms-pr-${PR_NUMBER}-web'],
    }
    preview = yaml.safe_load((ROOT / 'compose.preview.yml').read_text())['services']
    for name in ('web', 'db-tunnel'):
        service = preview[name]
        assert service['cap_drop'] == ['ALL'] and not service.get('cap_add') and not service.get('privileged')
    assert set(remote.WEB_SLOTS) == {'25432', '25433'}
    reserved = {remote.EDGE_GATEWAY, *remote.WEB_SLOTS.values(), remote.prod.EDGE_IPAM['Gateway']}
    assert len(reserved) == 4
    for address in map(ipaddress.ip_address, reserved):
        assert address in ipaddress.ip_network(remote.prod.EDGE_IPAM['Subnet'])
        assert address not in ipaddress.ip_network(remote.prod.EDGE_IPAM['IPRange'])
    installer = (ROOT / 'scripts/install-oracle-controller.sh').read_text()
    assert '--subnet {Subnet} --gateway {Gateway} --ip-range {IPRange}'.format(**remote.prod.EDGE_IPAM) in installer
    bundle = (ROOT / 'scripts/oracle-controller-files.txt').read_text().splitlines()
    for name in ('preview-edge-bridge.nft', 'preview-network.nft'):
        assert 'deploy/' + name in bundle


def test_same_bridge_only_accepts_gateway_to_web_and_established_replies(remote):
    gateway = remote.EDGE_GATEWAY
    slots = '{ ' + ', '.join(remote.WEB_SLOTS.values()) + ' }'
    allow = [
        f'ip saddr {gateway} ip daddr {slots} tcp dport 8080 ct direction original ct state new,established accept',
        f'ip saddr {slots} ip daddr {gateway} tcp sport 8080 ct direction reply ct state established accept',
    ]
    bridge = (ROOT / 'deploy/preview-edge-bridge.nft').read_text().split('policy accept;', 1)[1]
    scope = 'meta ibrname "br-oq-edge" meta obrname "br-oq-edge" '
    assert [line.strip() for line in bridge.splitlines() if line.strip() and not line.strip().startswith(('#', '}'))] == [
        scope + 'ether type arp accept', *(scope + 'ether type ip ' + rule for rule in allow), scope + 'counter drop',
    ]
    forward = RULES.read_text().split('chain forward {', 1)[1].split('policy accept;', 1)[1]
    scope = 'iifname "br-oq-edge" oifname "br-oq-edge" '
    before_egress = forward.split('iifname { "br-oq-build", "br-oq-edge" } ct direction reply', 1)[0]
    assert [line.strip() for line in before_egress.splitlines() if line.strip().endswith(('accept', 'drop'))] == [
        'iifname "oqp-*" oifname != "oqp-*" drop',
        'iifname { "br-oq-build", "br-oq-edge" } meta nfproto ipv6 drop',
        *(scope + rule for rule in allow), scope + 'drop',
    ]


@pytest.mark.parametrize('profile, limit', [('2g', 2147483648), ('3584m', 3758096384)])
def test_installer_verifies_both_filters_and_shared_builder(remote, monkeypatch, profile, limit):
    import runpy
    import sys
    from unittest.mock import call

    installer = (ROOT / 'scripts/install-oracle-controller.sh').read_text()
    verify = installer.split("<<'PYVERIFY'\n")[1].split('\nPYVERIFY')[0]
    checks = Mock()
    monkeypatch.setattr(remote.PreviewRelease, 'require_edge_filter', checks.edge)
    monkeypatch.setattr(remote.prod, 'require_host_network', checks.host)
    monkeypatch.setattr(remote.prod, 'require_builder', checks.builder)
    monkeypatch.setattr(sys, 'argv', ['-', profile])
    loader = Mock(return_value=vars(remote))
    monkeypatch.setattr(runpy, 'run_path', loader)
    exec(verify, {})
    loader.assert_called_once_with('/usr/local/lib/openqms/oracle-production/scripts/oracle-preview-remote.py')
    assert checks.mock_calls == [call.edge(), call.host(), call.builder(limit)]
