"""What an EdgeSwitch has to be sent to run a config (docs/edgeswitch.md, "What it sets"). Pure functions, no switch.

A State is a port as `show interfaces switchport`, `show port all` and `show interfaces description` have it. goal() says what
the ports should be, steps() the commands from one state to another: the same function makes a change and takes it back.
VLANs are sent one per command, which every firmware takes, and only to ports in general mode.
"""

import hashlib
import json
from typing import NamedTuple

import portcfg

MAX_VID, MAX_VLANS = 4093, 255
ACCEPT = {"all": "all", "tagged": "vlanonly", "untagged": "admituntaggedonly"}


class State(NamedTuple):
    mode: str                       # "general", "access" or "trunk"
    pvid: int
    plain: frozenset                # untagged VLANs
    tagged: frozenset
    forbidden: frozenset = frozenset()
    accept: str = "all"             # one of ACCEPT, or what the switch said if it is none
    enabled: bool = True
    name: str = ""

    def settled(self):
        """The part to compare: a name may come back shortened, and the forbidden VLANs change nothing by themselves."""
        return self._replace(forbidden=frozenset(), name="")


def dump(states):
    return {p: [sorted(v) if isinstance(v, frozenset) else v for v in s] for p, s in states.items()}


def load(data):
    return {p: State(*(frozenset(v) if isinstance(v, list) else v for v in s)) for p, s in data.items()}


def same(a, b):
    return {p: s.settled() for p, s in a.items()} == {p: s.settled() for p, s in b.items()}


def digest(want):
    """A short name for a config, to know it again after a restart."""
    ports = [[i, *(v if v == portcfg.ALL else sorted(v) if isinstance(v, frozenset) else v for v in p)]
             for i, p in sorted(want.ports.items())]
    return hashlib.sha256(json.dumps(ports).encode()).hexdigest()[:16]


def vlans_differ(want, live):
    """Whether a port's VLANs have to be changed; both are portcfg.Port."""
    return (want.native, want.tagged) != (live.native, live.tagged) or bool(live.odd)


def goal(mapped, want, live, now):
    """{port: State} with `want` on the mapped ports; every other port stays as it is."""
    out = dict(now)
    for idx, port in enumerate(mapped, start=1):
        w, s = want.ports[idx], now[port]
        s = s._replace(enabled=w.enabled, name=w.name or s.name)
        if vlans_differ(w, live.ports[idx]):
            accept = "tagged" if w.native is None else "all" if s.accept == "tagged" or w.tagged and s.accept == "untagged" \
                else s.accept
            plain = frozenset({w.native} if w.native else ())
            gone = (s.plain | s.tagged) - plain - w.tagged
            s = s._replace(pvid=w.native or s.pvid, plain=plain, tagged=frozenset(w.tagged), accept=accept,
                           forbidden=(s.forbidden | gone) - plain - w.tagged)
        out[port] = s
    return out


def port_steps(a, b):
    """The commands in `interface` that turn State a into b. The port goes off first and on last, and it is in its new
    untagged VLAN before it leaves the old one."""
    out, was, will = [], a.plain | a.tagged, b.plain | b.tagged
    if a.enabled and not b.enabled:
        out.append("shutdown")
    if b.name != a.name:
        out.append(f"description '{b.name}'")
    if b.accept != a.accept:
        out.append(f"vlan acceptframe {ACCEPT[b.accept]}")
    for v in sorted(will):
        # Tagging is a setting of its own, which outlives the membership: it is set before the port joins.
        if v in b.tagged and v not in a.tagged:
            out.append(f"vlan tagging {v}")
        elif v in b.plain and v not in a.plain:
            out.append(f"no vlan tagging {v}")
        if v not in was:
            out.append(f"vlan participation include {v}")
    if b.pvid != a.pvid:
        out.append(f"vlan pvid {b.pvid}")
    for v in sorted((was | a.forbidden) - will):
        if v in b.forbidden and v not in a.forbidden:
            out.append(f"vlan participation exclude {v}")
        elif v not in b.forbidden:
            out.append(f"vlan participation auto {v}")
        if v in a.tagged:
            out.append(f"no vlan tagging {v}")
    if b.enabled and not a.enabled:
        out.append("no shutdown")
    return out


def steps(now, to, make=(), drop=()):
    """Every command from `now` to `to`, with the VLANs to make before and to delete after."""
    def database(commands):
        return ["vlan database", *commands, "exit"] if commands else []
    ports = []
    for port, b in to.items():
        if mine := port_steps(now[port], b):
            ports += [f"interface {port}", *mine, "exit"]
    return database([f"vlan {v}" for v in sorted(make)]) + (["configure", *ports, "exit"] if ports else []) + \
        database([f"no vlan {v}" for v in sorted(drop)])


def refusals(mapped, want, live, now, uplink, up, management):
    """Why `want` must not be sent, in words. `up` are the UniFi ports with a link, `management` the VLAN of the switch's own
    address, None when it is not known."""
    out = []
    if not uplink:
        out.append("EDGESWITCH_UPLINK is not set, and the agent writes only when it knows the uplink for sure")
    elif uplink not in up:
        out.append(f"port {uplink} (EDGESWITCH_UPLINK) has no link, so it is not the port that leads to the agent")
    else:
        w, l = want.ports[uplink], live.ports[uplink]
        if not w.enabled:
            out.append(f"port {uplink} is the uplink and would be disabled")
        if w.native != l.native:
            out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {l.native} to {w.native}")
        lost = set() if portcfg.ALL in (w.tagged, l.tagged) else (l.tagged - w.tagged) & {management or v for v in l.tagged}
        if lost:
            out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, "
                       + ("which the switch is managed in" if management else "one of which may be the management VLAN"))
    if live.vlans is None:
        return out + ["the switch does not list its VLANs (`show vlan brief`)"]
    beyond = sorted(v for v in want.vlans if v > MAX_VID)
    if beyond:
        out.append(f"VLANs {beyond}: the switch goes up to {MAX_VID}")
    if len(want.vlans | live.vlans) > MAX_VLANS:
        out.append(f"more than {MAX_VLANS} VLANs, with those on the switch")
    for idx, port in enumerate(mapped, start=1):
        w, l, s = want.ports[idx], live.ports[idx], now.get(port)
        if s is None:
            out.append(f"port {idx} ({port}) is not on the switch")
        elif w.native is None and not w.tagged:
            out.append(f"port {idx} would have no VLAN at all")
        elif l.odd.startswith(("in link", "a special")):
            out.append(f"port {idx} ({port}) is {l.odd}, which the agent does not change: map the other ports with EDGESWITCH_PORTS")
        elif not vlans_differ(w, l):
            continue
        elif s.mode != "general":
            out.append(f"port {idx} ({port}) is in {s.mode} mode, and the agent sets VLANs only in general mode: set "
                       "`switchport mode general` on that port of the switch first")
        elif s.accept not in ACCEPT:
            out.append(f"port {idx} ({port}) takes frames in a way the agent does not know: {s.accept!r}")
    return out
