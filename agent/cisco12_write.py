"""The features of IOS 12.2 the read path cannot show: the write translators for the 3750G.

`cisco12_cfg.py` holds the VLAN, name, spanning-tree and shutdown lines. This module holds the rest of what
the controller can ask for and IOS 12.2 can do:

  * link aggregation (`channel-group` and the `Port-channelN` block);
  * a SPAN mirror (`monitor session`);
  * storm control (`storm-control ... level`);
  * port isolation (`switchport protected`);
  * port security (`switchport port-security`);
  * the forced speed and duplex (`speed`, `duplex`);
  * the err-disable recovery timer (`errdisable recovery cause|interval`).

Every function here is a pure function of the controller's config: the IOS lines out, the notes that say what
was left out. Nothing here talks to a switch.

What IOS 12.2 on this platform cannot express is named, with the reason, and never silently dropped:

  * **Jumbo frames.** `system mtu jumbo <bytes>` exists on the 3750 (1500 to 9000), but Cisco's own command
    reference says a change of the system or jumbo MTU only takes effect after the switch is reset. The agent
    never resets a switch that carries the network, so the jumbo MTU is left alone and named.
  * **The STP mode as the controller means it.** UniFi offers RSTP. IOS 12.2 knows `pvst`, `rapid-pvst` and
    `mst`; none of them is RSTP. The mode is the operator's choice (CISCO12_STP_MODE), not the controller's.
  * **The MST region.** `spanning-tree mst configuration` is a sub-mode that names a region, a revision and a
    list of VLANs per instance. UniFi has no such notion, so the region is left as the switch has it; only the
    instance-0 priority is written.
  * **Storm control on unknown unicast.** UniFi's `stormctrl.ucast` limits unknown unicast; IOS 12.2's
    `storm-control unicast` limits *all* unicast, which would throttle a server or an uplink. It is named and
    left out rather than translated into something else.
"""

import re

from cisco_num import ascii_int

MAX_CHANNEL = 48        # port-channel numbers on a 3750G (IOS 12.2: 1-48)
# The number a SPAN session may carry is 1 to 66 (Catalyst 3750 configuration guide, 12.2(55)SE, "Configuring
# SPAN and RSPAN": "For session_number, the range is 1 to 66"), and the switch runs at most two of them at
# once ("the switch supports a maximum of two sessions (local or RSPAN) with source ports or VLANs"). The
# number and the concurrency are two different limits, and both are enforced.
MAX_SESSION = 66        # the number a SPAN session may carry
MAX_ACTIVE_SESSIONS = 2  # how many sessions may run at the same time
CHANNEL_RE = re.compile(r"^Port-channel(\d+)$")
GROUP_RE = re.compile(r"^channel-group (\d+) mode (active|passive|on)$")
SESSION_RE = re.compile(r"^monitor session (\d+) ")
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
# The speeds a 3750G's copper ports can be forced to. The controller says "enabled" and "disabled" for the
# duplex; IOS says "full" and "half".
SPEEDS = {"10": ("half", "full"), "100": ("half", "full"), "1000": ("full",)}


# --- link aggregation -----------------------------------------------------------------------------------------

def lags(ports):
    """{lag id: [member UniFi port indexes]} for every port the controller put in an aggregation."""
    out = {}
    for idx, p in sorted(ports.items()):
        if p.get("opmode") != "aggregate":
            continue
        lag = ascii_int(p.get("lag", ""), 0, 10 ** 6)
        if lag is not None:
            out.setdefault(lag, []).append(idx)
    return out


def plan_lag(ports, port_names, notes):
    """(members, masters) for the aggregations: members is {port idx: lag id}, masters is {lag id: port idx}.

    The lowest member is the master: the controller keeps an aggregation's settings on it, and the channel
    carries that configuration. An aggregation of one port is not an aggregation: it is an ordinary port, and
    that is said in the notes.
    """
    members, masters = {}, {}
    for lag, idxs in lags(ports).items():
        if not 1 <= lag <= MAX_CHANNEL:
            notes.append(f"lag {lag}: port-channel numbers run 1-{MAX_CHANNEL}; not translated")
            continue
        if len(idxs) < 2:
            notes.append(f"port {idxs[0]}: an aggregation of one port is an ordinary port")
            continue
        masters[lag] = idxs[0]
        members.update({i: lag for i in idxs})
    return members, masters


def channel_block(lag):
    """The name of the interface block of a channel."""
    return f"Port-channel{lag}"


