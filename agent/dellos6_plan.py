"""What a Dell N-Series switch (DNOS 6) has to be sent to run a config (docs/dellos6.md, "What it sets"). Pure functions, no switch.

A State is a port ("Gi1/0/5"), a port-channel ("Po1") the mirroring of the switch (MIRROR), or what else is
set for all of it (WHOLE). A port stays in access or trunk mode
where that mode can do what is wanted; only an access port that gets tagged VLANs changes mode. The VLANs of ports in a port-channel
are those of the port-channel. Ports in general mode or in a port-channel without LACP are never changed.
"""

from typing import NamedTuple, Optional

import cliwrite
import dellos6_l3
import portcfg

MAX_VID, MAX_MEMBERS = 4093, 8
MIRROR, SESSION = "mirror", 1   # the monitor session the agent uses
WHOLE = "switch"
SNOOPING = "DHCP snooping in VLANs "
MAX_SECURE = 100                # pairs of a client and a VLAN on a port
JUMBO, JUMBO_MTU = "jumbo frames", 9216
VOICE, NO_MED = "voice VLAN ", "no LLDP-MED on "
QOS, QOS_ON = "QoS ", " on "
LOGIN, LOGIN_BY, LOGIN_ON = "802.1X: ", "802.1X with ", "802.1X on "      # what is on for the whole switch, a server, a port that asks
AUTHZ = "aaa authorization network default radius"
# In the order they go on. A port asks for a login unless it is told not to (OPEN), so every other port is told before these.
LOGINS = ("aaa authentication dot1x default radius", AUTHZ, "mab request format attribute 1 groupsize 12 separator - uppercase",
          "authentication enable", "dot1x system-auth-control")
OFF = {LOGINS[0]: "no aaa authentication dot1x default", LOGINS[2]: "no mab request format attribute 1"}      # the other two: `no` before all of it
STARTS = LOGINS[3:]             # from the first of these on, ports ask
OPEN = frozenset({"port-control force-authorized"})
FILTER, FILTERED = "filter ", "filters on "
# The access lists of the agent, in the order they go on a port, with their kind and their place in it. The switch drops what no list of
# a port allows, so the one that allows the rest is the first to come and the last to go.
REST, RULES, BLOCKED = "UNIFI-REST", "UNIFI-IP", "UNIFI-BLOCKED"
LISTS = {REST: ("mac", 30), RULES: ("ip", 20), BLOCKED: ("mac", 10)}
MACS, MACS_AT = "UNIFI-MAC", ("mac", 15)        # with "-30": the rules of VLAN 30 for ports that have only that, untagged. At most one on a port
IGMP, L3 = "IGMP snooping in VLAN ", "layer 3: "
POLICY = "UNIFI-Q"
GROUP = "0"                     # the protected group that UniFi's port isolation uses
SHAPE_MIN = 64                  # kbit/s
# What holds a port to a speed. Copper keeps its negotiation (CLI guide, "speed"), so there only that speed is advertised: without it
# the other end falls back to half duplex.
PRIORITY = 32768                # of the bridge, when nothing else is set
EDGE = {"enabled": ["spanning-tree portfast"], "auto": ["no spanning-tree portfast", "spanning-tree auto-portfast"],
        "disabled": ["no spanning-tree portfast", "no spanning-tree auto-portfast"]}
SPEEDS = {"Gi": {10: "auto 10", 100: "auto 100", 1000: "auto 1000"}, "Te": {1000: "1000", 10000: "10000"}}
FIXED = "10000"                 # what an SFP+ port runs at without a `speed` line, when it does not negotiate (N1124T-ON, 6.7.1.10)
NEGOTIATED = {"Te": "auto"}     # for one that was never seen at its default: `no speed` may go back to FIXED


OTHER_KEY = " and another key"
LEARNED = "learned"             # for a client: the port also takes others, until it has its number of them


