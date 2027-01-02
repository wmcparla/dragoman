"""What an ICX has to be sent to run a config (docs/fastiron.md, "What it sets"). Pure functions, no switch.

For FastIron from 08.0.80 on, where a port is untagged in one VLAN and tagged in any number of others. The default VLAN is not
configured: a port that is untagged in no other VLAN is untagged there. Older releases say it with `dual-mode`, which is not here.
"""

from typing import NamedTuple, Optional

import cliwrite
import fastiron_limits as limits
import portcfg


SPEEDS = {"": None, "10-half": (10, False), "10-full": (10, True), "100-half": (100, False),
          "100-full": (100, True), "1000-full": (1000, True), "10g-full": (10000, True)}
FORCE = {value: key for key, value in SPEEDS.items()}
UNKNOWN_SPEED = "using a speed-duplex mode the agent cannot restore"


class State(NamedTuple):
    native: Optional[int]           # the untagged VLAN; None: taken out of the default VLAN, so only tagged frames
    tagged: frozenset
    enabled: bool = True
    name: str = ""
    edge: bool = False              # spanning-tree 802-1w admin-edge-port
    guard: bool = False             # stp-bpdu-guard
    stp: bool = True                # False: no spanning-tree
    loop: bool = False              # loop-detection
    isolated: bool = False          # protected-port
    poe: str = ""                   # the port's `inline power` line, which may hold a priority or a limit; "": the default, on
    speed: Optional[str] = None     # speed-duplex argument; "": default, None: older journal did not record it
    storm: Optional[frozenset] = None    # None: not recorded, or in a form the agent cannot restore
    egress: Optional[int] = None

    def settled(self):
        """The part to compare: a name may come back changed."""
        return self._replace(name="", poe="off" if self.poe == POE_OFF else "")

    def vlans(self):
        return self.tagged | {self.native}


class Vlan(NamedTuple):
    """A VLAN's own settings, kept with the ports' under the name "vlan <id>"."""
    stp: str = ""                   # the command that turned spanning tree on in it, or ""
    priority: int = 32768           # the bridge priority in it
    multicast: str = ""             # IGMP snooping: "", "active" (it is the querier) or "passive"

    def settled(self):
        return self

    def vlans(self):
        return set()


POE_ON, POE_OFF = "inline power", "no inline power"
FLAGS = (("stp", "spanning-tree"), ("edge", "spanning-tree 802-1w admin-edge-port"), ("guard", "stp-bpdu-guard"),
         ("loop", "loop-detection"), ("isolated", "protected-port"))
dump, same, digest = cliwrite.dump, cliwrite.same, cliwrite.digest


def load(data):
    return {k: v for of, keep in ((Vlan, True), (State, False))
            for k, v in cliwrite.load({k: v for k, v in data.items() if k.startswith("vlan ") == keep}, of).items()}


def goal(mapped, want, live, now, default, features):
    """{port or VLAN: its state} with `want` on the mapped ports; every other port stays as it is. A new VLAN gets the spanning
    tree of the default one: without it, a second way to another switch would be a loop in that VLAN."""
    out = dict(now)
    for idx, port in enumerate(mapped, start=1):
        w, s = want.ports[idx], now[port]
        poe = s.poe if w.poe is None or w.poe == (s.poe != POE_OFF) else POE_ON if w.poe else POE_OFF
        out[port] = State(w.native, frozenset(w.tagged), w.enabled, w.name or "", w.edge == "enabled", w.guard, w.stp, w.loop,
                          w.isolated, poe, s.speed if s.speed not in SPEEDS else FORCE[w.speed],
                          s.storm if w.storm is None else w.storm,
                          w.egress if "egress-rate-limit" in features and s.egress is not None else s.egress)
    snoop = None if want.snoop is None else dict(want.snoop)
    for v in want.vlans | (live.vlans or frozenset()):
        s = now.get(f"vlan {v}") or Vlan(now.get(f"vlan {default}", Vlan()).stp)
        if s.stp and want.priority is not None:
            s = s._replace(priority=want.priority)
        if snoop is not None:
            s = s._replace(multicast={None: "", True: "active", False: "passive"}[snoop.get(v)])
        out[f"vlan {v}"] = s
    return out


def quoted(name):
    return f'"{name}"' if " " in name else name


def vlan_steps(a, b):
    out = []
    if b.stp and a.stp != b.stp:
        out.append(b.stp)
    if b.stp and a.priority != b.priority:
        out.append(f"{b.stp} priority {b.priority}")
    if a.multicast != b.multicast:
        out.append(f"multicast {b.multicast}" if b.multicast else f"no multicast {a.multicast}")
    return out


def port_steps(a, b):
    """The commands in `interface` from State a to b, without those that switch it on."""
    out = ["disable"] if a.enabled and not b.enabled else []
    if b.name != a.name:
        out.append(f"port-name {quoted(b.name)}" if b.name else "no port-name")
    for field, command in FLAGS:
        if getattr(a, field) != getattr(b, field):
            out.append(command if getattr(b, field) else f"no {command}")
    if a.poe != b.poe:
        out.append(b.poe or POE_ON)
    if a.speed != b.speed:
        out.append(f"speed-duplex {b.speed}" if b.speed else "no speed-duplex")
    out += limits.steps(a, b)
    return out


