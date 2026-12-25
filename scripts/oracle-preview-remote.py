#!/usr/bin/env python3
"""Built-in preview host operations for the shared guarded release pipeline."""
import hashlib
import hmac
import ipaddress
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import stat
import subprocess

HERE = Path(__file__).resolve().parent

def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

prod = load('preview_prod_contract', 'oracle-production-remote.py')
helper = load('preview_routes', 'oracle-preview.py')
r6 = load('preview_r6', 'oracle-r6-preview.py')
BASE = Path('/var/lib/openqms-previews')
SHARED_ACCOUNTS_DIR = Path('/var/lib/openqms-shared-test/credentials')
SHARED_TEST_ROLES = {'engineer': 'field_qe', 'manager': 'manager'}
PREVIEW_CADDYFILE = 'deploy/preview-Caddyfile'
BUILD_NETWORK = 'openqms-preview-build'
BUILDER = 'openqms-preview-builder'
NODE = BUILDER + '0'
CONTAINER = 'buildx_buildkit_' + NODE


def network_policy(raw):
    # nft may reorder anonymous set elements. Rule and expression order matters.
    def normalize(value):
        if isinstance(value, dict):
            if set(value) == {'set'} and isinstance(value['set'], list):
                return {'set': sorted(value['set'], key=lambda item: json.dumps(item, sort_keys=True))}
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    objects = []
    for obj in json.loads(raw)['nftables']:
        if set(obj) == {'metainfo'}:
            continue
        kind, = obj
        if kind not in {'table', 'chain', 'rule'}:
            raise ValueError('unexpected preview firewall object')
        objects.append((kind, normalize({k: v for k, v in obj[kind].items() if k != 'handle'})))
    if not objects or objects[0] != ('table', {'family': 'inet', 'name': 'openqms_preview_v1'}):
        raise ValueError('missing or inactive preview network table')
    if {row['name'] for kind, row in objects if kind == 'chain'} != {'input', 'forward', 'internet'}:
        raise ValueError('missing preview network chains')
    if not any(kind == 'rule' for kind, _ in objects):
        raise ValueError('empty preview network policy')
    return objects


def require_routed_filter():
    # Compile the protected controller's reference in a fresh, disconnected
    # network namespace. Never pass a PR file to nft or change the host here.
    policy = prod.regular(HERE.parent / 'deploy/preview-network.nft').read_bytes()
    query = ['nft', '--json', 'list', 'table', 'inet', 'openqms_preview_v1']
    reference = prod.run(['unshare', '--net', '--', '/bin/sh', '-ec',
                          'nft --file -; exec "$@"', 'preview-reference', *query], data=policy)
    if network_policy(reference.stdout) != network_policy(prod.run(query).stdout):
        raise ValueError('preview routed or host firewall changed')


def checked_bridge(name, interface, *, internal=False):
    network, = json.loads(prod.run(['docker', 'network', 'inspect', name]).stdout)
    if (network['Name'] != name or network['Driver'] != 'bridge' or network['EnableIPv6'] is not False
            or network['Internal'] is not internal or not re.fullmatch('[a-f0-9]{64}', network['Id'])
            or network['Options'].get('com.docker.network.bridge.name') != interface):
        raise ValueError('preview bridge configuration changed')
    return network


def require_host_network():
    require_routed_filter()
    context, = json.loads(prod.run(['docker', 'context', 'inspect']).stdout)
    if (context['Name'] != 'default'
            or context['Endpoints']['docker']['Host'] != 'unix:///var/run/docker.sock'):
        raise ValueError('local preview Docker context required')
    checked_bridge('openqms-preview-edge', 'br-oq-edge')


def require_builder(memory_limit):
    inspected, = json.loads(prod.run(['docker', 'inspect', CONTAINER]).stdout)
    builder = inspected['HostConfig']
    if not (0 < builder.get('Memory', 0) <= memory_limit and 0 < builder.get('NanoCpus', 0) <= 2000000000
            and 0 < builder.get('PidsLimit', 0) <= 512 and builder.get('CpuQuota') == 0
            and builder.get('CpuPeriod') == 0):
        raise ValueError('bounded preview builder required')
    networks = inspected.get('NetworkSettings', {}).get('Networks', {})
    if builder.get('NetworkMode') != BUILD_NETWORK or set(networks) != {BUILD_NETWORK}:
        raise ValueError('preview builder requires its dedicated build network')
    network = checked_bridge(BUILD_NETWORK, 'br-oq-build')
    if (networks[BUILD_NETWORK]['NetworkID'] != network['Id'] or not inspected['State']['Running']
            or set(network['Containers']) != {inspected['Id']} or inspected['Name'] != '/' + CONTAINER):
        raise ValueError('preview builder bridge membership changed')
    # A matching local container alone says nothing about extra Buildx nodes.
    check_builder_node(prod.run(['docker', 'buildx', 'inspect', BUILDER]).stdout.decode())