class State(NamedTuple):
    mode: str = "access"            # "access", "trunk", or what the switch said if it is neither
    access: int = 1
    native: int = 1                 # trunk mode: native and allowed (VLANs, or portcfg.ALL)
    allowed: object = portcfg.ALL
    enabled: bool = True
    name: str = ""
    poe: str = ""                   # "auto" or "never"; empty: no PoE, or not the agent's
    lag: str = ""                   # the port-channel it is in
    static: bool = False            # it is in there without LACP
    protected: str = ""             # the protected group it is in; ports of one group do not reach each other
    storm: frozenset = frozenset()  # as portcfg.Port has it
    speed: str = ""                 # what `speed` says; empty: negotiated
    shape: int = 0                  # egress limit in kbit/s, 0: none
    loop: bool = False              # loop protection; for WHOLE: it is on at all
    secure: Optional[frozenset] = None      # the only clients it takes, as "0011.2233.4455 vlan 10"
    trust: bool = False             # DHCP servers may be there
    locks: bool = False             # WHOLE only: port security is on at all
    snooped: frozenset = frozenset()        # WHOLE only: the VLANs with DHCP snooping; empty: it is off
    filters: frozenset = frozenset()        # the access lists on it, those that are not the agent's included
    lists: frozenset = frozenset()  # WHOLE only: "name number rule" of each rule in the agent's access lists, or only the name
    voice: int = 0                  # access mode: the VLAN of the phones, tagged
    med: bool = True                # LLDP-MED
    auth: frozenset = frozenset()   # 802.1X: what it says without "authentication", and "mab"; for WHOLE: those of LOGINS that are on
    policy: str = ""                # the policy for incoming traffic (QoS)
    mtu: int = 0                    # WHOLE only: the largest frame, 0: the default
    voices: bool = False            # WHOLE only: voice VLANs are on at all
    radius: frozenset = frozenset()         # WHOLE only: the agent's servers, as "address:port", with OTHER_KEY after it when it has one
    profiles: frozenset = frozenset()       # WHOLE only: "policy number matches -> actions" of the agent's QoS policies, or only the name
    stp: bool = True                # it takes part in spanning tree
    edge: str = "auto"              # one of EDGE
    tree: bool = True               # WHOLE only: spanning tree is on
    priority: Optional[int] = PRIORITY      # WHOLE only: None in a mode the agent leaves alone (MSTP, per VLAN)
    guard: bool = False             # WHOLE only: BPDU guard, which is for every edge port at once
    igmp: Optional[frozenset] = None        # WHOLE only: "vlan", "vlan querier", "vlan address <ip>", "vlan fast", "vlan router <port>", "querier"
    l3: frozenset = frozenset()     # WHOLE only: what the agent routes, in the words of dellos6_l3
    source: str = ""                # MIRROR only: the port that is copied, and the one it is copied to
    probe: str = ""

    def settled(self):
        """The part to compare: a name may come back changed, and the VLANs of the other mode do nothing."""
        out = self._replace(name="", radius=frozenset(x.removesuffix(OTHER_KEY) for x in self.radius))
        if self.lag:
            return out._replace(mode="", access=1, native=1, allowed=portcfg.ALL, voice=0, stp=True, edge="auto")
        return out._replace(native=1, allowed=portcfg.ALL) if self.mode == "access" else out._replace(access=1)

    def vlans(self):
        if self.mode in (MIRROR, WHOLE):
            return self.snooped
        if self.mode == "access":
            return frozenset({self.access, self.voice or self.access})
        return frozenset({self.native}) | (frozenset() if self.allowed == portcfg.ALL else self.allowed)


dump, same = cliwrite.dump, cliwrite.same


def digest(want):
    """In two parts: the config, and its access lists, which change with every client that is blocked."""
    lists = frozenset(x for x in want.extra or () if x.startswith((FILTER, FILTERED)))
    return "/".join(map(cliwrite.digest, (want._replace(extra=frozenset(want.extra or ()) - lists), portcfg.Config({}, frozenset(), extra=lists))))


def load(data):
    return cliwrite.load(data, State)


def members(states):
    """{port-channel: its ports}, those with none left out."""
    out = {}
    for port, s in states.items():
        if s.lag:
            out.setdefault(s.lag, []).append(port)
    return out


def assign(groups, now):
    """{UniFi's aggregation: port-channel} for `groups` {UniFi's aggregation: its ports}: the one that has the most of the ports already,
    else the first empty one. One that finds none is left out."""
    have, out = members(now), {}
    for lag, ports in sorted(groups.items(), key=lambda g: -max((len(set(g[1]) & set(m)) for m in have.values()), default=0)):
        shared = {c: len(set(ports) & set(m)) for c, m in have.items() if c in now and c not in out.values() and set(ports) & set(m)}
        empty = sorted((c for c in now if c.startswith("Po") and c not in have and c not in out.values()), key=lambda c: int(c[2:]))
        if shared or empty:
            out[lag] = max(shared, key=shared.get) if shared else empty[0]
    return out


def with_vlans(s, native, tagged, every, voice=0):
    """State `s` with these VLANs; `every` are the VLANs of the switch, those about to be made included."""
    if voice and tagged == {voice}:         # the switch tells a phone its VLAN only in access mode
        return s._replace(mode="access", access=native, voice=voice)
    s = s._replace(voice=0)
    if s.mode == "access" and not tagged:
        return s._replace(access=native)
    allowed = tagged | {native}
    whole = s.mode == "trunk" and s.allowed == portcfg.ALL and allowed == every
    return s._replace(mode="trunk", native=native, allowed=portcfg.ALL if whole else allowed)


def ours(names):
    return {n for n in names if n in LISTS or n.startswith(MACS)}


def _at(name):
    return LISTS.get(name, MACS_AT)