def is_channel(block):
    """Whether a block name is a channel's."""
    return bool(CHANNEL_RE.match(block))


def channel_lines(lag, native, tagged, dot1q=True):
    """The IOS lines of a `Port-channelN` block: the switchport lines the master carries.

    The channel is what carries the VLANs: on IOS 12.2 the members of a channel cannot carry their own
    switchport lines (they would be refused), so the channel's are set and the members' are left.
    """
    from cisco12_cfg import vlan_lines
    if native is None:
        return []
    return vlan_lines(native, tagged, dot1q)


def channel_group_line(lag, protocol="active"):
    """The line that puts a port into a channel."""
    return f"channel-group {lag} mode {protocol}"


def leaving_lines(old, new):
    """A member's lines for a port that was in a channel and is not in that same one any more.

    IOS keeps the channel-group of a port until it is removed, and refuses a second one, so it is removed
    first.
    """
    was = next((l for l in old or [] if GROUP_RE.match(l)), None)
    if was and was not in new:
        return ["no channel-group"] + list(new)
    return list(new)


# --- SPAN mirroring -------------------------------------------------------------------------------------------

def plan_mirror(ports, port_names, notes):
    """{session number: [IOS lines]} for the mirrors the controller asks for.

    A session's number is not the destination's port number: IOS 12.2 numbers the sessions 1 to 66 and runs
    two of them at a time (Catalyst 3750 configuration guide, 12.2(55)SE). The numbers are handed out in the
    order of the destination's port number, so a mirror keeps its number as long as it is there, and a third
    mirror is named and left out: the switch would refuse it.
    """
    wanted = []
    for dst, p in sorted(ports.items()):
        if p.get("opmode") != "mirror":
            continue
        src = ascii_int(p.get("mirror_port", ""), 0, 10 ** 6)
        if src is None or not 1 <= src <= len(port_names) or src == dst:
            notes.append(f"port {dst}: a mirror of port {p.get('mirror_port')!r} is not possible here; not translated")
            continue
        wanted.append((dst, src))

    if len(wanted) > MAX_ACTIVE_SESSIONS:
        # The switch runs two sessions at a time. The first two (the lowest destination port numbers) are
        # translated; the rest are named, so a mirror is never silently dropped.
        for dst, _src in wanted[MAX_ACTIVE_SESSIONS:]:
            notes.append(f"port {dst}: this switch runs {MAX_ACTIVE_SESSIONS} SPAN sessions at a time; "
                         "the mirror is not translated")
        wanted = wanted[:MAX_ACTIVE_SESSIONS]

    out = {}
    for number, (dst, src) in enumerate(wanted, start=1):
        out[number] = [f"monitor session {number} source interface {port_names[src - 1]} both",
                       f"monitor session {number} destination interface {port_names[dst - 1]}"]
    return out


def span_changes(new, old):
    """(commands that remove the changed or gone sessions, commands that add the new ones).

    A session whose source or destination changed is removed and built again: a `source` line adds to a session,
    it does not replace it.
    """
    def by_session(lines):
        out = {}
        for l in lines or []:
            m = SESSION_RE.match(l)
            if m:
                out.setdefault(int(m.group(1)), []).append(l)
        return out

    n, o = by_session(new), by_session(old)
    off = [f"no monitor session {s}" for s in sorted(o) if n.get(s) != o[s]]
    on = [l for s in sorted(n) if n[s] != o.get(s) for l in n[s]]
    return off, on


def removed_channels(desired, applied):
    """The commands that remove the channels that are gone."""
    return [f"no interface {b}" for b in sorted(applied) if is_channel(b) and b not in desired]


# --- storm control --------------------------------------------------------------------------------------------