def steps(now, to, make=(), drop=(), default=1):
    """Every command from `now` to `to`, with the VLANs to make before and to delete after. Ports go off first and on last. A
    port leaves its old VLANs before it joins the new ones, as the switch refuses a second untagged VLAN; in between it is in
    the default VLAN."""
    first, on, phases = [], [], ({}, {}, {}, {}, {})
    vlans = {k: s for k, s in to.items() if isinstance(s, Vlan)}
    for port, b in to.items():
        if port in vlans:
            continue
        a = now[port]
        if mine := port_steps(a, b):
            first += [f"interface ethernet {port}", *mine, "exit"]
        if b.enabled and not a.enabled:
            on += [f"interface ethernet {port}", "enable", "exit"]
        if a.native != b.native:
            if a.native is None:
                phases[0].setdefault(default, []).append(f"untagged ethernet {port}")
            elif a.native != default:
                phases[0].setdefault(a.native, []).append(f"no untagged ethernet {port}")
            if b.native is None:
                phases[4].setdefault(default, []).append(f"no untagged ethernet {port}")
            elif b.native != default:
                phases[2].setdefault(b.native, []).append(f"untagged ethernet {port}")
        for v in a.tagged - b.tagged:
            phases[1].setdefault(v, []).append(f"no tagged ethernet {port}")
        for v in b.tagged - a.tagged:
            phases[3].setdefault(v, []).append(f"tagged ethernet {port}")
    out = []
    for v in sorted({int(k[5:]) for k in vlans} | set(make)):
        mine = vlan_steps(now.get(f"vlan {v}", Vlan()), vlans.get(f"vlan {v}", Vlan()))
        if v in make or mine:
            out += [f"vlan {v} by port" if v in make else f"vlan {v}", *mine, "exit"]
    out += first
    for phase in phases:
        for v, commands in sorted(phase.items()):
            out += [f"vlan {v}", *commands, "exit"]
    out += on + [f"no vlan {v}" for v in sorted(drop)]
    return ["configure terminal", *out, "end"] if out else []


def supported(version):
    return version.startswith("08.0.95")


def refusals(mapped, want, live, now, uplink, up, default, addressed, version):
    """Why `want` must not be sent, in words. `up` are the UniFi ports with a link, `addressed` the VLANs in which the switch has
    an address of its own, `version` its release."""
    out = []
    if not supported(version):
        out.append(f"the switch runs FastIron {version or 'of an unknown version'}, and the agent writes only to 08.0.95")
    if default is None:
        out.append("the switch does not say which VLAN is its default one")
    if not uplink:
        out.append("FASTIRON_UPLINK is not set, and the agent writes only when it knows the uplink for sure")
    elif no := portcfg.no_link(uplink, up, "FASTIRON_UPLINK"):
        out += no
    else:
        w, l = want.ports[uplink], live.ports[uplink]
        if not w.enabled:
            out.append(f"port {uplink} is the uplink and would be disabled")
        if w.speed != l.speed:
            out.append(f"port {uplink} is the uplink and its speed or duplex would change")
        if (w.storm, w.egress) != (l.storm, l.egress):
            out.append(f"port {uplink} is the uplink and its traffic limits would change")
        if w.native != l.native:
            out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {l.native} to {w.native}")
        for field, words in (("guard", "BPDU guard"), ("loop", "loop protection"), ("isolated", "port isolation")):
            if getattr(w, field) and not getattr(l, field):
                out.append(f"port {uplink} is the uplink and would get {words}, which can cut the agent off")
        out += portcfg.powerless(want, live, uplink)
        if l.stp and not w.stp:
            out.append(f"port {uplink} is the uplink and would leave spanning tree")
        lost = (l.tagged - w.tagged) & (addressed or l.tagged)
        if lost:
            out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, "
                       + ("in which the switch has an address" if addressed else "one of which may be the management VLAN")
                       + ". If the agent does not need them, take them off that port on the switch yourself (`no tagged`)")
    for idx, port in enumerate(mapped, start=1):
        w, l, s = want.ports[idx], live.ports[idx], now.get(port)
        if s is None:
            out.append(f"port {idx} ({port}) is not on the switch")
        elif l.odd == UNKNOWN_SPEED and w.odd != l.odd:
            out.append(f"port {idx} ({port}) is {UNKNOWN_SPEED}: change its speed on the switch")
        elif l.odd and l.odd != UNKNOWN_SPEED:
            out.append(f"port {idx} ({port}) is {l.odd}, which the agent does not change: map the other ports with FASTIRON_PORTS")
        elif s.storm is None and w.storm is not None:
            out.append(f"port {idx} has storm control the agent cannot restore")
        elif s.egress is None and w.egress:
            out.append(f"port {idx} has an egress policy the agent cannot restore")
        elif w.native is None and not w.tagged:
            out.append(f"port {idx} would have no VLAN at all")
    return out
