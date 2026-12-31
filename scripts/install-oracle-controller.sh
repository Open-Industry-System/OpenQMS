#!/usr/bin/env bash
# One-time trusted root bootstrap; never executed from a PR or by workflow credentials.
set +x
set -euo pipefail
[[ $(id -u) == 0 ]] || { echo 'controller installation requires root' >&2; exit 1; }
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
exec 9>/run/lock/openqms-deploy.lock
flock -x 9
mac_preview=$(python3 -B - "$repo/scripts/oracle-preview.py" <<'PY'
import runpy
import sys

print('true' if runpy.run_path(sys.argv[1])['mac_shared_profile']() else 'false')
PY
)
preview_memory=2g
ssh_permit_open='127.0.0.1:5432 127.0.0.1:25432 127.0.0.1:25433'
if [[ "$mac_preview" == true ]]; then
  preview_memory=3584m
  ssh_permit_open='127.0.0.1:25432 127.0.0.1:25433'
fi
# Refuse legacy address pools before replacing the running ruleset. The
# administrator drains previews and migrates the edge in a maintenance window.
if docker network inspect openqms-preview-edge >/dev/null 2>&1; then
  python3 -B - "$repo/scripts/oracle-production-remote.py" <<'PYTHON'
import runpy
import sys

runpy.run_path(sys.argv[1])['checked_bridge']('openqms-preview-edge', 'br-oq-edge')
PYTHON
fi
# Only this reviewed administrative installation changes the host ruleset.
install -d -m 0755 -o root -g root /etc/openqms
install -m 0644 -o root -g root "$repo/deploy/preview-edge-bridge.nft" "$repo/deploy/preview-network.nft" /etc/openqms/
install -m 0755 -o root -g root "$repo/scripts/preview-edge-bridge-firewall.sh" /usr/local/sbin/openqms-preview-edge-bridge-firewall
install -m 0644 -o root -g root "$repo/deploy/openqms-preview-edge-bridge-firewall.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable openqms-preview-edge-bridge-firewall.service
systemctl restart openqms-preview-edge-bridge-firewall.service
for scope in edge build; do
  network="openqms-preview-$scope"
  if ! docker network inspect "$network" >/dev/null 2>&1; then
    ipam=()
    if [[ "$scope" == edge ]]; then
      ipam=(--subnet 10.203.101.0/27 --gateway 10.203.101.1 --ip-range 10.203.101.16/29)
    fi
    docker network create --driver bridge "${ipam[@]}" --opt "com.docker.network.bridge.name=br-oq-$scope" "$network" >/dev/null
  fi
  [[ "$(docker network inspect --format '{{.Driver}} {{index .Options "com.docker.network.bridge.name"}} {{.EnableIPv6}}' "$network")" == "bridge br-oq-$scope false" ]] || {
    echo "Administrator review required for existing preview network $network" >&2
    exit 1
  }
done
install -d -m 0755 /usr/local/lib/openqms
controller=$(mktemp -d /usr/local/lib/openqms/.oracle-production.XXXXXXXX)
trap 'if [[ -n "${controller:-}" && -d "$controller" ]]; then rm -rf -- "$controller"; fi' EXIT
install -d -m 0755 "$controller/backend" "$controller/frontend" "$controller/scripts" "$controller/deploy" "$controller/deploy/r6-preview" "$controller/deploy/r6-acceptance"
mapfile -t files < "$repo/scripts/oracle-controller-files.txt"
for name in "${files[@]}"; do
  [[ -f "$repo/$name" && ! -L "$repo/$name" ]] || { echo 'trusted controller file unavailable' >&2; exit 1; }
  install -m 0644 "$repo/$name" "$controller/$name"
done
python3 - "$controller" <<'PY'
import hashlib,pathlib,sys
root=pathlib.Path(sys.argv[1])
manifest=''.join(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(root)}\n' for path in sorted(root.rglob('*'), key=lambda p:p.relative_to(root).as_posix()) if path.is_file() and path.name!='controller.sha256')
(root/'controller.sha256').write_text(manifest)
PY
chown -R root:root "$controller"
chmod -R go-w "$controller"
if [[ -e /usr/local/lib/openqms/oracle-production ]]; then
  [[ ! -L /usr/local/lib/openqms/oracle-production ]] || exit 1
  mv /usr/local/lib/openqms/oracle-production "/usr/local/lib/openqms/oracle-production.previous.$(date -u +%Y%m%dT%H%M%SZ).$$"
fi
mv "$controller" /usr/local/lib/openqms/oracle-production
controller=""
# Shared-test mode is activated separately after legacy previews are drained.
for name in oracle-shared-test-remote.py shared-test-queue.py; do
  [[ -f "$repo/scripts/$name" && ! -L "$repo/scripts/$name" ]] || exit 1
  install -m 0644 -o root -g root "$repo/scripts/$name" "/usr/local/lib/openqms/$name"