def check_builder_node(output):
    # Buildx inspect prints a text inventory. Reject duplicates (multiple nodes)
    # and unknown formats instead of treating an unavailable node as local.
    fields = {}
    for line in output.splitlines():
        key, sep, value = line.strip().partition(':')
        if sep and key in {'Name', 'Driver', 'Nodes', 'Endpoint', 'Status', 'Driver Options'}:
            fields.setdefault(key, []).append(value.strip())
    options = fields.pop('Driver Options', [])
    endpoints = fields.pop('Endpoint', [])
    if (fields != {'Name': [BUILDER, NODE], 'Driver': ['docker-container'], 'Nodes': [''], 'Status': ['running']}
            or endpoints not in (['unix:///var/run/docker.sock'], ['default']) or len(options) != 1):
        raise ValueError('unexpected preview builder node')
    networks = [opt for opt in shlex.split(options[0]) if opt.startswith('network=')]
    if networks != ['network=' + BUILD_NETWORK]:
        raise ValueError('unexpected preview builder network option')


def shared_demo_web_build_args():
    initializer = load('preview_initializer', 'oracle-preview-initialize.py')
    public_viewer = initializer.PUBLIC_VIEWER
    public_accounts = json.dumps(initializer.public_demo_accounts(), separators=(',', ':'))
    return [
        '--build-arg', 'VITE_PUBLIC_DEMO_ENABLED=true',
        '--build-arg', 'VITE_PUBLIC_DEMO_USERNAME=' + public_viewer['username'],
        '--build-arg', 'VITE_PUBLIC_DEMO_PASSWORD=' + public_viewer['password'],
        '--build-arg', 'VITE_PUBLIC_DEMO_ADDITIONAL_ACCOUNTS=' + public_accounts,
    ]


def shared_account_path(lease):
    if not re.fullmatch(r'[0-9a-f]{32}', lease):
        raise ValueError('invalid shared account lease')
    return SHARED_ACCOUNTS_DIR / (lease + '.json')


def require_private_root_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('shared credential directory must be root-owned and private')


def read_private_accounts(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 2048):
            raise ValueError('unsafe shared account record')
        return json.loads(stream.read(2049))


def load_shared_accounts(pr, sha, lease):
    path = shared_account_path(lease)
    require_private_root_directory(path.parent.parent)
    require_private_root_directory(path.parent)
    binding = dict(pr=pr, merge=sha, lease=lease)
    record = read_private_accounts(path)
    if not isinstance(record, dict):
        raise ValueError('invalid shared account record')
    passwords = record.get('passwords')
    if (set(record) != {*binding, 'passwords'}
            or any(record.get(key) != value for key, value in binding.items())
            or not isinstance(passwords, dict) or set(passwords) != set(SHARED_TEST_ROLES)
            or any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{48}', value)
                   for value in passwords.values())
            or len(set(passwords.values())) != len(passwords)):
        raise ValueError('invalid shared account binding')
    return passwords


def shared_account_roles(pr, sha, lease):
    """Return public role names only after the exact root-owned record is checked."""
    load_shared_accounts(str(pr), sha, lease)
    return sorted(SHARED_TEST_ROLES.values())


def shared_accounts(pr, sha, lease):
    path = shared_account_path(lease)
    require_private_root_directory(path.parent.parent)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    require_private_root_directory(path.parent)
    if not (path.is_file() or path.is_symlink()):
        passwords = {name: secrets.token_urlsafe(36) for name in SHARED_TEST_ROLES}
        descriptor = os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(dict(pr=pr, merge=sha, lease=lease, passwords=passwords), stream)
            stream.flush()
            os.fsync(stream.fileno())
    passwords = load_shared_accounts(pr, sha, lease)
    hashes = {}
    for username, password in passwords.items():
        result = subprocess.run(
            ['/usr/bin/htpasswd', '-niBC', '12', username], input=(password + '\n').encode(),
            capture_output=True, timeout=10,
        )
        prefix = username.encode() + b':'
        if result.returncode or not result.stdout.startswith(prefix):
            raise ValueError('could not hash synthetic account credential')
        digest = result.stdout[len(prefix):].strip()
        if not re.fullmatch(rb'\$2[aby]\$12\$[A-Za-z0-9./]{53}', digest):
            raise ValueError('invalid host bcrypt digest')
        hashes[username] = digest.decode('ascii')
    return json.dumps(hashes).encode()