def filters(blocked, rules, ports, macs=(), own=()):
    """The words of portcfg.Config.extra for access lists with these MACs blocked and these IPv4 rules, on these interfaces. `macs` are the
    lists of UniFi's MAC rules {name: rules}, `own` {interface: the one of them it gets}."""
    lists = {BLOCKED: [f"deny {m} 0000.0000.0000 any" for m in blocked], RULES: rules}
    lists = {name: said for name, said in {**lists, **dict(macs)}.items() if said}
    if not lists or not ports:
        return set()
    lists[REST] = ["permit any any"]
    return {f"{FILTER}{name} {n} {x}" for name, said in lists.items() for n, x in enumerate(said, start=1)} | {FILTERED + " ".join(sorted(ports))} \
        | {f"{FILTERED}{p}: {name}" for p, name in dict(own).items() if p in ports}


def filtered(now):
    """The same words for what the switch has. A port with only some of the lists is named with them."""
    lists, on, out = now.get(WHOLE, State()).lists, set(), set()
    names = {x.split()[0] for x in lists} & set(LISTS)
    for port, s in now.items():
        if port != WHOLE and (mine := ours(s.filters)):
            if mine & set(LISTS) == names:
                on.add(port)
                out |= {f"{FILTERED}{port}: {x}" for x in mine - names}
            else:
                out.add(f"{FILTERED}{port}: only {' '.join(sorted(mine))}")
    return out | {FILTER + x for x in lists} | ({FILTERED + " ".join(sorted(on))} if on else set())


def phones(config):
    """{interface: its voice VLAN}"""
    return {p: int(v) for v, _, p in (x.removeprefix(VOICE).partition(" on ") for x in config.extra or () if x.startswith(VOICE))}


def more(now, features):
    """The words of portcfg.Config.extra for the rest of what the switch has."""
    out, a, ports = set(), now.get(WHOLE, State()), {p: s for p, s in now.items() if p not in (MIRROR, WHOLE)}
    if "jumbo" in features and a.mtu:
        out.add(JUMBO)
    if "igmp-snooping" in features:
        out |= {IGMP + x for x in a.igmp or () if x != "querier" and ("querier" in a.igmp or not x.endswith(" querier"))}    # without the first the others do nothing
    if "l3-routing" in features:
        out |= {L3 + x for x in a.l3}
    if "lldp-med" in features:
        out |= {f"{VOICE}{s.voice} on {p}" for p, s in ports.items() if s.voice and s.mode == "access"}
        out |= {NO_MED + p for p, s in ports.items() if not s.med}
    if "qos-profile" in features:
        out |= {QOS + x for x in a.profiles} | {f"{QOS}{s.policy}{QOS_ON}{p}" for p, s in ports.items() if s.policy.startswith(POLICY)}
    if "dot1x" in features:
        out |= {LOGIN + x for x in a.auth} | {LOGIN_BY + x for x in a.radius}
        if a.auth:
            out |= {login(p, s.auth) for p, s in ports.items() if not p.startswith("Po") and s.auth != OPEN}
    return out


def login(port, auth):
    return f"{LOGIN_ON}{port}: {', '.join(sorted(auth)) or 'auto'}"


def _more(out, want, live):
    """What `want` says of more() on the States of `out`."""
    def said(config, *starts):
        return {x for x in config.extra or () if x.startswith(starts)}
    def differs(*starts):
        return said(want, *starts) != said(live, *starts)
    ports = [p for p in out if p not in (MIRROR, WHOLE)]
    a = out[WHOLE]
    if differs(JUMBO):
        a = a._replace(mtu=JUMBO_MTU if said(want, JUMBO) else 0)
    if differs(IGMP) and a.igmp is not None:
        words = frozenset(x.removeprefix(IGMP) for x in said(want, IGMP))
        # A VLAN has a querier only while there is one for the whole switch, which does nothing alone: it stays when it is on.
        a = a._replace(igmp=words | a.igmp & {"querier"} | ({"querier"} if any(x.endswith(" querier") for x in words) else set()))
    if differs(L3):
        a = a._replace(l3=frozenset(x.removeprefix(L3) for x in said(want, L3)))
    if differs(NO_MED):
        for p in ports:
            out[p] = out[p]._replace(med=NO_MED + p not in said(want, NO_MED))
    if differs(QOS):
        on = dict(reversed(x.removeprefix(QOS).split(QOS_ON)) for x in said(want, QOS) if QOS_ON in x)
        a = a._replace(profiles=frozenset(x.removeprefix(QOS) for x in said(want, QOS) if QOS_ON not in x))
        for p in ports:
            if p in on or out[p].policy.startswith(POLICY):
                out[p] = out[p]._replace(policy=on.get(p, ""))
    if differs(LOGIN, LOGIN_BY, LOGIN_ON):
        a = a._replace(auth=frozenset(x.removeprefix(LOGIN) for x in said(want, LOGIN)),
                       radius=frozenset(x.removeprefix(LOGIN_BY) for x in said(want, LOGIN_BY)))
        asks = {p: frozenset(x.split(", ")) - {"auto"} for p, _, x in (x.removeprefix(LOGIN_ON).partition(": ") for x in said(want, LOGIN_ON))}
        for p in ports:
            if not p.startswith("Po"):
                out[p] = out[p]._replace(auth=asks.get(p, OPEN) if a.auth else frozenset())
    out[WHOLE] = a


