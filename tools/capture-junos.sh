#!/bin/bash
# Save what a Juniper switch answers, as XML, for writing and testing agent/junos.py. Sends only `show` commands.
#
#   tools/capture-junos.sh USER@SWITCH OUTPUT_DIR
#
# USER must land in the Junos CLI, not in a shell as root does. The files hold real MAC addresses, IP addresses, serial
# numbers and names: keep OUTPUT_DIR out of the repository, and scrub what becomes a fixture.
set -euo pipefail
[ $# -eq 2 ] || { echo "usage: $0 USER@SWITCH OUTPUT_DIR" >&2; exit 2; }
target=$1 out=$2
umask 077
mkdir -p "$out"
control=$(mktemp -d /tmp/junos.XXXXXX)
opts=(-o "ControlPath=$control/s")
trap 'ssh "${opts[@]}" -O exit "$target" 2>/dev/null || true; rm -rf "$control"' EXIT
ssh "${opts[@]}" -o ControlMaster=yes -o ControlPersist=300 -fN "$target"   # one login for every command

failed=0
no_keys() {   # an element named as a key, secret or password, or with an encrypted or hashed value, keeps only its name
    sed -E -e 's#<([a-z0-9-]*(key|secret|password)[a-z0-9-]*)( [^>]*)?>[^<]*</\1>#<\1\3>removed</\1>#g' \
        -e 's#>[[:space:]]*\$[0-9]\$[^<]*<#>removed<#g'
}
save() {   # NAME COMMAND [FILTER]
    if ssh -n "${opts[@]}" "$target" "$2" | "${3:-cat}" > "$out/$1" && grep -q '<rpc-reply' "$out/$1" \
            && ! grep -q '<xnm:error\|<rpc-error' "$out/$1"; then
        printf 'ok      %s\n' "$2"
    else
        printf 'CHECK   %s (see %s)\n' "$2" "$out/$1"
        failed=1
    fi
}
while IFS='|' read -r name command; do
    save "$name.xml" "$command | display xml | no-more"
    save "$name.rpc.xml" "$command | display xml rpc | no-more"
done <<'COMMANDS'
version|show version
poe-controller|show poe controller
poe-interface|show poe interface
lacp|show lacp interfaces
macs|show ethernet-switching table
lldp|show lldp neighbors
stp|show spanning-tree interface
interfaces|show interfaces extensive
uptime|show system uptime
engine|show chassis routing-engine
COMMANDS
# Only these parts of the configuration: no logins, SNMP communities or routing keys. The interfaces part can hold keys
# of its own (VRRP authentication, PPP): no_keys takes their values out before the file is written.
for part in interfaces vlans poe "protocols rstp" "protocols lldp" "protocols layer2-control"; do
    save "config-${part// /-}.xml" "show configuration $part | display inheritance no-comments | display xml | no-more" no_keys
done
exit $failed