def storm_lines(p, idx, notes):
    """The `storm-control` lines of a port, and the notes about what was left out.

    UniFi's storm control is a rate in packets per second, or a level as a percentage of the line rate. IOS
    12.2 takes both forms: `level <pps>` and `level <percent>`.

    UniFi's unknown-unicast storm control is not translated: IOS 12.2's `storm-control unicast` limits *all*
    unicast on the port, which would throttle a server or an uplink to the same rate as a storm.
    """
    if p.get("stormctrl.status") != "enabled":
        return []
    kind = p.get("stormctrl.type", "rate")
    lines = []
    for key, word in (("bcast", "broadcast"), ("mcast", "multicast")):
        if f"stormctrl.{key}" not in p:
            continue
        raw = p[f"stormctrl.{key}"]
        text = None
        if kind == "rate":
            v = ascii_int(raw, 0, 1488095)   # 1 Gbit/s of 64-byte frames
            if v is not None:
                text = f"pps {v}"
        elif kind == "level":
            try:
                v = float(raw)
            except (TypeError, ValueError):
                v = None
            if v is not None and 0 <= v <= 100:
                text = f"{v:.2f}"       # IOS keeps two decimals and prints them, so the read-back line is this one
        if text is None:
            notes.append(f"port {idx}: storm control {word} {raw!r} ({kind}) is out of range; skipped")
        else:
            lines.append(f"storm-control {word} level {text}")
    if "stormctrl.ucast" in p:
        notes.append(f"port {idx}: unknown-unicast storm control is not translated: IOS's unicast storm control "
                     "limits all unicast")
    return lines


def storm_undo(lines):
    """The commands that remove the storm-control lines of a port."""
    out = []
    for l in lines or []:
        m = re.match(r"^storm-control (broadcast|multicast|unicast) level ", l)
        if m:
            out.append(f"no storm-control {m.group(1)} level")
    return out


# --- port isolation -------------------------------------------------------------------------------------------

def isolation_line(p):
    """`switchport protected` when the controller isolates the port, else None.

    IOS 12.2's protected port (a port that may not talk to another protected port on the same switch) is
    UniFi's "port isolation". There is no "no switchport protected" in the render: the undo line comes from
    what the switch has.
    """
    return "switchport protected" if p.get("isolation") == "enabled" else None


# --- port security --------------------------------------------------------------------------------------------

def secure_macs(p, idx, notes):
    """The MAC addresses the controller binds to a port."""
    out = []
    for k in sorted((k for k in p if re.fullmatch(r"port-security\.mac\.\d+", k)),
                    key=lambda k: int(k.rpartition(".")[2])):
        mac = p[k].strip().lower()
        if MAC_RE.fullmatch(mac):
            if mac not in out:
                out.append(mac)
        else:
            notes.append(f"port {idx}: port-security MAC {p[k]!r} is not a MAC address; skipped")
    return out


def security_lines(p, idx, native, tagged, notes):
    """The `switchport port-security` lines of a port.

    The order matters: IOS refuses a maximum below the number of secure MACs it already holds, so the MACs go
    first and the maximum last. `restrict` is the violation mode: it drops the unknown frames and logs them,
    like UniFi does. The default (shutdown) would error-disable the port.
    """
    if p.get("port-security") != "enabled":
        return []
    macs = secure_macs(p, idx, notes)
    if not macs:
        # IOS cannot say "no MAC allowed" (the lowest maximum is 1), so an empty list is left open, loudly. A
        # port the controller has shut is shut, so it does not need port security to be closed.
        if p.get("status") != "disabled":
            notes.append(f"port {idx}: port security is on with no MAC addresses; not translated, the port stays open")
        return []
    # On a trunk a secure MAC is bound to one VLAN, so give each MAC every VLAN the port carries.
    vlans = ([native] + list(tagged)) if tagged and native is not None else []
    lines = []
    for mac in macs:
        for vlan in (vlans or [None]):
            lines.append(f"switchport port-security mac-address {mac}" + (f" vlan {vlan}" if vlan else ""))
    lines += [f"switchport port-security maximum {len(lines)}", "switchport port-security violation restrict"]
    return lines


def security_undo(lines):
    """The commands that remove the port-security lines of a port: the MACs first, the maximum last."""
    macs = [f"no {l}" for l in lines or [] if l.startswith("switchport port-security mac-address ")]
    rest = []
    for l in lines or []:
        if l.startswith("switchport port-security mac-address "):
            continue
        if l.startswith("switchport port-security maximum"):
            rest.append(f"no {l}")
        elif l.startswith("switchport port-security violation"):
            rest.append(f"no {l}")
        elif l == "switchport port-security":
            rest.append("no switchport port-security")
    # The maximum goes last: IOS refuses a maximum below the number of MACs it holds, and the MACs go first.
    return macs + [r for r in rest if "maximum" not in r] + [r for r in rest if "maximum" in r]


# --- speed and duplex -----------------------------------------------------------------------------------------

