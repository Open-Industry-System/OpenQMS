#!/usr/bin/env bash
# Administrator prerequisite, never invoked from a candidate PR or workflow key.
set -euo pipefail
[[ $(id -u) == 0 ]]
rules=/etc/openqms/preview-edge-bridge.nft
routed=/etc/openqms/preview-network.nft
for file in "$rules" "$routed"; do
    [[ -f "$file" && ! -L "$file" ]]
    [[ $(stat -c '%u:%g:%a' "$file") == 0:0:644 ]]
done
exec 9>/run/lock/openqms-preview-edge-bridge.lock
flock -x 9
transaction() {
    if nft list table bridge openqms_preview_edge >/dev/null 2>&1; then
        printf 'delete table bridge openqms_preview_edge\n'
    fi
    if nft list table inet openqms_preview_v1 >/dev/null 2>&1; then
        printf 'delete table inet openqms_preview_v1\n'
    fi
    cat "$rules" "$routed"
}
# Atomic replacement of both dedicated tables; never flush the global ruleset.
transaction | nft --check --file -
transaction | nft --file -