def goal(mapped, want, live, now, uplink):
    """{name: State} with `want` on the mapped ports and the port-channels they are in; what `want` and `live` agree on stays as it is."""
    out, every, had, done = dict(now), frozenset(want.vlans | (live.vlans or frozenset())), members(now), set()
    voice, voiced = phones(want), phones(live)
    for idx, port in enumerate(mapped, start=1):
        w, l, s = want.ports[idx], live.ports[idx], now[port]
        channel = "" if w.lag is None else f"Po{w.lag}"
        if w.lag == l.lag:
            channel = s.lag
        poe = s.poe if w.poe is None or not s.poe or w.poe == (s.poe != "never") else "auto" if w.poe else "never"
        s = s._replace(enabled=w.enabled, name=w.name if w.name and w.name != l.name else s.name, poe=poe, lag=channel,
                       static=s.static and channel == s.lag, protected=s.protected if w.isolated == l.isolated else GROUP if w.isolated else "",
                       storm=s.storm if w.storm in (None, l.storm) else w.storm,
                       speed=s.speed if w.speed == l.speed else SPEEDS[port[:2]][w.speed[0]] if w.speed else NEGOTIATED.get(port[:2], ""),
                       shape=s.shape if w.egress == l.egress else w.egress, loop=s.loop if w.loop == l.loop else w.loop,
                       secure=s.secure if w.secure == l.secure else w.secure, voice=0 if channel and channel != s.lag else s.voice)
        carrier, joined = channel or port, now[port].lag != channel
        if channel and joined and s.mode == "access" and w.native:
            s = s._replace(access=w.native)     # its own is not in use any more, but would still keep phones off that VLAN
        out[port] = s
        if channel and joined and channel not in had:
            out[channel] = out[channel]._replace(enabled=True)      # one that was shut by hand would cut its ports off
        if want.priority is not None and (joined or (w.stp, w.edge) != (l.stp, l.edge)):
            out[carrier] = out[carrier]._replace(stp=w.stp, edge=w.edge)
        # UniFi gives every port of an aggregation the same VLANs. Those of a port-channel that was empty, or of a port that comes
        # out of one, are not in `live`.
        if carrier in done or not ((w.native, w.tagged, voice.get(port)) != (l.native, l.tagged, voiced.get(port)) or joined and carrier not in had) or not w.native:
            continue
        done.add(carrier)
        own = 0 if port in voiced or port in voice or channel else now[port].voice      # that of a voice VLAN the agent was told to leave
        s = with_vlans(out[carrier], w.native, frozenset(w.tagged), every, voice.get(port, 0))
        out[carrier] = s._replace(voice=own) if own and s.mode == "access" else s
    if WHOLE in now:
        a, ports = now[WHOLE], [(now[p], s) for p, s in out.items() if p not in (MIRROR, WHOLE)]
        def still(has, field):      # on with the first port that gets it, off with the last. One that had it while it was off gets it by no push
            had, new = ([bool(getattr(s, field)) for s in x] for x in zip(*ports))
            return any(n and not h for h, n in zip(had, new)) or has and (any(new) or not any(had))
        def said(config, start):
            return {x for x in config.extra or () if x.startswith(start)}
        snooped = a.snooped if said(want, SNOOPING) == said(live, SNOOPING) else every if said(want, SNOOPING) else frozenset()
        out[WHOLE] = a._replace(loop=still(a.loop, "loop"), locks=still(a.locks, "secure"), voices=still(a.voices, "voice"), snooped=snooped)
        _more(out, want, live)
        if any(said(want, x) != said(live, x) for x in (FILTER, FILTERED)):
            lists = frozenset(x.removeprefix(FILTER) for x in said(want, FILTER))
            on = {p for x in said(want, FILTERED) if ": " not in x for p in x.removeprefix(FILTERED).split()}
            own = dict(x.removeprefix(FILTERED).split(": ") for x in said(want, FILTERED) if ": " in x)
            out[WHOLE] = out[WHOLE]._replace(lists=lists)
            for p, s in out.items():
                if p not in (MIRROR, WHOLE):
                    out[p] = s._replace(filters=s.filters - ours(s.filters) | ({x.split()[0] for x in lists} & set(LISTS) | ({own[p]} if p in own else set()) if p in on else set()))
        if want.priority is not None:
            edges = [p for p in want.ports.values() if p.edge == "enabled"]
            out[WHOLE] = out[WHOLE]._replace(tree=a.tree or want.stp, priority=want.priority,
                                             guard=any(p.guard for p in edges) if edges else a.guard)
        if snooped and said(want, SNOOPING):        # also when only the trust is missing: without it nobody gets an address
            up = out[mapped[uplink - 1]].lag or mapped[uplink - 1]
            out[up] = out[up]._replace(trust=True)
    if MIRROR in now:
        asked = [(mapped[p.mirror - 1], mapped[i - 1]) for i, p in want.ports.items() if p.mirror]
        if {i: p.mirror for i, p in want.ports.items()} != {i: p.mirror for i, p in live.ports.items()}:
            out[MIRROR] = State(MIRROR, source=asked[0][0], probe=asked[0][1]) if asked else State(MIRROR)
    return out