def speed_lines(p, idx, ifname, notes):
    """The `speed` and `duplex` lines of a port.

    The controller asks for a fixed speed ("autoneg=disabled" with a "speed"). A 3750G's copper ports can be
    forced to 10, 100 or 1000 Mbit/s. A speed the port cannot take is named and the port is left on auto.
    """
    if not ifname.startswith("GigabitEthernet"):
        if p.get("autoneg") == "disabled" and p.get("speed"):
            notes.append(f"port {idx}: {ifname} is not a copper gigabit port; the speed is left on auto")
        return []
    if p.get("autoneg") != "disabled" or not p.get("speed"):
        return ["speed auto", "duplex auto"]
    speed = str(p.get("speed", "")).strip()
    # The controller says "enabled" for a full duplex and "disabled" for a half one.
    duplex = "full" if p.get("duplex", "enabled") in ("enabled", "full") else "half"
    if speed not in SPEEDS or duplex not in SPEEDS[speed]:
        notes.append(f"port {idx}: speed {speed!r} duplex {duplex!r} is not possible on {ifname}; left on auto")
        return ["speed auto", "duplex auto"]
    return [f"speed {speed}", f"duplex {duplex}"]


# --- err-disable recovery -------------------------------------------------------------------------------------

# The reasons IOS 12.2 on the 3750G knows, from `show errdisable recovery` on this switch.
ERRDISABLE_CAUSES = ("arp-inspection", "bpduguard", "channel-misconfig", "dhcp-rate-limit", "dtp-flap",
                     "gbic-invalid", "inline-power", "l2ptguard", "link-flap", "loopback", "pagp-flap",
                     "mac-limit", "port-mode-failure", "pppoe-ia-rate-limit", "psecure-violation",
                     "security-violation", "sfp-config-mismatch", "small-frame", "storm-control", "udld", "vmps")


def errdisable_lines(causes, interval=None, notes=None):
    """The `errdisable recovery` lines: the recovery timer for the reasons, and the interval.

    `causes` is the set of reasons the operator wants a timer for. A reason IOS 12.2 does not know is named and
    left out. The interval is in seconds (10 to 3600 on IOS 12.2).
    """
    lines = []
    for cause in sorted(causes or ()):
        if cause not in ERRDISABLE_CAUSES:
            if notes is not None:
                notes.append(f"err-disable recovery: {cause!r} is not a reason this IOS 12.2 knows; left out")
            continue
        lines.append(f"errdisable recovery cause {cause}")
    if interval is not None:
        v = ascii_int(interval, 10, 3600)
        if v is None:
            if notes is not None:
                notes.append(f"err-disable recovery interval {interval!r} is not between 10 and 3600 seconds; left as is")
        else:
            lines.append(f"errdisable recovery interval {v}")
    return lines


def errdisable_undo(lines):
    """The commands that remove the err-disable recovery lines."""
    out = []
    for l in lines or []:
        if l.startswith("errdisable recovery cause "):
            out.append(f"no {l}")
        elif l.startswith("errdisable recovery interval "):
            out.append(f"no {l}")
    return out


# --- what IOS 12.2 on this platform cannot do -------------------------------------------------------------------

#: The things the controller can ask for that IOS 12.2 on the 3750G cannot express, with the reason. The write
#: path names them in the notes, so a setting the controller sends is never silently ignored.
UNSUPPORTED = {
    "jumbo-mtu": "system mtu jumbo takes effect only after the switch is reset (Cisco's 12.2(55)SE command "
                 "reference); the agent never resets a switch that carries the network",
    "stp-rstp": "UniFi's RSTP is not an IOS 12.2 spanning-tree mode (pvst, rapid-pvst, mst); the mode is the "
                "operator's choice (CISCO12_STP_MODE)",
    "mst-region": "the MST region (name, revision, VLANs per instance) has no counterpart in the controller's "
                  "config; only the instance-0 priority is written",
    "storm-unicast": "UniFi's unknown-unicast storm control is not translated: IOS's unicast storm control "
                      "limits all unicast, which would throttle a server or an uplink",
    "dot1x": "802.1X needs a RADIUS server the controller does not configure; the backend claims no 802.1X feature",
    "poe": "the WS-C3750G-24T-S has no PoE port, so there is no PoE mode to set",
    "port-speed-10g": "a 3750G-24T-S has no ten-gigabit port",
}


def unsupported_notes(keys, notes):
    """The notes for the things the controller asked for that this platform cannot do."""
    for key in sorted(keys or ()):
        if key in UNSUPPORTED:
            notes.append(f"{key}: not supported on this switch: {UNSUPPORTED[key]}")
    return notes
