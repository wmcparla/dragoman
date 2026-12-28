"""How the agent reaches the Catalyst, read from its running config (docs/cisco.md, "Management").

Out of band: CISCO_HOST is the address of an interface in a VRF, as a 3850's GigabitEthernet0/0 in Mgmt-vrf. Nothing
the agent writes (front ports, VLANs, SVIs, the global routing table, port ACLs) is on that path, so no translation
can cut the agent off.

In band: CISCO_HOST is an address of the switch in its global routing table (an SVI or a routed port). Then:
  * routing is not translated and not claimed: `ip routing` makes IOS ignore `ip default-gateway`, the switch's way
    back to an agent on another subnet, and the transit's default route only works once the operator carries VLAN
    4040 on the uplink;
  * UNIFI-ACL starts with permits for SSH and HTTPS to the management address, so no UniFi rule can lock the agent
    out of the switch it manages.
Unknown (CISCO_HOST is on no interface, e.g. behind NAT, or does not resolve) is treated as in band, keeping every
global-table address of the switch reachable.
"""

import ipaddress
import re
import socket
from typing import NamedTuple, Optional

from cisco_drift import parse_running

ADDR_RE = re.compile(r"ip address (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)( secondary)?")
VRF_RE = re.compile(r"(?:ip )?vrf forwarding (\S+)")


class Mgmt(NamedTuple):
    kind: str                 # "oob", "inband" or "unknown"
    interface: Optional[str]  # the interface that holds CISCO_HOST's address
    vrf: Optional[str]
    keep_open: tuple          # addresses UNIFI-ACL keeps SSH and HTTPS open to (none out of band)

    @property
    def routing_ok(self):
        return self.kind == "oob"

    def describe(self, host):
        if self.kind == "oob":
            return f"{host} is managed out of band ({self.interface}, vrf {self.vrf})"
        if self.kind == "inband":
            return f"{host} is managed in band ({self.interface}, global routing table)"
        return f"{host} is on no interface of the switch (NAT, or a name that does not resolve): treated as in band"


def addresses(host):
    """The IPv4 addresses CISCO_HOST names (an address, or a name resolved now); empty when it does not resolve."""
    try:
        return {str(ipaddress.IPv4Address(host))}
    except ValueError:
        pass
    try:
        return {i[4][0] for i in socket.getaddrinfo(host, None, socket.AF_INET)}
    except OSError:
        return set()


def find(running_text, host, resolved=None):
    """Mgmt for `show running-config` and CISCO_HOST. `resolved` replaces addresses(host) (tests)."""
    targets = addresses(host) if resolved is None else set(resolved)
    _, sections = parse_running(running_text)
    hit, global_addrs = None, []
    for head, kids in sections.items():
        m = re.fullmatch(r"interface (\S+)", head)
        if not m:
            continue
        vrf = next((v.group(1) for v in map(VRF_RE.fullmatch, kids) if v), None)
        addrs = [a.group(1) for a in map(ADDR_RE.fullmatch, kids) if a]
        if vrf is None:
            global_addrs += addrs
        if targets & set(addrs):
            hit = (m.group(1), vrf, tuple(a for a in addrs if a in targets))
    if hit and hit[1]:
        return Mgmt("oob", hit[0], hit[1], ())
    if hit:
        return Mgmt("inband", hit[0], None, hit[2])
    return Mgmt("unknown", None, None, tuple(dict.fromkeys(global_addrs)))


def hand_made(running_text, record):
    """(SVI VLAN ids, ip routing) the switch runs that the applied record does not say the agent made: an SVI or
    `ip routing` set by hand (or before the agent's state began) is never rewritten or removed by the agent."""
    top, sections = parse_running(running_text)
    mine = {int(k[4:]) for k in record if re.fullmatch(r"Vlan\d+", k)}
    svis = {int(m.group(1)) for m in map(re.compile(r"interface Vlan(\d+)").fullmatch, sections) if m}
    routing = "ip routing" in top and "ip routing" not in record.get("routing", [])
    return frozenset(svis - mine), routing


def hand_networks(running_text, record):
    """((interface, (network, ...)), ...): what the switch routes beside the networks the agent configures, for
    Isolate Network (cisco_l3.py). Every interface in the global routing table that is not shut counts, also a routed
    port, with its secondary addresses. Of an SVI the agent made only the secondary ones do: its own address is
    UniFi's. No networks: the interface gets its address by DHCP, so the running config does not say."""
    out = []
    for head, kids in parse_running(running_text)[1].items():
        m = re.fullmatch(r"interface (\S+)", head)
        if not m or "shutdown" in kids or any(map(VRF_RE.fullmatch, kids)):
            continue
        mine = m.group(1).startswith("Vlan") and m.group(1) in record
        nets = tuple(ipaddress.IPv4Interface(f"{a.group(1)}/{a.group(2)}").network
                     for a in map(ADDR_RE.fullmatch, kids) if a and (a.group(3) or not mine))
        if nets or any(k.startswith("ip address dhcp") for k in kids):
            out.append((m.group(1), nets))
    return tuple(out)
