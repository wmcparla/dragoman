"""How the agent reaches the Catalyst, read from its running config (docs/cisco.md, "Management").

Out of band: CISCO_HOST is the address of a routed port in a VRF that is not in the port map, as a 3850's
GigabitEthernet0/0 in Mgmt-vrf. Nothing the agent writes (front ports, VLANs, SVIs, the global routing table, port
ACLs) is on that path, so no translation can cut the agent off.

In band: CISCO_HOST is any other address of the switch: an SVI, a mapped port, a loopback or a channel, in the global
routing table or in a VRF. An SVI in a management VRF is reached through the front ports like any other. Then:
  * UNIFI-ACL starts with permits for SSH and HTTPS to the management address, so no UniFi rule can lock the agent
    out of the switch it manages;
  * with CISCO_UPLINK set, a config that could cut the agent off at that port is not sent (refusals());
  * unless the address is in a VRF, routing is not translated and not claimed: `ip routing` makes IOS ignore
    `ip default-gateway`, the switch's way back to an agent on another subnet, and the transit's default route only
    works once the operator carries VLAN 4040 on the uplink. A VRF has its own routes, which neither touches.
Unknown (CISCO_HOST is on no interface, e.g. behind NAT, or does not resolve) is treated as in band, keeping every
address of the switch reachable that is not out of band.
"""

import ipaddress
import re
import socket
from typing import NamedTuple, Optional

import cisco_edgeport as edgeport
import cisco_lagmirror as lagmirror
from cisco_drift import ALL_VLANS, canonical, family, parse_running
from cisco_multicast import short_name

ADDR_RE = re.compile(r"ip address (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)( secondary)?")
VRF_RE = re.compile(r"(?:ip )?vrf forwarding (\S+)")


class Mgmt(NamedTuple):
    kind: str                 # "oob", "inband" or "unknown"
    interface: Optional[str]  # the interface that holds CISCO_HOST's address
    vrf: Optional[str]
    keep_open: tuple          # addresses UNIFI-ACL keeps SSH and HTTPS open to (none out of band)

    @property
    def routing_ok(self):
        return self.vrf is not None   # a VRF's own routes are not the global table's

    def describe(self, host):
        if self.kind == "oob":
            return f"{host} is managed out of band ({self.interface}, vrf {self.vrf})"
        if self.kind == "inband":
            return f"{host} is managed in band ({self.interface}, {f'vrf {self.vrf}' if self.vrf else 'global routing table'})"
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


def find(running_text, host, ports=(), resolved=None):
    """Mgmt for `show running-config` and CISCO_HOST. `ports` are the mapped interfaces (CISCO_PORTS); `resolved`
    replaces addresses(host) (tests)."""
    targets = addresses(host) if resolved is None else set(resolved)
    _, sections = parse_running(running_text)
    hit, inband_addrs = None, []
    for head, kids in sections.items():
        m = re.fullmatch(r"interface (\S+)", head)
        if not m:
            continue
        vrf = next((v.group(1) for v in map(VRF_RE.fullmatch, kids) if v), None)
        addrs = [a.group(1) for a in map(ADDR_RE.fullmatch, kids) if a]
        # A VRF alone does not take an address off the front ports: an SVI, a loopback or a channel in one is reached
        # through them, and so is a subinterface of a mapped port.
        oob = vrf is not None and "Ethernet" in m.group(1) and m.group(1).partition(".")[0] not in ports
        if not oob:
            inband_addrs += addrs
        if targets & set(addrs):
            hit = (m.group(1), vrf, tuple(a for a in addrs if a in targets), oob)
    if hit and hit[3]:
        return Mgmt("oob", hit[0], hit[1], ())
    if hit:
        return Mgmt("inband", *hit[:3])
    return Mgmt("unknown", None, None, tuple(dict.fromkeys(inband_addrs)))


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


# --- the uplink of a switch managed in band ------------------------------------------------------------------------
STORM_RE = re.compile(r"storm-control \w+ level .*")
# Without the violation mode, and without lines the agent never writes (aging, sticky): they are no reason to refuse.
SECURITY_RE = re.compile(r"switchport port-security(?: maximum \d+| mac-address [0-9a-f.]+(?: vlan \d+)?)?")
SPAN_TO_RE = re.compile(r"monitor session \d+ destination interface (\S+)")