done
install -m 0755 "$repo/scripts/oracle-deploy-receiver.py" /usr/local/sbin/openqms-deploy-receiver
install -m 0755 "$repo/scripts/oracle-backup-current.py" /usr/local/sbin/openqms-backup-current
install -d -m 0755 /usr/local/bin
cat > /usr/local/bin/openqms-deploy-ssh <<'EOF'
#!/bin/sh
[ "$#" = 1 ] || exit 1
case "$1" in production|preview) ;; *) exit 1 ;; esac
exec sudo -n /usr/local/sbin/openqms-deploy-receiver "$1" "$SSH_ORIGINAL_COMMAND"
EOF
chmod 0755 /usr/local/bin/openqms-deploy-ssh
id openqms-deploy >/dev/null 2>&1 || useradd --create-home --shell /bin/sh openqms-deploy
for group in $(id -nG openqms-deploy); do
  case "$group" in root|sudo|docker|admin|wheel)
    echo 'existing deployment account has broad groups; administrator review required' >&2
    exit 1
    ;;
  esac
done
usermod --lock openqms-deploy
# The account is intentionally NOT added to docker or sudo groups.
install -d -m 0755 -o root -g root /home/openqms-deploy/.ssh
touch /home/openqms-deploy/.ssh/authorized_keys
chown root:root /home/openqms-deploy/.ssh/authorized_keys
chmod 0644 /home/openqms-deploy/.ssh/authorized_keys
python3 - /home/openqms-deploy/.ssh/authorized_keys "$mac_preview" <<'PYKEYS'
from pathlib import Path
import sys
production='restrict,port-forwarding,permitopen="127.0.0.1:5432",command="/usr/local/bin/openqms-deploy-ssh production"'
preview='restrict,port-forwarding,permitopen="127.0.0.1:25432",permitopen="127.0.0.1:25433",command="/usr/local/bin/openqms-deploy-ssh preview"'
allowed = (preview,) if sys.argv[2] == 'true' else (production, preview)
for line in Path(sys.argv[1]).read_text().splitlines():
    if not line.strip() or line.lstrip().startswith('#'): continue
    if not any(line.startswith(options + ' ssh-ed25519 ') for options in allowed):
        raise SystemExit('existing deployment key lacks required role/forwarding restrictions')
PYKEYS
install -d -m 0700 -o root -g root /var/lib/openqms-releases /var/lib/openqms-previews
install -d -m 0755 -o root -g root /etc/openqms /etc/openqms/preview-routes
if [[ "$mac_preview" == true ]]; then
  install -m 0644 "$repo/deploy/mac-preview-edge-Caddyfile" "$repo/deploy/mac-preview-edge.compose.yml" /etc/openqms/
else
  install -m 0644 "$repo/deploy/production-edge-Caddyfile" /etc/openqms/production-edge-Caddyfile
fi
cat > /etc/sudoers.d/openqms-deploy <<'EOF'
openqms-deploy ALL=(root) NOPASSWD: /usr/local/sbin/openqms-deploy-receiver *
EOF
chmod 0440 /etc/sudoers.d/openqms-deploy
visudo -cf /etc/sudoers.d/openqms-deploy >/dev/null
cat > /etc/ssh/sshd_config.d/90-openqms-deploy.conf <<EOF
Match User openqms-deploy
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PermitTTY no
    X11Forwarding no
    AllowAgentForwarding no
    AllowTcpForwarding local
    PermitOpen $ssh_permit_open
Match all
EOF
sshd -t
# Reload only after sshd validates; the operator retains their existing admin session.
systemctl reload ssh
# Resource-bounded isolated production and preview builder; no production app resources are reset.
if ! docker buildx inspect openqms-preview-builder >/dev/null 2>&1; then
  build_options=(--driver-opt "memory=$preview_memory" --driver-opt network=openqms-preview-build)
  docker buildx create --name openqms-preview-builder --driver docker-container "${build_options[@]}" >/dev/null
fi
docker buildx inspect --bootstrap openqms-preview-builder >/dev/null
if [[ "$(docker inspect --format '{{.HostConfig.NetworkMode}} {{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{end}}' buildx_buildkit_openqms-preview-builder0)" != 'openqms-preview-build openqms-preview-build' ]]; then
  echo 'Preview requires the BuildKit container attached only to openqms-preview-build' >&2
  exit 1
fi
# Noncanonical CFS fields can override NanoCPUs at runtime even when inspect looks bounded.
quota=$(docker inspect --format '{{.HostConfig.CpuQuota}}' buildx_buildkit_openqms-preview-builder0)
period=$(docker inspect --format '{{.HostConfig.CpuPeriod}}' buildx_buildkit_openqms-preview-builder0)
if [[ "$quota" != 0 || "$period" != 0 ]]; then
  echo 'preview builder has legacy CFS settings; administrator must review and recreate this dedicated builder' >&2
  exit 1
fi
docker update --cpus 2 --memory "$preview_memory" --pids-limit 512 buildx_buildkit_openqms-preview-builder0 >/dev/null
# Exercise the same read-only checks used by the installed release controller.
python3 -IB - "$preview_memory" <<'PYVERIFY'
import runpy
import sys

remote = runpy.run_path('/usr/local/lib/openqms/oracle-production/scripts/oracle-preview-remote.py')
remote['PreviewRelease'].require_edge_filter()
remote['prod'].require_host_network()
remote['prod'].require_builder({'2g': 2147483648, '3584m': 3758096384}[sys.argv[1]])
PYVERIFY
if [[ "$mac_preview" == true ]]; then
  printf '%s\n' 'Trusted Mac preview controller installed; start the dedicated preview gateway and verify the restricted preview key.'
else
  printf '%s\n' 'Trusted Oracle controller installed; install separate restricted public keys before enabling workflows.'
fi
