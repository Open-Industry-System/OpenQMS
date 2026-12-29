#!/bin/bash
# Install from the reviewed controller checkout on the dedicated Linux preview host.
set -euo pipefail
[[ $(id -u) = 0 && -d /var/lib/openqms-shared-test && -f /usr/local/sbin/openqms-deploy-receiver ]]
src=$(cd -- "$(dirname -- "$0")" && pwd)
# Container GID 2002 can connect to the restricted per-lease socket.
if ! getent group openqms-r6-socket >/dev/null; then
  groupadd --system --gid 2002 openqms-r6-socket
fi
[[ $(getent group openqms-r6-socket | cut -d: -f3) = 2002 ]]
if ! id openqms-r6-relay >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin openqms-r6-relay
fi
[[ $(id -u openqms-r6-relay) != 0 && $(id -u openqms-r6-relay) != 2002 ]]
install -d -m 0700 /etc/openqms/r6-preview /etc/openqms/r6-preview/candidates /etc/openqms/r6-preview/policies
install -d -m 0755 /usr/local/lib/openqms/r6-preview
install -o root -g root -m 0644 "$src/relay.py" /usr/local/lib/openqms/r6-preview/relay.py
install -o root -g root -m 0644 "$src/openqms-r6-relay@.service" /etc/systemd/system/openqms-r6-relay@.service
install -o root -g root -m 0644 "$src/sync.py" /usr/local/lib/openqms/r6-preview/sync.py
install -o root -g root -m 0644 "$src/openqms-r6-sync.service" /etc/systemd/system/openqms-r6-sync.service
systemctl daemon-reload
token=/etc/openqms/r6-preview/github-dispatch.token
if [[ -e $token ]]; then
  [[ -f $token && ! -L $token && -s $token && $(stat -c '%u:%a:%h' "$token") == 0:600:1 ]]
  systemctl enable openqms-r6-sync.service
  systemctl restart openqms-r6-sync.service
else
  echo 'R6 instant notifications not enabled. Scheduled and manual reconciliation remain available.'
fi
