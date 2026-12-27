"""What an SG350 has to be sent to run a config (docs/sg350.md, "What it sets"). Pure functions, no switch.

On firmware 2 a port keeps the settings of its access mode and of its trunk mode side by side, and only the ones of the mode it is
in count. So a port's new VLANs are set first and its mode is changed last, and what it had can be put back exactly.
"""

from typing import NamedTuple, Optional

import cliwrite
import portcfg
from portcfg import ALL

EVERY = frozenset(range(1, 4095))
SWITCH = "switch"               # the name the settings of the whole switch are kept under, beside the ports'
LINE_MAX = 100                  # characters of one list of VLANs
EDGE = {"enabled": "spanning-tree portfast", "auto": "spanning-tree portfast auto", "disabled": "no spanning-tree portfast"}


class State(NamedTuple):
    mode: str                       # "access" or "trunk"; anything else is not changed
    access: Optional[int]           # the VLAN of access mode; None: none
    native: Optional[int]           # the untagged VLAN of trunk mode; None: none
    allowed: object                 # the VLANs of trunk mode, the untagged one included, or ALL
    enabled: bool = True
    name: str = ""
    edge: str = "disabled"          # spanning-tree portfast
    guard: bool = False             # spanning-tree bpduguard
    stp: bool = True                # False: spanning-tree disable
    isolated: bool = False          # switchport protected-port

    def settled(self):
        """The part to compare: a name may come back changed."""
        return self._replace(name="")

    def carries(self):
        """(untagged VLAN or None, tagged VLANs or ALL) of the mode the port is in."""
        if self.mode == "access":
            return self.access, frozenset()
        plain = self.native if self.allowed == ALL or self.native in self.allowed else None
        return plain, ALL if self.allowed == ALL else self.allowed - {plain}

    def vlans(self):
        plain, tagged = self.carries()
        return {plain} | (set() if tagged == ALL else tagged)


class Switch(NamedTuple):
    stp: bool = True
    priority: Optional[int] = None      # None: the switch does not say

    def settled(self):
        return self

    def vlans(self):
        return set()


same, digest, dump = cliwrite.same, cliwrite.digest, cliwrite.dump


def load(data):
    out = cliwrite.load({k: v for k, v in data.items() if k != SWITCH}, State)
    return {**out, SWITCH: Switch(*data[SWITCH])} if SWITCH in data else out


def goal(mapped, want, now):
    """{port or SWITCH: its state} with `want` on the mapped ports; every other port stays as it is. A port that already carries the
    wanted VLANs keeps its mode, also a trunk with only an untagged VLAN."""
    out = dict(now)
    for idx, port in enumerate(mapped, start=1):
        w, s = want.ports[idx], now[port]
        if s.carries() != (w.native, w.tagged):
            if w.tagged or w.native is None:
                s = s._replace(mode="trunk", native=w.native, allowed=frozenset(w.tagged) | ({w.native} - {None}))
            else:
                s = s._replace(mode="access", access=w.native)
        out[port] = s._replace(enabled=w.enabled, name=w.name or "", edge=w.edge, guard=w.guard, stp=w.stp, isolated=w.isolated)
    s = now[SWITCH]
    out[SWITCH] = Switch(want.stp, want.priority if want.stp and want.priority is not None else s.priority)
    return out


def lists(vlans):
    """`vlans` as lists of at most LINE_MAX characters: ["2-9,11-4094"]."""
    out = []
    for part in portcfg.ranges(vlans).split(","):
        if out and len(out[-1]) + len(part) < LINE_MAX:
            out[-1] += "," + part
        elif part:
            out.append(part)
    return out


def quoted(name):
    return f'"{name}"' if " " in name else name