def remove_shared_accounts(lease):
    path = shared_account_path(lease)
    if path.parent.exists() or path.parent.is_symlink():
        require_private_root_directory(path.parent.parent)
        require_private_root_directory(path.parent)
        path.unlink(missing_ok=True)

TUNNEL_IMAGE = 'python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535'

def release_base(pr, shared_lease=None):
    project = BASE / ('pr-' + helper.pr_number(str(pr)))
    parents = (BASE, project)
    if shared_lease is not None:
        if not re.fullmatch(r'[0-9a-f]{32}', shared_lease):
            raise ValueError('invalid shared-test release namespace')
        shared = project / 'shared-test'
        parents += (shared, shared / shared_lease)
    if any(path.is_symlink() for path in parents):
        raise ValueError('unsafe preview release namespace')
    return parents[-1]


class PreviewRelease:
    def __init__(self, pr, sha, manifest_hash, controller_hash, *, shared_lease=None):
        self.pr = helper.pr_number(str(pr))
        if not prod.SHA.fullmatch(sha) or any(not re.fullmatch('[0-9a-f]{64}', value) for value in [manifest_hash, controller_hash]):
            raise ValueError('invalid preview immutable identity')
        self.sha = sha
        self.project = BASE / ('pr-' + self.pr)
        self.shared_lease = shared_lease
        self.releases = release_base(pr, shared_lease) / 'releases'
        self.root = self.releases / sha
        self.source = self.root / 'source'
        self.control = self.root / 'control'
        self.manifest_hash = manifest_hash
        self.controller_hash = controller_hash

    def verify(self):
        if helper.mac_shared_profile() and self.shared_lease is None:
            raise ValueError('Mac preview host requires a shared-test lease')
        namespace = release_base(self.pr, self.shared_lease)
        for path in (BASE, self.project, namespace, self.releases, self.root, self.source, self.control):
            if path.is_symlink() or not path.is_dir(): raise ValueError('invalid preview directory')
        if prod.digest(self.source / '.release-manifest') != self.manifest_hash or prod.digest(self.control / 'controller.sha256') != self.controller_hash:
            raise ValueError('preview manifest changed')
        expected = set()
        for line in (self.control / 'controller.sha256').read_text().splitlines():
            digest, sep, relative = line.partition('  ')
            if not sep or not re.fullmatch('[0-9a-f]{64}', digest) or not re.fullmatch('[A-Za-z0-9_./-]+', relative) or relative.startswith('/') or '..' in relative.split('/'):
                raise ValueError('invalid trusted manifest')
            if prod.digest(self.control / relative) != digest: raise ValueError('trusted controller changed')
            expected.add(relative)
        if {p.relative_to(self.control).as_posix() for p in self.control.rglob('*') if p.is_file()} != expected | {'controller.sha256'}:
            raise ValueError('trusted controller file set changed')
        prod.run(['python3', str(self.control / 'scripts/check-release-tree.py'), 'verify', '--root', str(self.source), '--manifest', str(self.source / '.release-manifest')])
        if prod.regular(self.source / '.release-sha').read_text() != self.sha + '\n': raise ValueError('release marker changed')
        if prod.digest(self.control / 'compose.preview.yml') != prod.digest(HERE.parent / 'compose.preview.yml'):
            raise ValueError('preview network template is stale')
        self.require_network()

    def require_network(self):
        self.require_edge_filter()
        require_host_network()
        # Compose creates internal networks on first start. Refuse older
        # pre-existing bridges which would bypass the scoped input hook.
        existing = prod.run(['docker', 'network', 'ls', '--format', '{{.Name}}']).stdout.decode().splitlines()
        for role in ('private', 'model', 'scan'):
            name = f'openqms-pr-{self.pr}_{role}'
            if name in existing:
                checked_bridge(name, 'oqp-' + role[0] + self.pr, internal=True)

    @staticmethod
    def require_edge_filter():
        # Ordering Before=Docker alone does not make its startup fail closed.
        # Check the live policy before any preview operation, not only its file.
        active = prod.run(['systemctl','is-active','openqms-preview-edge-bridge-firewall.service']).stdout
        if active.strip() != b'active':
            raise ValueError('preview bridge filtering service unavailable')
        objects = json.loads(prod.run(['nft','--json','list','table','bridge','openqms_preview_edge']).stdout)['nftables']
        tables = [item['table'] for item in objects if 'table' in item]
        chains = [item['chain'] for item in objects if 'chain' in item]
        rules = [item['rule'] for item in objects if 'rule' in item]
        if len(tables) != 1 or tables[0].get('flags') or tables[0].get('family') != 'bridge' or tables[0].get('name') != 'openqms_preview_edge' or len(chains) != 1 or len(rules) != 4:
            raise ValueError('preview bridge filtering inventory changed')
        chain = chains[0]
        if any(chain.get(key) != value for key,value in dict(family='bridge',table='openqms_preview_edge',name='forward',type='filter',hook='forward',prio=0,policy='accept').items()):
            raise ValueError('preview bridge filtering hook changed')
        def match(left, right, op='=='):
            return {'match':{'op':op,'left':left,'right':right}}
        scope = [match({'meta':{'key':key}},'br-oq-edge') for key in ('ibrname','obrname')]
        ipv4 = match({'payload':{'protocol':'ether','field':'type'}},'ip')
        expected = [
            scope+[match({'payload':{'protocol':'ether','field':'type'}},'arp'),{'accept':None}],
            scope+[ipv4,match({'ct':{'key':'state'}},['established','related'],'in'),{'accept':None}],
            scope+[ipv4,match({'payload':{'protocol':'tcp','field':'dport'}},8080),{'accept':None}],
            scope+[{'drop':None}],
        ]
        for rule, expressions in zip(rules, expected):
            if any(rule.get(key) != value for key,value in dict(family='bridge',table='openqms_preview_edge',chain='forward').items()) or [expr for expr in rule['expr'] if set(expr) != {'counter'}] != expressions:
                raise ValueError('preview bridge filtering rules changed')

    def settings(self):
        path = prod.regular(self.project / 'preview.env')
        if path.stat().st_mode & 0o077: raise ValueError('unsafe preview secret permissions')
        values = {}
        for line in path.read_text().splitlines():
            key, sep, value = line.partition('=')
            if not sep or key in values: raise ValueError('invalid preview settings')
            values[key] = value
        if set(values) != {'POSTGRES_PASSWORD','REDIS_PASSWORD','NEO4J_PASSWORD','SECRET_KEY','PREVIEW_DB_PORT'}:
            raise ValueError('unexpected preview settings')
        if values['PREVIEW_DB_PORT'] not in {'25432', '25433'} or any(not re.fullmatch('[0-9a-f]{64}', values[key]) for key in values if key != 'PREVIEW_DB_PORT'):
            raise ValueError('invalid preview settings values')
        values['MODEL_RELAY_TOKEN'] = prod.model_token(values['SECRET_KEY'], 'preview')
        values['PREVIEW_LOGIN_PROXY_TOKEN'] = hmac.digest(
            values['SECRET_KEY'].encode(), b'openqms/preview/login-proxy', 'sha256').hex()
        return values

    def provision(self):
        helper.capacity(self.pr, helper.active_prs())
        path = self.project / 'preview.env'
        if path.exists(): self.settings(); return
        used = set()
        for env in BASE.glob('pr-*/preview.env'):
            for line in prod.regular(env).read_text().splitlines():
                if line.startswith('PREVIEW_DB_PORT='): used.add(line.split('=', 1)[1])
        available = {'25432','25433'} - used
        if not available: raise ValueError('preview database slots exhausted')
        port = sorted(available)[0]
        with socket.socket() as probe: probe.bind(('127.0.0.1', int(port)))
        values = {key: secrets.token_hex(32) for key in ['POSTGRES_PASSWORD','REDIS_PASSWORD','NEO4J_PASSWORD','SECRET_KEY']}
        values['PREVIEW_DB_PORT'] = port
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream: stream.write(''.join(f'{key}={value}\n' for key, value in values.items()))

    def tags(self):
        return {kind: f'openqms-pr-{self.pr}-{kind}:{self.sha}' for kind in ['backend','web']}

    def image_ids(self):
        result = {}
        for kind, tag in self.tags().items():
            item = json.loads(prod.run(['docker','image','inspect',tag]).stdout)[0]
            if not prod.IMAGE.fullmatch(item['Id']) or item['Config'].get('Labels',{}).get('org.opencontainers.image.revision') != self.sha:
                raise ValueError('preview image provenance mismatch')
            result[kind] = item['Id']
        return result

    def assert_images(self, expected):
        if set(expected) != {'backend','web'} or self.image_ids() != expected: raise ValueError('preview image identity changed')

    def compose_command(self, args, images=None):
        self.verify()
        env = {'PATH': os.environ['PATH'], **self.settings(), 'PR_NUMBER':self.pr, 'PREVIEW_INITIALIZER_PATH':str(self.control / 'scripts/oracle-preview-initialize.py'), 'PREVIEW_TUNNEL_PATH':str(self.control / 'scripts/oracle-preview-db-tunnel.py')}
        # Pin the single running trusted edge, never a shared Docker subnet.
        if 'PREVIEW_LOGIN_PROXY_TOKEN' in env:
            edge, = json.loads(prod.run(['docker', 'inspect', helper.CADDY]).stdout)
            if not edge['State']['Running'] or edge['Name'] != '/' + helper.CADDY:
                raise ValueError('unexpected preview edge')
            address = edge['NetworkSettings']['Networks']['openqms-preview-edge']['IPAddress']
            env['PREVIEW_EDGE_IP'] = str(ipaddress.IPv4Address(address))
        env['CLAMD_CONFIG_PATH'] = str(self.control / 'docker/clamav/clamd.conf')
        env['PREVIEW_CADDYFILE'] = str(self.control / PREVIEW_CADDYFILE)
        # Keep the server and cypher-shell on one vCPU during Mac VM cold starts.
        # The existing half-core quota and PID limit still apply.
        if self.shared_lease is not None and helper.mac_shared_profile() and 2 in os.sched_getaffinity(0):
            env['PREVIEW_NEO4J_CPUSET'] = '2'
        env['MODEL_RELAY_PATH'] = str(self.control / 'deploy/model-relay.py')
        ids = images or self.tags()
        env.update(BACKEND_IMAGE=ids['backend'], WEB_IMAGE=ids['web'])
        extra, variables = r6.compose_inputs(self, images and images['backend'])
        env.update(variables)
        return ['docker','compose','--project-name','openqms-pr-'+self.pr,'--project-directory',str(self.source),'--env-file',str(self.project / 'preview.env'),'-f',str(self.control / 'compose.preview.yml'),*extra,*args], env

    def compose(self, *args, images=None):
        argv, env = self.compose_command(args, images)
        return prod.run(argv, env=env)

    def backup(self):
        self.verify()
        r6.prepare(self, helper.active_prs)
        self.provision()
        # Preview state is disposable; immutable source/manifests are retained.

    def build(self):
        self.verify()
        self.provision()
        mac = self.shared_lease is not None and helper.mac_shared_profile()
        memory_limit = 3758096384 if mac else 2147483648
        for kind, dockerfile, context in [('backend','backend/Dockerfile','backend'),('web','frontend/Dockerfile.prod','.')]:
            build_args = ['--build-arg', 'PIP_INDEX_URL=https://pypi.org/simple'] if kind == 'backend' else []
            if kind == 'web' and self.shared_lease is not None:
                build_args = shared_demo_web_build_args()
            self.require_network()
            require_builder(memory_limit)
            prod.run(['docker','buildx','build','--builder',BUILDER,'--load','--label','org.opencontainers.image.revision='+self.sha,'--build-arg','RELEASE_SHA='+self.sha,*build_args,'-t',self.tags()[kind],'-f',str(self.source / dockerfile),str(self.source / context)])
        ids = self.image_ids()
        self.require_network()
        r6.verify_image(self, ids['backend'])
        self.compose('up','-d','--wait','--wait-timeout','240','db','redis','neo4j','db-tunnel',images=ids)
        return ids

    def db_container(self):
        rows = helper.resources('container', self.pr)
        matches = [row for row in rows if helper.labels(row,'container').get('com.docker.compose.service') == 'db']
        if len(matches) != 1 or not helper.owned(helper.labels(matches[0],'container'),self.pr) or not matches[0]['State']['Running']:
            raise ValueError('preview database runtime identity failed')
        network = matches[0]['NetworkSettings']
        if set(network['Networks']) != {'openqms-pr-'+self.pr+'_private'} or any(network['Ports'].values()) or matches[0]['HostConfig'].get('PortBindings'):
            raise ValueError('preview database must remain private without published ports')
        return matches[0]

    def tunnel_container(self):
        rows = helper.resources('container', self.pr)
        matches = [row for row in rows if helper.labels(row,'container').get('com.docker.compose.service') == 'db-tunnel']
        if len(matches) != 1:
            raise ValueError('unique preview database tunnel required')
        item = matches[0]
        config, host, network = item['Config'], item['HostConfig'], item['NetworkSettings']
        if not helper.owned(helper.labels(item,'container'),self.pr) or not item['State']['Running'] or item['State'].get('Health',{}).get('Status') != 'healthy':
            raise ValueError('preview database tunnel runtime identity failed')
        if config.get('Image') != TUNNEL_IMAGE or item['Image'] != json.loads(prod.run(['docker','image','inspect',TUNNEL_IMAGE]).stdout)[0]['Id']:
            raise ValueError('preview database tunnel image changed')
        if config.get('User') != '65534:65534' or config.get('Entrypoint') != ['python','-I','-B','/run/openqms-preview-db-tunnel.py'] or not host.get('ReadonlyRootfs') or host.get('Privileged') or host.get('CapDrop') != ['ALL'] or 'no-new-privileges:true' not in host.get('SecurityOpt',[]) or host.get('RestartPolicy',{}).get('Name') != 'no':
            raise ValueError('preview database tunnel isolation changed')
        if not (0 < host.get('Memory',0) <= 67108864 and 0 < host.get('NanoCpus',0) <= 250000000 and 0 < host.get('PidsLimit',0) <= 64 and host.get('CpuQuota') == 0 and host.get('CpuPeriod') == 0):
            raise ValueError('preview database tunnel resource bounds changed')
        if set(network['Networks']) != {'openqms-pr-'+self.pr+'_private','openqms-preview-edge'}:
            raise ValueError('preview database tunnel networks changed')
        mounts = item.get('Mounts',[])
        if len(mounts) != 1 or mounts[0].get('Type') != 'bind' or mounts[0].get('Source') != str(self.control / 'scripts/oracle-preview-db-tunnel.py') or mounts[0].get('Destination') != '/run/openqms-preview-db-tunnel.py' or mounts[0].get('RW'):
            raise ValueError('preview database tunnel helper mount changed')
        binding = {'5432/tcp':[{'HostIp':'127.0.0.1','HostPort':self.settings()['PREVIEW_DB_PORT']}]}
        if network['Ports'] != binding or host.get('PortBindings') != binding:
            raise ValueError('preview target tunnel endpoint changed')
        return item

    def credentials(self):
        self.verify()
        self.db_container()
        self.tunnel_container()
        values = self.settings()
        return dict(POSTGRES_USER='qms', POSTGRES_DB='qms_preview', POSTGRES_PASSWORD=values['POSTGRES_PASSWORD'], FORWARD_PORT=int(values['PREVIEW_DB_PORT']))

    def identity(self, expected):
        self.verify()
        self.assert_images(expected)
        db = self.db_container()
        return json.loads(prod.run(['docker','exec',db['Id'],'psql','-XAt','-U','qms','-d','qms_preview','-c',prod.SQL]).stdout)

    def app_command(self, expected, *command, input_data=None, enroll=False):
        self.verify()
        self.assert_images(expected)
        nonce = secrets.token_hex(16)
        name = 'openqms-pr-' + self.pr + '-operation-' + nonce
        args = ['run', '--rm', '--no-deps', '--name', name,
                '--label', 'openqms.operation.owner=' + nonce, '-e', 'PREVIEW_PR=' + self.pr]
        if input_data is not None:
            args += ['-T', '-i']
        argv, env = self.compose_command([*args, 'backend', *command], expected)
        if enroll:
            if env.get('R6_POLICY_ACCESS') != 'ro':
                raise ValueError('R6 enrollment requires an approved lease')
            # Compose may retain the first mount's read-only flag for duplicate targets.
            # Only this one-off process can publish the lease policy.
            env['R6_POLICY_ACCESS'] = 'rw'
        def interrupted(signum, frame):
            raise RuntimeError('preview operation interrupted')
        handlers = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGHUP, signal.SIGTERM)}
        try:
            result = subprocess.run(argv, env=env, input=input_data, capture_output=True, timeout=900)
            if result.returncode:
                raise RuntimeError('bounded preview application operation failed')
        finally:
            # Finish exact-owner cleanup even when SSH sends another hangup.
            for sig in handlers: signal.signal(sig, signal.SIG_IGN)
            try:
                # Docker client timeout/disconnect must not orphan candidate code.
                found = subprocess.run(['docker','inspect',name], capture_output=True, timeout=30)
                if found.returncode == 0:
                    item = json.loads(found.stdout)[0]
                    labels = item.get('Config',{}).get('Labels',{})
                    if not helper.owned(labels,self.pr) or labels.get('openqms.operation.owner') != nonce or item.get('Image') != expected['backend'] or not re.fullmatch('[0-9a-f]{64}',item.get('Id','')):
                        raise ValueError('preview operation cleanup ownership changed')
                    subprocess.run(['docker','rm','-f',item['Id']], check=True, capture_output=True, timeout=30)
            finally:
                for sig, handler in handlers.items(): signal.signal(sig, handler)

    def migrate(self, expected):
        self.app_command(expected,'python','-m','alembic','upgrade','head')

    def preflight(self, expected):
        self.app_command(expected,'python','-m','app.services.capa_doc_gate_preflight')

    def initialize(self, expected):
        command = ('python', '/run/openqms-preview-initialize.py')
        if self.shared_lease is None:
            self.app_command(expected, *command)
        else:
            self.verify()
            self.assert_images(expected)
            hashes = shared_accounts(self.pr, self.sha, self.shared_lease)
            if r6.grant(self):
                r6.enroll(self, expected, load_shared_accounts(self.pr, self.sha, self.shared_lease))
            else:
                self.app_command(expected, *command, '--shared-accounts', input_data=hashes)

    def assert_application_running(self, expected):
        rows = helper.resources('container',self.pr)
        running = {}
        for service, kind in [('backend','backend'),('graph-worker','backend'),('web','web')]:
            matches = [row for row in rows if helper.labels(row,'container').get('com.docker.compose.service') == service]
            if len(matches) != 1 or not helper.owned(helper.labels(matches[0],'container'),self.pr) or not matches[0]['State']['Running'] or matches[0]['Image'] != expected[kind]:
                raise ValueError('preview running image mismatch')
            running[service] = matches[0]

        grant = r6.grant(self)
        browser = r6.browser_inputs(*grant) if grant else {}
        web = running['web']
        caddy = self.control / ('deploy/r6-preview/Caddyfile' if browser else PREVIEW_CADDYFILE)
        mounts = [m for m in web.get('Mounts', []) if m.get('Destination') == '/etc/caddy/Caddyfile']
        if (len(mounts) != 1 or mounts[0].get('Source') != str(caddy)
                or mounts[0].get('Type') != 'bind' or mounts[0].get('RW') is not False):
            raise ValueError('preview Caddy mount missing or stale')
        if grant:
            backend = running['backend']
            if browser:
                expected_env = dict(browser, R6_LEASE=self.shared_lease, R6_TENANT='r6-' + self.shared_lease)
                if any(f'{key}={value}' not in web['Config'].get('Env', []) for key, value in expected_env.items()):
                    raise ValueError('preview R6 browser gate missing or stale')
                if 'R6_REPORT_ID' in browser:
                    checks = [row for row in rows if helper.labels(row, 'container').get('com.docker.compose.service') == 'r6-access']
                    if len(checks) != 1:
                        raise ValueError('R6 identity check missing')
                    check = checks[0]
                    source = str(self.control / 'deploy/r6-preview/access.py')
                    if (not helper.owned(helper.labels(check, 'container'), self.pr)
                            or check['Config'].get('Image') != r6.LOOPBACK_IMAGE
                            or f'R6_TENANT=r6-{self.shared_lease}' not in check['Config'].get('Env', [])
                            or check['State'].get('Health', {}).get('Status') != 'healthy'
                            or set(check['NetworkSettings']['Networks']) != {f'openqms-pr-{self.pr}_private'}
                            or not any(m.get('Source') == source and m.get('Destination') == '/run/r6-access.py'
                                       and m.get('Type') == 'bind' and m.get('RW') is False for m in check.get('Mounts', []))):
                        raise ValueError('R6 identity check unavailable or stale')
            policy_dir = str(grant[0] / 'policies')
            mounts = [m for m in backend.get('Mounts', [])
                      if m.get('Destination') == '/run/openqms-r6-acceptance' or m.get('Source') == policy_dir]
            if (len(mounts) != 1 or mounts[0].get('Type') != 'bind'
                    or mounts[0].get('Destination') != '/run/openqms-r6-acceptance'
                    or mounts[0].get('Source') != policy_dir or mounts[0].get('RW') is not False):
                raise ValueError('preview R6 policy requires a single read-only lease mount')
            forwarders = [row for row in rows if helper.labels(row, 'container').get('com.docker.compose.service') == 'r6-loopback']
            if len(forwarders) != 1:
                raise ValueError('preview R6 loopback inventory mismatch')
            forwarder = forwarders[0]
            backend_networks = {'container:' + backend['Id'], 'container:' + backend['Name'].lstrip('/')}
            if (not helper.owned(helper.labels(forwarder, 'container'), self.pr)
                    or forwarder['Config'].get('Image') != r6.LOOPBACK_IMAGE
                    or forwarder['HostConfig'].get('NetworkMode') not in backend_networks
                    or not forwarder['State']['Running']
                    or forwarder['State'].get('Health', {}).get('Status') != 'healthy'):
                raise ValueError('preview R6 loopback unavailable')
            if r6.required(self):
                self.assert_r6_runtime(*grant, backend, forwarder, rows)

    def assert_r6_runtime(self, root, approval, backend, forwarder, rows):
        r6.check_policies(root, approval)
        token = self.settings()['MODEL_RELAY_TOKEN']
        env = dict(TENANT_MODE='dev', AGENT_TASK_RUNTIME_ENABLED='true', AGENT_R5_CONTROLLED_ENABLED='true',
                   R6_GENERATION_ENABLED='true', OPENQMS_R6_ACCEPTANCE_LEASE=self.shared_lease,
                   AGENT_R5_CONTROLLED_POLICY_FILE='/run/openqms-r6-acceptance/policies.json',
                   R5_MODEL_CREDENTIAL_R6_ACCEPTANCE=r6.private_text(root / 'client'),
                   LLM_MODEL='gpt-6.1-terra', EMBEDDING_MODEL='text-embedding-3-small')
        for service in ('LLM', 'EMBEDDING'):
            env[service + '_PROVIDER'] = 'openai'
            env[service + '_API_KEY'] = token
            env[service + '_BASE_URL'] = 'http://model-relay:18564/v1'
        if (backend['Config'].get('User') != '2002:2002'
                or any(f'{key}={value}' not in backend['Config']['Env'] for key, value in env.items())
                or backend['Image'] != r6.private_text(root / 'verified-backend')):
            raise ValueError('R6 backend model configuration changed')

        def mounted(container, source, destination):
            return any(m.get('Source') == str(source) and m.get('Destination') == destination
                       and m.get('Type') == 'bind' and m.get('RW') is False for m in container.get('Mounts', []))

        if (not mounted(forwarder, root / 'socket', '/run/r6-socket')
                or not mounted(forwarder, self.control / 'deploy/r6-preview/loopback.py', '/run/loopback.py')
                or not r6.relay_available(root / 'socket/responses.sock')):
            raise ValueError('R6 lease relay unavailable')
        relay, = [row for row in rows if helper.labels(row, 'container').get('com.docker.compose.service') == 'model-relay']
        if (not helper.owned(helper.labels(relay, 'container'), self.pr)
                or relay['Config'].get('Image') != r6.LOOPBACK_IMAGE
                or relay['State'].get('Health', {}).get('Status') != 'healthy'
                or 'MODEL_RELAY_TOKEN=' + token not in relay['Config']['Env']
                or not mounted(relay, self.control / 'deploy/model-relay.py', '/run/model-relay.py')
                or not mounted(relay, '/etc/openqms/model-relay/preview', '/run/model-credentials')):
            raise ValueError('preview model relay missing or stale')
        # /healthz only reports liveness. /readyz also checks the relay's
        # protected upstream credential without exposing it to the candidate.
        subprocess.run(['docker', 'exec', relay['Id'], 'python', '-IB', '-c',
                        "import urllib.request;urllib.request.urlopen('http://127.0.0.1:18564/readyz',timeout=2).close()"],
                       check=True, capture_output=True, timeout=10)

    def rollout(self, expected, *, publish_route=True):
        self.verify()
        self.assert_images(expected)
        services = ['backend','graph-worker','web']
        if r6.grant(self):
            services.append('r6-loopback')
        self.compose('up','-d','--no-build','--wait','--wait-timeout','180',*services,images=expected)
        self.assert_application_running(expected)
        if publish_route:
            helper.publish(helper.ROUTES / ('pr-'+self.pr+'.caddy'), helper.route(self.pr), helper.validate, helper.reload)
        metadata = {'sha': self.sha, 'images': expected, 'manifest': self.manifest_hash,
                    'controller': self.controller_hash}
        if self.shared_lease is not None:
            metadata['shared_lease'] = self.shared_lease
        helper.atomic(self.project / 'current-release.json', json.dumps(metadata))