def _vlans(a, b, fresh):
    fresh = fresh or a.mode != b.mode
    if b.mode == "access":
        out = [f"switchport access vlan {b.access}"] if fresh or a.access != b.access else []
    else:
        # Set before the mode, so that a port that becomes a trunk never carries more than it should.
        out = ["switchport trunk allowed vlan " + (b.allowed if b.allowed == portcfg.ALL else portcfg.ranges(b.allowed))] \
            if fresh or a.allowed != b.allowed else []
        if fresh or a.native != b.native:
            out.append(f"switchport trunk native vlan {b.native}")
    return out + ([f"switchport mode {b.mode}"] if fresh else [])


def _storm(a, b):
    """A level or a rate of broadcasts also switches it on, those of the others do not (CLI guide), so both are sent."""
    kinds, out = {x.split()[0] for x in b}, []
    for x in sorted(a - b):
        if x.split()[0] not in kinds:
            out += [f"no storm-control {x.rpartition(' ')[0]}", f"no storm-control {x.split()[0]}"]
    for x in sorted(b - a):
        out += [f"storm-control {x}", f"storm-control {x.split()[0]}"]
    return out


def _secure(a, b):
    """The clients are listed before the port is closed to all others, and it is open again before they go."""
    out, does = [], "switchport port-security"
    closes = b is not None and LEARNED not in b and (a is None or LEARNED in a)
    had, has = ((x or frozenset()) - {LEARNED} for x in (a, b))
    if a is not None and b is None:
        out += [f"no {does}", f"no {does} dynamic"]
    out += [f"{does} mac-address {x}" for x in sorted(has - had)]
    out += [f"no {does} mac-address {x}" for x in sorted(had - has)]
    return out + ([f"{does} dynamic 0", does] if closes else [])


def _igmp(a, b, on):
    """IGMP snooping of the VLANs. It is never set for the whole switch, and MLD snooping is not touched."""
    out, no = [], "" if on else "no "
    kept = {x.split()[0] for x in b if " address " in x}        # a new address takes the place of the old one
    for x in sorted(b - a if on else a - b):
        v, _, rest = x.partition(" ")
        what, _, arg = rest.partition(" ")
        if x == "querier":
            out.append(f"{no}ip igmp snooping querier")
        elif what in ("querier", "address"):
            if on or what == "querier" or v not in kept:
                out.append(f"{no}ip igmp snooping querier vlan {v}" + (f" address {arg}" if on else " address") * (what == "address"))
        else:
            out.append(f"{no}ip igmp snooping vlan {v}" + {"": "", "fast": " immediate-leave", "router": f" mrouter interface {arg}"}[what])
    return out


def _whole(a, b, on):
    """What goes on for the whole switch, after its ports, or off, before them."""
    out = [] if on else [OFF.get(x, f"no {x}") for x in reversed(LOGINS) if x in a.auth - b.auth]
    if a.loop != b.loop and b.loop != on:   # the switch takes it on a port only while it is on for all (CLI guide)
        out.append("keepalive" if b.loop else "no keepalive")
    if on and b.tree and not a.tree:
        out.append("spanning-tree")
    if on and b.priority != a.priority and b.priority is not None:
        out.append(f"spanning-tree priority {b.priority}")
    for field, command in (("guard", "spanning-tree bpdu-protection"), ("locks", "switchport port-security"), ("voices", "switchport voice vlan")):
        if getattr(b, field) == on != getattr(a, field):
            out.append(command if on else f"no {command}")
    if on and b.snooped - a.snooped:
        out += [f"ip dhcp snooping vlan {portcfg.ranges(b.snooped - a.snooped)}"] + ["ip dhcp snooping"] * (not a.snooped)
    if not on and a.snooped - b.snooped:
        out += ["no ip dhcp snooping"] * (not b.snooped) + [f"no ip dhcp snooping vlan {portcfg.ranges(a.snooped - b.snooped)}"]
    out += _igmp(a.igmp or frozenset(), b.igmp or frozenset(), on) + dellos6_l3.steps(a.l3, b.l3, on)
    if on and a.mtu != b.mtu:
        out.append(f"system jumbo mtu {b.mtu}" if b.mtu else "no system jumbo mtu")
    return out + [x for x in LOGINS if on and x in b.auth - a.auth]


def _servers(a, b):
    """(the commands for new servers, those to take old ones away: last of all, as their key is not known any more if the rest fails).
    A key is never in a plan: "key of <address>" is what the session types it for."""
    def address(x):
        return x.partition(":")[0]
    out, off = [], [f"no radius server {address(x)}" for x in sorted(a.radius) if address(x) not in map(address, b.radius)]
    for x in sorted(b.radius - a.radius):
        ip, _, port = x.removesuffix(OTHER_KEY).partition(":")
        out += [f"radius server auth {ip}", f"auth-port {port}", f"key of {ip}", "exit"]
    return out, off


