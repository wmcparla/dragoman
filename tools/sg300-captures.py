#!/usr/bin/env python3
"""Turn the real SG300 captures into test fixtures, with the client MAC addresses masked.

The captures are read-only `show` output taken from a Cisco SG300-10PP on 2026-12-24. They hold the MAC
addresses of the clients on the network, which must not go into a public repository (CONTRIBUTING.md,
"Fixtures and captures"). Every MAC address, the switch's own included, becomes a locally administered one,
02:00:00:00:NN:NN, numbered in the order the addresses are met (the captures are read in sorted order). One
address becomes the same new one in every fixture, so the tests stay stable and compare what they did before.
The new address is not computed from the old one, so it cannot be turned back into it.

    python3 tools/sg300-captures.py --check      # the fixtures are what the script would write
    python3 tools/sg300-captures.py              # write them

The source is the capture directory given with --src (the default is the directory the first captures were taken in). The
script never writes outside the repository.
"""

import argparse
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "sg300")
DEFAULT_SRC = "/path/to/dragoman-captures/2026-12-24/redacted/sg300"

# The capture's file name (without the .txt) -> the fixture's name. The captures are named after the command
# with dashes; the fixtures use the names the emulator and the tests use.
NAMES = {
    "show-interfaces-status": "interfaces-status",
    "show-interfaces-counters": "interfaces-counters",
    "show-interfaces-counters-gigabitethernet-2": "interfaces-counters-gi2",
    "show-vlan": "vlan",
    "show-power-inline": "power-inline",
    "show-mac-address-table": "mac-address-table",
    "show-lldp-neighbors": "lldp-neighbors",
    "show-lldp-neighbors-detail": "lldp-neighbors-detail",
    "show-system": "system",
    "show-version": "version",
    "show-cpu-utilization": "cpu-utilization",
    "show-ip-interface": "ip-interface",
    "show-snmp": "snmp",
    "show-running-config": "running-config",
    "show-interfaces-configuration": "interfaces-configuration",
    "show-interfaces-switchport-gi1": "interfaces-switchport-gi1",
    "show-interfaces-switchport-gi2": "interfaces-switchport-gi2",
    "show-interfaces-switchport-gi10": "interfaces-switchport-gi10",
    "show-interfaces-port-channel": "interfaces-port-channel",
    "show-power-inline-gigabitethernet-2": "power-inline-gi2",
    "show-cdp-neighbors": "cdp-neighbors",
    "show-memory-statistics": "memory-statistics",
    "show-inventory": "inventory",
    "show-clock": "clock",
    "show-spanning-tree": "spanning-tree",
    "show-spanning-tree-detail": "spanning-tree-detail",
    "show-errdisable-interfaces": "errdisable-interfaces",
    "show-storm-control": "storm-control",
    "show-port-security": "port-security",
    "show-ip-route": "ip-route",
    "show-bridge-multicast-address-table": "bridge-multicast-address-table",
    "show-logging": "logging",
}

MAC = re.compile(r"\b([0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5})\b")
# The 300 series names itself "switch" and the last three bytes of its own MAC address in hex (`switchxxxxxx`), in the
# prompt, `show system` and the running config. That is the switch's MAC again, so it is masked as well, to the name the
# masked MAC 02:00:00:00:00:07 would give.
HOSTNAME = re.compile(r"\bswitch[0-9a-fA-F]{6}\b")
HOSTNAME_MASKED = "switch000007"
# Anything that could be a secret. The captures are already redacted, but the check is cheap and the repository is
# public (CONTRIBUTING.md, "Fixtures and captures"). A line that names a secret ("no passwords complexity enable") is not one:
# only a line that carries a value after the name is looked at.
SECRET = re.compile(r"(password|secret|community|token|private[ -]key|ssh-rsa AAAA)", re.I)
# The SNMP community and the passwords were already replaced; these are the marks the redaction left.
REDACTED = re.compile(r"<REDACTED>|<SERIAL>|<PUBLIC-IP>")
# A line that only names a secret: "no passwords complexity enable", "username dragoman password <REDACTED>".
NAMES_ONLY = re.compile(r"^(no\s+)?(passwords?|secret|community|token)s?\b\s*\w*(\s+(complexity|enable|length))?$",
                        re.I)
# A table heading that names a secret: "Community-String    Community-Access    View name    IP address    Mask".
HEADING_ONLY = re.compile(r"^[\w -]{0,40}\b(community|token|secret|password)s?[\w -]*$", re.I)


def mask(mac, table):
    """The locally administered address that stands for this one: 02:00:00:00:NN:NN, in the order met."""
    low = mac.lower()
    if int(low[:2], 16) & 1:
        return low      # a multicast address belongs to a protocol, not to a device
    if low not in table:
        n = len(table) + 1
        if n > 0xFFFF:
            raise SystemExit("more than 65535 distinct addresses: the numbering has no room")
        table[low] = "02:00:00:00:%02x:%02x" % (n >> 8, n & 0xFF)
    return table[low]


def mask_text(text, table):
    """The text with every MAC address, and the host name the switch makes from its own, replaced by its masked form."""
    return MAC.sub(lambda m: mask(m.group(1), table), HOSTNAME.sub(HOSTNAME_MASKED, text))


def check_secrets(name, text):
    """The lines of the text that still carry a secret value, if any.

    A line that only names a secret ("no passwords complexity enable") or is a table heading that names one
    ("Community-String   Community-Access   View name") is not a secret; a line that gives one a value is.
    """
    bad = []
    for line in text.splitlines():
        stripped = line.strip()
        if not SECRET.search(stripped) or REDACTED.search(stripped):
            continue
        if NAMES_ONLY.match(stripped) or HEADING_ONLY.match(stripped):
            continue        # the line names a secret but carries none
        bad.append(stripped[:80])
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", default=DEFAULT_SRC, help="the capture directory (read-only)")
    ap.add_argument("--check", action="store_true", help="say whether the fixtures are up to date, write nothing")
    args = ap.parse_args()

    if not os.path.isdir(args.src):
        print(f"no capture directory at {args.src}", file=sys.stderr)
        return 2
    os.makedirs(FIXTURES, exist_ok=True)
    table, stale, written = {}, [], []
    for source, name in sorted(NAMES.items()):
        path = os.path.join(args.src, source + ".txt")
        if not os.path.exists(path):
            print(f"missing capture: {source}.txt", file=sys.stderr)
            return 2
        with open(path) as fh:
            text = fh.read()
        bad = check_secrets(name, text)
        if bad:
            print(f"{name}: a secret is still in it: {bad[0]}", file=sys.stderr)
            return 2
        out = mask_text(text, table)
        target = os.path.join(FIXTURES, name + ".txt")
        current = ""
        if os.path.exists(target):
            with open(target) as fh:
                current = fh.read()
        if current != out:
            stale.append(name)
            if not args.check:
                with open(target, "w") as fh:
                    fh.write(out)
                written.append(name)
    if args.check:
        print("stale fixtures: " + (", ".join(stale) if stale else "none"))
        return 1 if stale else 0
    print(f"{len(NAMES)} fixtures, {len(table)} masked MAC addresses")
    if written:
        print("written: " + ", ".join(written))
    return 0


if __name__ == "__main__":
    sys.exit(main())