class _Port:
    """What counts for the agent's way in, of one interface's lines as the agent or IOS writes them. `block` is the whole
    config they are from, for the policies and mirrors that name the port."""

    def __init__(self, name, lines, block):
        lines, fam, more = canonical(lines), {}, frozenset()
        for l in lines:
            if l.startswith("switchport trunk allowed vlan add "):   # IOS's own continuation of a long list
                more |= family(l.replace(" add ", " ", 1))[1]
            elif (f := family(l)) and f[1] is not None:
                fam[f[0]] = f[1]
        self.off = "shutdown" in lines
        self.guard = "spanning-tree bpduguard enable" in lines
        self.no_stp = "spanning-tree bpdufilter enable" in lines
        self.isolated = "switchport protected" in lines
        self.storm = {l for l in lines if STORM_RE.fullmatch(l)}
        self.security = {l for l in lines if SECURITY_RE.fullmatch(l) and l != "switchport port-security maximum 1"} \
            if "switchport port-security" in lines else set()
        policy = next((l.split()[-1] for l in lines if l.startswith(f"service-policy output {edgeport.EGRESS_PREFIX}")), None)
        self.egress = policy and (edgeport.policies(block["policies"]).get(policy) or 0)
        self.speed = fam.get("speed", "auto"), fam.get("duplex", "auto")
        self.channel = fam.get("channel-group")
        self.mirror = short_name(name) in {m.group(1) for m in map(SPAN_TO_RE.fullmatch, canonical(block["monitor"])) if m}
        self.routed = "no switchport" in lines
        self.mode = fam.get("switchport mode")
        access, native = int(fam.get("switchport access vlan", 1)), int(fam.get("switchport trunk native vlan", 1))
        allowed = fam.get("switchport trunk allowed vlan", ALL_VLANS)
        allowed = (allowed if isinstance(allowed, frozenset) else ALL_VLANS) | more
        voice = fam.get("switchport voice vlan", "")
        # A port in neither mode (IOS's default) settles on one with its neighbour: both count.
        self.native = ({access} if self.mode != "trunk" else set()) | ({native} & allowed if self.mode != "access" else set())
        self.vlans = self.native | ({int(voice)} if voice.isdigit() and self.mode != "trunk" else set()) \
            | (allowed if self.mode != "access" else set())


def _risks(want, was, managed):
    """{what: words} for each setting of `want` that could cut the agent off and that `was` does not have. A setting that goes, or
    a storm limit that goes, is no risk; a changed one is."""
    out = {}
    if want.off and not was.off:
        out["off"] = "would be disabled"
    if want.guard and not was.guard:
        out["guard"] = "would get BPDU guard"
    if want.no_stp and not was.no_stp:
        out["stp"] = "would leave spanning tree"
    if want.isolated and not was.isolated:
        out["isolated"] = "would get port isolation"
    if want.security and want.security != was.security:
        out["security"] = "would get port security, or another list of MAC addresses"
    if want.storm - was.storm:
        out["storm"] = "would get storm control, or another limit"
    if want.egress is not None and want.egress != was.egress:
        out["egress"] = "would get an egress limit, or another one"
    if want.speed[0] != "auto" and want.speed != was.speed:
        out["speed"] = f"would be forced to {want.speed[0]} Mbit/s {want.speed[1]} duplex"
    if want.mirror and not was.mirror:
        out["mirror"] = "would become a mirror port"
    if want.channel != was.channel:
        out["channel"] = "would change its link aggregation: do that on the switch"
    if want.mode and not was.routed:   # no mode: the port's VLANs are left as they are
        if was.native and not want.native & was.native:
            out["vlans"] = f"would change its untagged VLAN from {min(was.native)} to {min(want.native)}"
        elif lost := managed & was.vlans - want.vlans:
            out["vlans"] = f"would lose the VLANs {sorted(lost)}, in which the switch has an address"
    return out


def refusals(desired, running_text, record, mgmt, uplink_names):
    """Why `desired` must not be sent to a switch managed in band, in words: what it would newly do to the uplink.
    `uplink_names` are (UniFi port number, interface) of the uplink and of the ports UniFi aggregates with it, the uplink
    first. What the switch already runs is never refused, and neither is what the agent set there before (`record`): a
    switch that lost it in a restart ran with it."""
    if mgmt is None or mgmt.kind == "oob":
        return []
    top, sections = parse_running(running_text)
    if mgmt.kind == "inband":
        m = re.fullmatch(r"Vlan(\d+)", mgmt.interface)
        managed = {int(m.group(1))} if m else set()
    else:
        managed = {int(m.group(1)) for head, kids in sections.items() if (m := re.fullmatch(r"interface Vlan(\d+)", head))
                   and "shutdown" not in kids and any(k.startswith("ip address ") for k in kids)}
    now = {"policies": sections, "monitor": top}
    new, old = ({"policies": parse_running("\n".join(d.get("@egress", [])))[1], "monitor": d.get("monitor", [])}
                for d in (desired, record))
    out = []
    for i, name in uplink_names:
        if f"interface {name}" not in sections:
            continue
        want = _Port(name, desired[name], new)
        found = _risks(want, _Port(name, sections[f"interface {name}"], now), managed)
        if name in record:
            was = _Port(name, record[name], old)
            before = _risks(want, was, managed)
            # A record without a mode is of a config with no untagged VLAN for the port: the agent set no VLANs there then.
            found = {k: words for k, words in found.items() if k in before or (k == "vlans" and not was.mode)}
        who = "is the uplink" if i == uplink_names[0][0] else "is in the uplink's aggregation"
        out += [f"port {i} {who} and {words}" for words in found.values()]
    return out