def _profiles(a, b, now):
    """(the commands that take away the QoS policies that change, off their ports first, and write them anew, their names)."""
    def policies(s):
        out = {}
        for x in s.profiles:
            name, _, rest = x.partition(" ")
            out.setdefault(name, {})
            if rest:
                number, _, says = rest.partition(" ")
                out[name][int(number)] = says
        return out
    had, has, out = policies(a), policies(b), []
    stale = {n for n in had if had[n] != has.get(n)}
    for port, s in now.items():
        if port not in (MIRROR, WHOLE) and s.policy in stale:
            out += [_interface(port), f"no service-policy in {s.policy}", "exit"]
    for n in sorted(stale):
        out += [f"no policy-map {n}", *(f"no class-map {n}-{k}" for k in sorted(had[n]))]
    for n in sorted(has):
        if n not in stale and n in had:
            continue
        for k, says in sorted(has[n].items()):
            out += [f"class-map match-all {n}-{k}", *says.partition(" -> ")[0].split("; "), "exit"]
        out.append(f"policy-map {n} in")
        for k, says in sorted(has[n].items()):
            out += [f"class {n}-{k}", *says.partition(" -> ")[2].split("; "), "exit"]
        out.append("exit")
    return out, stale


def _interface(port):
    return f"interface port-channel {port[2:]}" if port.startswith("Po") else f"interface {port}"


def _logins(a, b):
    """802.1X on a port. What is not said is the default: it asks."""
    out = []
    for start, off in (("port-control ", "authentication port-control auto"), ("host-mode ", "no authentication host-mode")):
        x, y = (next((w for w in s if w.startswith(start)), "") for s in (a, b))
        if x != y:
            out.append(f"authentication {y}" if y else off)
    return out + ([f"{'' if 'mab' in b else 'no '}mab"] if ("mab" in a) != ("mab" in b) else [])


def _attach(names, on):
    order = sorted(ours(names), key=lambda n: -_at(n)[1])
    return [f"{_at(n)[0]} access-group {n} in {_at(n)[1]}" for n in order] if on else \
        [f"no {_at(n)[0]} access-group {n} in" for n in reversed(order)]


def _lists(a, b, now):
    """(the commands that take away the lists that change, off their ports first, and write them anew, the names of those lists)."""
    def rules(s):
        out = {}
        for x in s.lists:
            name, _, rest = x.partition(" ")
            number, _, rule = rest.partition(" ")
            out.setdefault(name, {})[int(number or 0)] = rule
        return {name: [r for _, r in sorted(x.items()) if r] for name, x in out.items()}
    had, has, out = rules(a), rules(b), []
    stale = {n for n in had if had[n] != has.get(n)}
    if REST in stale:               # without it the others would drop everything
        stale = set(had)
    for port, s in now.items():
        if port != WHOLE and s.filters & stale:
            out += [_interface(port), *_attach(s.filters & stale, False), "exit"]
    def head(n):
        return f"mac access-list extended {n}" if _at(n)[0] == "mac" else f"ip access-list {n}"
    out += [f"no {head(n)}" for n in sorted(stale, key=lambda n: (_at(n)[1], n))]
    for n in sorted(has, key=lambda n: (-_at(n)[1], n)):
        if n in stale or n not in had:
            out += [head(n), *has[n], "exit"]
    return out, stale


def port_steps(a, b, fresh=False):
    """The commands in `interface` from State a to b. The port goes off first and on last, also while
    it comes out of a port-channel: it would carry its old VLANs for a moment. `fresh`: its own VLANs were not in use,
    so all of them are set."""
    leaves = bool(a.lag) and a.lag != b.lag
    out = ["shutdown"] if a.enabled and (leaves or not b.enabled) else []
    out += _attach(a.filters - b.filters, False)
    if leaves:
        out.append("no channel-group")
    if b.name != a.name:
        out.append(f'description "{b.name}"' if b.name else "no description")
    if not b.lag or not a.lag:      # in a port-channel, its VLANs count
        out += _vlans(a, b, fresh)
    if a.med != b.med:
        out.append("lldp med" if b.med else "no lldp med")
    out += _logins(a.auth, b.auth)
    if a.policy != b.policy:
        out += [f"no service-policy in {a.policy}"] * bool(a.policy) + [f"service-policy in {b.policy}"] * bool(b.policy)
    if a.protected != b.protected:
        out += ["no switchport protected"] * bool(a.protected) + [f"switchport protected {b.protected}"] * bool(b.protected)
    if a.stp != b.stp:
        out.append(f"{'no ' * b.stp}spanning-tree disable")
    if a.edge != b.edge:
        out += EDGE[b.edge]
    out += _storm(a.storm, b.storm)
    if a.shape != b.shape:
        out.append(f"traffic-shape {b.shape} kbps" if b.shape else "no traffic-shape")
    if a.speed != b.speed:
        out.append(f"speed {b.speed}" if b.speed else "no speed")
    if a.trust != b.trust:
        out.append(f"{'' if b.trust else 'no '}ip dhcp snooping trust")
    if a.loop != b.loop:
        out.append("keepalive" if b.loop else "no keepalive")
    out += _secure(a.secure, b.secure)
    if a.poe != b.poe and b.poe:
        out.append(f"power inline {b.poe}")
    out += _attach(b.filters - a.filters, True)
    if b.lag and a.lag != b.lag:
        out.append(f"channel-group {b.lag[2:]} mode {'on' if b.static else 'active'}")
    if b.enabled and (leaves or not a.enabled):
        out.append("no shutdown")
    return out