def port_steps(a, b):
    """The commands in `interface` from State a to b. It goes off first, and comes on last."""
    out = ["shutdown"] if a.enabled and not b.enabled else []
    if b.name != a.name:
        out.append(f"description {quoted(b.name)}" if b.name else "no description")
    if a.stp != b.stp:
        out.append("no spanning-tree disable" if b.stp else "spanning-tree disable")
    if a.edge != b.edge:
        out.append(EDGE[b.edge])
    if a.guard != b.guard:
        out.append(f"spanning-tree bpduguard {'enable' if b.guard else 'disable'}")
    if a.isolated != b.isolated:
        out.append("switchport protected-port" if b.isolated else "no switchport protected-port")
    if a.access != b.access:
        out.append(f"switchport access vlan {b.access or 'none'}")
    if a.allowed != b.allowed or a.native != b.native:
        had, has = (EVERY if x == ALL else x for x in (a.allowed, b.allowed))
        if b.allowed == ALL and a.allowed != ALL:
            out.append("switchport trunk allowed vlan all")
        else:
            out += [f"switchport trunk allowed vlan add {v}" for v in lists(has - had)]
        if a.native != b.native:
            out.append(f"switchport trunk native vlan {b.native or 'none'}")
        out += [f"switchport trunk allowed vlan remove {v}" for v in lists(had - has)]
    if a.mode != b.mode:
        out.append(f"switchport mode {b.mode}")
    if b.enabled and not a.enabled:
        out.append("no shutdown")
    return out


def steps(now, to, make=(), drop=()):
    """Every command from `now` to `to`, with the VLANs to make before and to delete after. Ports that go off come first, those that
    come on last."""
    out = ["vlan database", *(f"vlan {v}" for v in sorted(make)), "exit"] if make else []
    a, b = now[SWITCH], to[SWITCH]
    if b.priority is not None and a.priority != b.priority:
        out.append(f"spanning-tree priority {b.priority}")
    if a.stp != b.stp:
        out.append("spanning-tree" if b.stp else "no spanning-tree")
    ports = [p for p in to if p != SWITCH]
    for p in sorted(ports, key=lambda p: to[p].enabled - now[p].enabled):
        if mine := port_steps(now[p], to[p]):
            out += [f"interface {p}", *mine, "exit"]
    out += ["vlan database", *(f"no vlan {v}" for v in sorted(drop)), "exit"] if drop else []
    return ["configure terminal", *out, "end"] if out else []


def supported(version):
    return version.startswith("2.")


def refusals(mapped, want, live, now, uplink, up, addressed, version, tree):
    """Why `want` must not be sent, in words. `up` are the UniFi ports with a link, `addressed` the VLANs in which the switch has an
    address, `version` its firmware and `tree` its spanning-tree mode."""
    out = []
    if not supported(version):
        out.append(f"the switch runs firmware {version or 'of an unknown version'}, and the agent writes only to 2.x")
    if "PVST" in tree:
        out.append(f"the switch runs spanning tree in mode {tree}, one tree for each VLAN, and UniFi knows one for the switch")
    if not uplink:
        out.append("SG350_UPLINK is not set, and the agent writes only when it knows the uplink for sure")
    elif no := portcfg.no_link(uplink, up, "SG350_UPLINK"):
        out += no
    else:
        w, l = want.ports[uplink], live.ports[uplink]
        if not w.enabled:
            out.append(f"port {uplink} is the uplink and would be disabled")
        if w.native != l.native:
            out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {l.native} to {w.native}")
        for field, words in (("guard", "BPDU guard"), ("isolated", "port isolation")):
            if getattr(w, field) and not getattr(l, field):
                out.append(f"port {uplink} is the uplink and would get {words}, which can cut the agent off")
        if l.stp and not w.stp:
            out.append(f"port {uplink} is the uplink and would leave spanning tree")
        had = (live.vlans if l.tagged == ALL else l.tagged & live.vlans) - {l.native}
        lost = (had - w.tagged) & (addressed or had)
        if lost:
            out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, "
                       + ("in which the switch has an address" if addressed else "one of which may be the management VLAN")
                       + ". If the agent does not need them, take them off that port on the switch yourself")
    for idx, port in enumerate(mapped, start=1):
        w, l = want.ports[idx], live.ports[idx]
        if l.odd:
            out.append(f"port {idx} ({port}) is {l.odd}, which the agent does not change: put it in access or trunk mode on the switch, "
                       "or map the other ports with SG350_PORTS")
        elif w.native is None and not w.tagged:
            out.append(f"port {idx} would have no VLAN at all")
    return out