def _mirror(s, on):
    ends = [f"monitor session {SESSION} {what} interface {p}" for what, p in (("destination", s.probe), ("source", s.source)) if p]
    mode = [f"monitor session {SESSION} mode"] * bool(ends and s.enabled)
    return ends + mode if on else [f"no {c}".partition(f" {s.probe}")[0] if " destination " in c else f"no {c}" for c in mode + ends[::-1]]


def steps(now, to, make=(), drop=()):
    """Every command from `now` to `to`, with the VLANs to make before and to delete after. Port-channels come before the ports that
    join them; mirroring stops before its ports change and starts after."""
    body, was, will = [], members(now), members(to)
    for v in sorted(make):
        body += [f"vlan {v}", "exit"]
    whole = now.get(WHOLE, State(WHOLE)), to.get(WHOLE, State(WHOLE))
    if whole[0].igmp is not None:           # a new VLAN has it, and one that goes takes it along
        whole = whole[0]._replace(igmp=frozenset(x for x in whole[0].igmp | {str(v) for v in make} if x.split()[0] not in map(str, drop))), whole[1]
    body += _whole(*whole, False)
    lists, stale = _lists(*whole, now)
    profiles, old = _profiles(*whole, now)
    servers, gone = _servers(*whole)
    body += lists + profiles + servers
    # No VLAN may be the voice VLAN of one port and the untagged one of another (CLI guide), not even for a moment.
    voices = [(p, now[p].voice, s.voice) for p, s in to.items() if p not in (MIRROR, WHOLE) and s.voice != now[p].voice]
    for p, had, _ in voices:
        body += [_interface(p), "no switchport voice vlan", "exit"] * bool(had)
    copied = now.get(MIRROR, State(MIRROR)), to.get(MIRROR, State(MIRROR))
    if copied[0] != copied[1]:
        body += _mirror(copied[0], False)
    for port in sorted(to, key=lambda p: not p.startswith("Po")):       # stable: the ports stay in the switch's order
        if port in (MIRROR, WHOLE):
            continue
        a, b = now[port]._replace(filters=now[port].filters - stale), to[port]
        a = a._replace(policy="") if a.policy in old else a
        if mine := port_steps(a, b, bool(a.lag and not b.lag or port in will and port not in was)):
            body += [_interface(port), *mine, "exit"]
    if copied[0] != copied[1]:
        body += _mirror(copied[1], True)
    for p, _, new in voices:
        body += [_interface(p), f"switchport voice vlan {new}", "exit"] * bool(new)
    body += _whole(*whole, True) + gone
    body += [f"no vlan {v}" for v in sorted(drop)]
    return ["configure", *body, "exit"] if body else []


def _groups(mapped, want, live, now, uplink):
    """Why the link aggregations of `want` cannot be made."""
    out, groups, have = [], {}, members(now)
    for idx, p in want.ports.items():
        if p.lag:
            groups.setdefault(p.lag, []).append(mapped[idx - 1])
    for lag, ports in groups.items():
        channel = f"Po{lag}"
        if channel not in now:
            out.append(f"ports {ports}: the switch has no port-channel left for this link aggregation")
        elif len(ports) > MAX_MEMBERS:
            out.append(f"ports {ports}: at most {MAX_MEMBERS} ports fit in a link aggregation")
        elif len({p[:2] for p in ports}) > 1:
            out.append(f"ports {ports}: a link aggregation needs ports of one kind")
    for channel, ports in have.items():
        idxs = [i for i, p in enumerate(mapped, start=1) if p in ports]
        if set(ports) - set(mapped) and any(want.ports[i] != live.ports[i] for i in idxs):
            out.append(f"{channel} also has ports that are not mapped, so it is not changed")
    def beside(config):
        return {i for i, p in config.ports.items() if uplink and p.lag and p.lag == config.ports[uplink].lag}
    if beside(want) != beside(live):
        out.append(f"port {uplink} is the uplink and its link aggregation would change: do that on the switch")
    return out


def _closed(mapped, want, live, uplink):
    """Why port security cannot be set as asked."""
    out = []
    for i, p in want.ports.items():
        if p.secure is None or p.secure == live.ports[i].secure:
            continue
        if i == uplink or p.lag:
            out.append(f"port {i} is {'the uplink' if i == uplink else 'in a link aggregation'} and is not closed to other clients")
        elif len(p.secure) > MAX_SECURE:
            out.append(f"port {i}: {len(p.secure)} pairs of a client and a VLAN, and the switch takes {MAX_SECURE}")
    return out


def _mirrors(mapped, want, live, now, uplink):
    asked = {i: p.mirror for i, p in want.ports.items() if p.mirror is not None}
    if asked == {i: p.mirror for i, p in live.ports.items() if p.mirror is not None}:
        return []
    out = [] if MIRROR in now else [f"monitor session {SESSION} is set by hand, so mirroring is not changed"]
    if len(asked) > 1:
        out.append(f"ports {sorted(asked)} would each get a copy of a port: the agent sets one mirror")
    for probe, source in asked.items():
        if not 1 <= source <= len(mapped) or source == probe:
            out.append(f"port {probe}: mirror of port {source} is not possible")
        if probe == uplink or want.ports[probe].lag:
            out.append(f"port {probe} is {'the uplink' if probe == uplink else 'in a link aggregation'} and cannot be the end of a mirror: "
                       "that port carries nothing else")
    return out


def _asleep(mapped, want, now, leave):
    """What a port has does nothing while it is off for the whole switch. With the first port that gets it, it would wake up on the
    ports the agent leaves alone too: `leave` of UniFi's, and those that are not mapped."""
    out, whole, voice = [], now.get(WHOLE, State()), phones(want)
    mine = {p: want.ports[i] for i, p in enumerate(mapped, start=1) if i not in leave}
    for on, field, what in (("loop", "loop", "loop protection"), ("locks", "secure", "port security"), ("voices", "voice", "a voice VLAN")):
        has = {p for p, s in now.items() if p not in (MIRROR, WHOLE) and getattr(s, field)} if field != "secure" else \
            {p for p, s in now.items() if s.secure is not None}
        asked = {p for p, w in mine.items() if (voice.get(p) if field == "voice" else getattr(w, field) not in (None, False))}
        other = {p for p in has if p not in mine or p in asked and LEARNED in (now[p].secure or ())}
        if not getattr(whole, on) and asked - has and other:
            out.append(f"{what} would go on for the whole switch, and with it on {sorted(other)}, which the agent leaves alone: "
                       "take it off there on the switch first")
    return out


def refusals(mapped, want, live, now, uplink, up, leave=()):
    """Why `want` must not be sent, in words. `up` are the UniFi ports with a link, `leave` those the agent does not change."""
    out = []
    if live.vlans is None:
        out.append("the switch does not list its VLANs (`show vlan`)")
    if not uplink:
        out.append("DELLOS6_UPLINK is not set, and the agent writes only when it knows the uplink for sure")
    elif no := portcfg.no_link(uplink, up, "DELLOS6_UPLINK"):
        out += no
    else:
        w, l = want.ports[uplink], live.ports[uplink]
        if not w.enabled:
            out.append(f"port {uplink} is the uplink and would be disabled")
        if w.native != l.native:
            out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {l.native} to {w.native}")
        if lost := l.tagged - w.tagged:
            out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}: do that on the switch")
        own = now.get(mapped[uplink - 1], State())
        if now.get(own.lag, own).mode != "trunk" and w.tagged:
            out.append(f"port {uplink} is the uplink and is not in trunk mode: do that on the switch")
        out += portcfg.powerless(want, live, uplink)
    out += _groups(mapped, want, live, now, uplink) + _mirrors(mapped, want, live, now, uplink) \
        + _closed(mapped, want, live, uplink) + _asleep(mapped, want, now, leave)
    if beyond := sorted(v for v in want.vlans if v > MAX_VID):
        out.append(f"VLANs {beyond}: the switch goes up to {MAX_VID}")
    for idx, port in enumerate(mapped, start=1):
        w, l = want.ports[idx], live.ports[idx]
        if port not in now:
            out.append(f"port {idx} ({port}) is not on the switch")
        elif l.odd and w != l:
            out.append(f"port {idx} ({port}) is {l.odd}, which the agent does not change: leave it out of DELLOS6_PORTS")
        elif (c := now.get(now[port].lag, now[port])).mode == "trunk" and (new := {
                v for v in want.vlans - (live.vlans or want.vlans) - w.tagged - {w.native} if c.allowed == portcfg.ALL
                or v in c.allowed and (w.native, w.tagged) == (l.native, l.tagged)}):       # else its list is written anew
            out.append(f"port {idx} ({port}) carries every VLAN, so also the new {sorted(new)}: give it a list of VLANs on the switch first"
                       if c.allowed == portcfg.ALL else f"port {idx} ({port}) already lists the new VLANs {sorted(new)}: take them off its list on the switch first")
        elif w.native is None and l.native is not None:
            out.append(f"port {idx} ({port}) would have no untagged VLAN, which the agent does not set")
    return out
