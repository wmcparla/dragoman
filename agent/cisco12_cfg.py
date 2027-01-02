"""UniFi's config as IOS 12.2 commands for the classic Catalyst (docs/cisco12.md, "Write").

Pure functions: the controller's `system_cfg` in, IOS 12.2 lines out, plus the notes that say what was left
out. Nothing here talks to a switch.

IOS 12.2 syntax differs from IOS-XE in ways this file accounts for:
  * a trunk needs `switchport trunk encapsulation dot1q` before its VLAN lines on the 3750 (the running config
    of the switch this is written for shows it on every trunk);
  * `switchport mode trunk` is refused on a port that carries no VLAN but the native one;
  * the spanning-tree mode is `pvst`, `rapid-pvst` or `mst`; UniFi's RSTP is not one of them, so the mode is
    the operator's choice (CISCO12_STP_MODE), defaulting to rapid-PVST, which is the closest to UniFi's RSTP;
  * `spanning-tree vlan 1-4094 priority` is the PVST form; the MST form is `spanning-tree mst 0 priority`;
  * `switchport trunk allowed vlan` is written as a list, and IOS 12.2 rewrites it as ranges.

The lock-out guard lives here: `GUARDED` names what the agent never writes, and `guard()` refuses a config that
would touch it.
"""

import re

from cisco_num import ascii_int

import cisco12_write as wr

# The interfaces the agent never changes: the management path. A switch managed in band (the 3750G is) is
# reachable only through the VLAN its address is on, so a change that removes that VLAN from the trunk that
# carries it takes the agent off the switch.
#
# These names are the ones this switch had on 2026-12-24 (the running config in tests/fixtures/cisco12). They
# are the *fallback* only: the guard in cisco12_guard.py finds the management SVI, the management VLAN, the
# trunks that carry it and the ports with a neighbour behind them by reading the switch. The names here are
# what the guard protects when the switch could not be read at all.
GUARDED_SVIS = ("Vlan10",)
GUARDED_VTY = ("line vty",)
# The ports that carry the management VLAN out of the switch (the trunk to the router, the trunk to the switch
# below). Their native VLAN and their allowed list are the agent's own way back in.
GUARDED_TRUNKS = ("GigabitEthernet1/0/23", "GigabitEthernet1/0/24")
MGMT_VLAN = 10

# The lines the agent refuses to send at all, whatever the controller asks for.
FORBIDDEN = (
    "line vty", "line aux", "line con", "username", "enable secret", "enable password",
    "ip http", "ip ssh", "crypto", "banner", "snmp-server", "aaa", "radius-server",
    "clock ", "ntp ", "boot ", "ip default-gateway", "ip domain-name",
    # The switch is managed in band: the agent never changes an address, or the way it is reached.
    "ip address", "vrf ", "ip vrf",
)


def description(name):
    """A UniFi port name as an IOS description: printable ASCII only and without "?" (typed on a vty it calls
    up IOS's help instead, so the line's echo never arrives and the push stops), runs of spaces collapsed, at
    most 200 characters (IOS's limit). None when nothing is left or the name is UniFi's default ("Port 3")."""
    s = re.sub(r"[^\x20-\x7e]|\?", "", name or "")
    s = re.sub(r" +", " ", s).strip()[:200].rstrip()
    if not s or re.fullmatch(r"(Port|SFP\+?|SFP28) \d+", s):
        return None
    return s


def vlan_lines(native, tagged, dot1q=True):
    """The switchport lines for a port with this native VLAN and tagged set.

    A port with nothing tagged is an access port: the trunk lines are cleared too, so a port that was a trunk
    reads as a plain access port. A trunk on the 3750 needs `switchport trunk encapsulation dot1q` first.
    """
    if not tagged:
        return ["switchport mode access", f"switchport access vlan {native}",
                "no switchport trunk native vlan", "no switchport trunk allowed vlan"]
    allowed = ",".join(str(v) for v in sorted(set(tagged) | {native}))
    lines = ["switchport mode trunk"]
    if dot1q:
        lines.append("switchport trunk encapsulation dot1q")
    lines += ["no switchport access vlan", f"switchport trunk native vlan {native}",
              f"switchport trunk allowed vlan {allowed}"]
    return lines


def stp_lines(mode, priority, any_guard):
    """The global spanning-tree lines.

    IOS 12.2 knows three modes: pvst, rapid-pvst and mst. UniFi's controller offers RSTP, which none of them
    is; rapid-PVST is the closest and is the default here. The priority is a multiple of 4096 up to 61440.
    """
    if mode == "mst":
        lines = ["spanning-tree mode mst"]
        if priority is not None:
            lines += [f"spanning-tree mst 0 priority {priority}", "no spanning-tree vlan 1-4094 priority"]
    else:
        lines = [f"spanning-tree mode {mode}"]
        if priority is not None:
            lines += [f"spanning-tree vlan 1-4094 priority {priority}", "no spanning-tree mst 0 priority"]
    lines.append("errdisable recovery cause bpduguard" if any_guard else "no errdisable recovery cause bpduguard")
    return lines


def port_stp_lines(p, trunk):
    """The spanning-tree lines of one port.

    stp.edge enabled -> portfast (portfast trunk on a trunk); disabled -> no portfast; auto -> portfast on an
    access port only. stp.port_mode disabled -> bpdufilter with portfast, which is what UniFi means by STP off
    on a port. stp.bpdu_guard -> bpduguard enable.
    """
    if p.get("stp.port_mode", "enabled") == "disabled":
        return ["spanning-tree portfast trunk" if trunk else "spanning-tree portfast",
                "spanning-tree bpdufilter enable", "no spanning-tree bpduguard"]
    edge = p.get("stp.edge", "auto")
    lines = ["spanning-tree portfast trunk" if trunk else "spanning-tree portfast"] \
        if edge == "enabled" or (edge == "auto" and not trunk) else ["no spanning-tree portfast"]
    lines.append("no spanning-tree bpdufilter")
    lines.append("spanning-tree bpduguard enable"
                 if p.get("stp.bpdu_guard") == "enabled" else "no spanning-tree bpduguard")
    return lines


def parse(text):
    """The parts of UniFi's system_cfg this backend understands.

    Returns a dict with:
      * "vlans": {VLAN id: {"id": int, "mode": default membership, "index": UniFi vlan index}}, keyed by the
        VLAN id, because that is what the switch and the controller's own port settings talk about;
      * "ports": {UniFi port index: its keys, with "vlan_modes" keyed by the VLAN id}, because the per-port
        membership lines name a network by its index, and the rest of the backend speaks VLAN ids;
      * "by_index": {UniFi vlan index: VLAN id}, so a caller that has an index can find the id;
      * the device-wide settings and the notes that say what was left out.

    The two keys are different on purpose: the controller names a network by its index in
    "switch.vlan.N.port.P.mode" and by its id in "switch.vlan.N.id", and the two are not the same number.
    """
    kv = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            kv[k.strip()] = v.strip()
    notes, by_index = [], {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.(id|mode|status)", k)
        if m:
            by_index.setdefault(int(m.group(1)), {})[m.group(2)] = v
    by_index = {i: d for i, d in by_index.items() if d.get("status", "enabled") == "enabled" and d.get("id")}
    vlans, ids_by_index = {}, {}
    for i, d in by_index.items():
        vid = ascii_int(d["id"], 1, 4094)
        if vid is None:
            notes.append(f"VLAN {d['id']!r}: not a VLAN id (1-4094); left out")
            continue
        if vid in vlans:
            notes.append(f"VLAN {vid}: named twice in the controller's config; the first one is kept")
            continue
        vlans[vid] = {"id": vid, "mode": d.get("mode"), "index": i}
        ids_by_index[i] = vid
    ports = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.port\.(\d+)\.([\w.\-]+)", k)
        if m:
            ports.setdefault(int(m.group(1)), {})[m.group(2)] = v
    # The per-port membership lines are keyed by the UniFi vlan index; they are translated to VLAN ids here,
    # so that everything above this function speaks VLAN ids.
    #
    # The controller says "disabled" for a network a port is not a member of. That is not a membership, so
    # "vlan_modes" holds only the untagged and tagged ones; the "disabled" ones are kept apart, in
    # "vlan_excluded", because they stop the port from falling back to the network's default membership.
    modes = {}
    for k, v in kv.items():
        m = re.fullmatch(r"switch\.vlan\.(\d+)\.port\.(\d+)\.mode", k)
        if m:
            modes.setdefault(int(m.group(2)), {})[int(m.group(1))] = v
    for idx, per_vlan in modes.items():
        port = ports.setdefault(idx, {})
        port["vlan_modes"] = {ids_by_index[i]: m for i, m in per_vlan.items()
                              if i in ids_by_index and m in ("untagged", "tagged")}
        port["vlan_excluded"] = {ids_by_index[i] for i, m in per_vlan.items()
                                 if i in ids_by_index and m not in ("untagged", "tagged")}
    return {"notes": notes, "vlans": vlans, "ports": ports, "by_index": ids_by_index,
            "stp_status": kv.get("switch.stp.status"), "stp_priority": kv.get("switch.stp.priority"),
            "stp_version": kv.get("switch.stp.version")}


def port_vlans(cfg, idx):
    """(native VLAN id or None, sorted tagged VLAN ids) for UniFi port idx.

    A port with no untagged VLAN (UniFi's "native: None") has native None: IOS has no trunk without a native
    VLAN, so the port's VLAN lines stay as they are. A network the port does not carry has the mode
    "disabled", which the controller sends per port: such a network is not a member of the port, and the port
    does not fall back to the network's default membership for it.

    A port the controller says nothing about keeps the VLANs the switch has: nothing is known about it, so
    nothing is changed. So a port that is not in the controller's config at all has no VLANs here, and a port
    that is in it but has no membership line of its own falls back to the default membership of each network
    ("switch.vlan.N.mode"), which is what the controller means when it does not say otherwise.
    """
    p = cfg["ports"].get(idx, {})
    modes = p.get("vlan_modes", {})
    excluded = p.get("vlan_excluded", set())
    if not p:
        return None, []
    native, tagged = None, []
    for vid, d in cfg["vlans"].items():
        if vid in excluded:
            continue   # the controller says the port is not a member of this network
        # The port's own line wins; without one, the network's default membership is what the port carries.
        mode = modes.get(vid, d.get("mode"))
        if mode == "untagged":
            native = vid
        elif mode == "tagged":
            tagged.append(vid)
    pvid = ascii_int(p.get("pvid"), 1, 4094)
    if pvid:
        native = pvid
    return native, sorted(set(tagged) - {native})


def priority(raw, notes):
    """UniFi's bridge priority if IOS can take it (a multiple of 4096 up to 61440), else None."""
    if not raw:
        return None
    n = ascii_int(raw, 0, 61440)
    if n is None or n % 4096:
        notes.append(f"stp priority {raw} not possible on IOS; left as is")
        return None
    return n


def render(cfg, port_names, stp_mode="rapid-pvst", protected=None, dot1q=True, features=None,
           protected_wishes=None):
    """The IOS 12.2 config as blocks: "global" (sent line by line), "stp" (the global spanning-tree lines),
    "monitor" (the SPAN lines), one block per mapped interface and one per aggregation.

    `port_names` are the switch's interface names, UniFi port 1 first. `protected` names the interfaces the
    agent must not touch (the lock-out guard): a block for one of them is not rendered at all, and the port is
    reported in the notes. `features` is the set of features the backend claims: a feature that is not claimed
    is not written at all, and the note says so. Returns (blocks, notes).

    `protected_wishes` is a dict the caller hands in and this fills: the blocks that **would** have been
    rendered for the protected interfaces. They are kept out of `blocks` so they can never be sent, but the
    guard has to see them: a protected port that is not rendered leaves the guard blind to a config that
    shuts the port the AP is behind, and the operator would get a silent "nothing changed" for it. The guard
    (cisco12_guard.py) refuses the whole push when a protected port's block would change its management path,
    so the port is still never changed.
    """
    out, notes = {}, list(cfg.get("notes", []))
    protected = set(protected or ())
    # The blocks for the protected interfaces: they are never sent, but the guard has to see them.
    wishes = protected_wishes if protected_wishes is not None else {}
    claimed = (lambda name: True) if features is None else features.__contains__
    guarded = any(p.get("stp.bpdu_guard") == "enabled" for p in cfg["ports"].values())
    # No "lldp run". LLDP is off on this switch (the capture of "show lldp neighbors detail" answers
    # "% LLDP is not enabled") and the controller's config says nothing about it: turning LLDP on would
    # change what the switch sends on the wire, which is not the agent's to decide. CDP is the neighbour
    # source, and it is on.
    global_lines = []
    for vid in sorted({d["id"] for d in cfg["vlans"].values()}):
        if vid != 1:
            global_lines.append(f"vlan {vid}")
    out["global"] = global_lines
    out["stp"] = stp_lines(stp_mode, priority(cfg.get("stp_priority"), notes), guarded)
    # The aggregations: the members take the channel's VLANs, the channel carries them.
    members, masters = wr.plan_lag(cfg["ports"], port_names, notes)
    # The mirrors: one session per destination port. Mirroring is a port's opmode, not a claimed feature: the
    # controller sends it for a port it marks as a mirror, and the limit (max_mirror_sessions) says how many
    # there may be.
    span = wr.plan_mirror(cfg["ports"], port_names, notes)
    if span:
        out["monitor"] = [l for session in sorted(span) for l in span[session]]
    for idx, ifname in enumerate(port_names, start=1):
        p = cfg["ports"].get(idx, {})
        if ifname in protected:
            # A protected port's block is not rendered: it is never sent. The block is handed to the guard
            # through `protected_wishes`, so the guard can see what the controller wants to do to the port it
            # protects and refuse the push. Skipping it without telling the guard would leave the guard blind
            # and the operator would get a silent "nothing changed" for a config that shuts the port the AP is
            # behind.
            notes.append(f"port {idx} ({ifname}): protected by the lock-out guard; the guard has to see it")
            protected_port = True
        else:
            protected_port = False
        lag = members.get(idx)
        master = cfg["ports"].get(masters[lag], {}) if lag else p
        native, tagged = port_vlans(cfg, masters[lag] if lag else idx)
        lines = []
        desc = description(p.get("name"))
        lines.append(f"description {desc}" if desc else "no description")
        if native is None:
            # IOS has no trunk without a native VLAN; the port's VLAN lines stay as they are. The
            # spanning-tree, speed, storm control and isolation lines below are still written.
            notes.append(f"port {idx}: no untagged VLAN in UniFi (native None); VLANs left as is")
            lines += ["no switchport voice vlan"]
        else:
            lines += vlan_lines(native, tagged, dot1q)
        lines += port_stp_lines(master, bool(tagged))
        if claimed("storm-control"):
            lines += wr.storm_lines(p, idx, notes)
        if claimed("isolation"):
            iso = wr.isolation_line(p)
            if iso:
                lines.append(iso)
        if claimed("port-security"):
            lines += wr.security_lines(p, idx, native, tagged, notes)
        lines += wr.speed_lines(p, idx, ifname, notes)
        if lag:
            # The channel must already exist and match before a member joins it.
            lines.append(wr.channel_group_line(lag))
        elif p.get("opmode", "switch") not in ("switch", "mirror"):
            notes.append(f"port {idx}: opmode {p['opmode']} not translated yet")
        if p.get("status") == "disabled":
            lines.append("shutdown")
        else:
            lines.append("no shutdown")
        if protected_port:
            # The block goes to the guard, not to the push: a protected interface is never written.
            wishes[ifname] = lines
        else:
            out[ifname] = lines
    for lag, master in masters.items():
        # Spanning tree runs on the channel, not on its members, so the channel carries the master's STP lines.
        native, tagged = port_vlans(cfg, master)
        block = wr.channel_block(lag)
        out[block] = (wr.channel_lines(lag, native, tagged, dot1q) if native is not None else []) \
            + port_stp_lines(cfg["ports"].get(master, {}), bool(tagged))
    # The things this platform cannot do, named so a setting the controller sends is never silently ignored.
    wr.unsupported_notes(_unsupported_keys(cfg), notes)
    return out, notes


def _unsupported_keys(cfg):
    """The keys of the controller's config that this platform cannot express."""
    out = []
    ports = cfg.get("ports", {})
    if any(p.get("jumboframe_rx") == "enabled" or p.get("jumbo") == "enabled" for p in ports.values()):
        out.append("jumbo-mtu")
    if cfg.get("stp_version") == "rstp":
        out.append("stp-rstp")
    if any("stormctrl.ucast" in p for p in ports.values()):
        out.append("storm-unicast")
    return out


# --- the lock-out guard ------------------------------------------------------------------------------------------

def guard(blocks, port_names, mgmt_vlan=MGMT_VLAN, protected_svis=GUARDED_SVIS, protected_trunks=GUARDED_TRUNKS):
    """What a push of `blocks` would change on the switch's management path, in words.

    The switch is managed in band: its address is on an SVI, and it is reachable only through the trunk that
    carries that VLAN. A config that removes the management VLAN from that trunk, that changes the trunk's
    native VLAN away from it, or that touches the SVI, takes the agent off the switch and needs a console.

    Returns a list of words; empty means the push does not touch the management path.
    """
    out = []
    for ifname in protected_trunks:
        lines = blocks.get(ifname)
        if not lines:
            continue
        native = None
        allowed = set()
        for line in lines:
            m = re.fullmatch(r"switchport trunk native vlan (\d+)", line)
            if m:
                native = int(m.group(1))
            m = re.fullmatch(r"switchport trunk allowed vlan (\d[\d,\-]*)", line)
            if m:
                allowed = _vlan_set(m.group(1))
        if native is not None and native != mgmt_vlan:
            out.append(f"{ifname}: native VLAN {native} would not carry the management VLAN {mgmt_vlan}")
        if allowed and mgmt_vlan not in allowed:
            out.append(f"{ifname}: the management VLAN {mgmt_vlan} would be taken off the trunk")
    for ifname in protected_svis:
        if ifname in blocks:
            out.append(f"{ifname}: the management interface would be changed")
    for ifname, lines in blocks.items():
        if ifname in protected_trunks or ifname in protected_svis:
            continue
        if any(l.strip().startswith("ip address") for l in lines):
            out.append(f"{ifname}: an address would be changed on a protected path")
    return out


def _vlan_set(text):
    """'1,20-22' -> {1, 20, 21, 22}."""
    out = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        lo, hi = ascii_int(a, 1, 4094), ascii_int(b or a, 1, 4094)
        if lo is None:
            continue
        out.update(range(lo, (hi or lo) + 1))
    return out


def forbidden(blocks):
    """The lines in `blocks` the agent never sends, in words. Empty when there are none.

    A block whose name is one of the forbidden ones (a vty line) is refused whole, and a line that starts with
    one of them inside another block is refused too.
    """
    out = []
    for ifname, lines in blocks.items():
        if any(ifname.startswith(bad) for bad in FORBIDDEN):
            out.append(f"{ifname}: this backend never changes it")
            continue
        for line in lines:
            for bad in FORBIDDEN:
                if line.strip().startswith(bad):
                    out.append(f"{ifname}: {line.strip()!r} is never sent by this backend")
                    break
    return out


# --- the per-change diff, and the undo ----------------------------------------------------------------------------

# The families of lines that can be turned off with a "no" line, and the line that turns them off. A line of a
# family that is wanted again with another value is overwritten by the new line and needs no removal.
_FAMILIES = (
    (re.compile(r"^switchport protected$"), "no switchport protected"),
    (re.compile(r"^switchport port-security maximum \d+$"), "no switchport port-security maximum"),
    (re.compile(r"^switchport port-security violation \w+$"), "no switchport port-security violation"),
    (re.compile(r"^switchport port-security$"), "no switchport port-security"),
    (re.compile(r"^speed \S+$"), "no speed"),
    (re.compile(r"^duplex \S+$"), "no duplex"),
    (re.compile(r"^spanning-tree bpdufilter enable$"), "no spanning-tree bpdufilter"),
    (re.compile(r"^spanning-tree bpduguard enable$"), "no spanning-tree bpduguard"),
)


def undo(old, new):
    """The commands that remove the lines of `old` (what the switch has) that `new` no longer has.

    Only the lines the agent itself writes are undone: a line the switch has that the agent never writes (a
    voice VLAN, an operator's own policy) is left alone.
    """
    old, new = list(old or []), list(new or [])
    wanted = set(new)
    out = []
    for line in old:
        if line in wanted:
            continue
        if line.startswith("switchport port-security mac-address "):
            out.append(f"no {line}")
            continue
        if line.startswith("storm-control "):
            out += wr.storm_undo([line])
            continue
        if line == "spanning-tree portfast" or line == "spanning-tree portfast trunk":
            if not any(l.startswith("spanning-tree portfast") for l in new):
                out.append("no spanning-tree portfast")
            continue
        for rx, neg in _FAMILIES:
            if not rx.match(line):
                continue
            # The same family wanted again with another value: the new line overwrites it, so no removal.
            if any(rx.match(n) for n in new):
                continue
            if neg not in out:
                out.append(neg)
            break
    # The port security lines go in a fixed order: the MACs first, the maximum last. IOS refuses a maximum
    # below the number of MACs it holds, so a maximum that is taken away before its MACs would be refused.
    macs = [l for l in out if l.startswith("no switchport port-security mac-address ")]
    if macs:
        rest = [l for l in out if l not in macs]
        maximum = [l for l in rest if l == "no switchport port-security maximum"]
        out = macs + [l for l in rest if l not in maximum] + maximum
    return out


def diff(blocks, live_blocks):
    """The per-change preview: {block name: [lines that would change]}.

    `blocks` is what the controller's config renders to and `live_blocks` is what the switch's own running
    config says for the same blocks ({interface name: [lines]}, cisco12_parse.running_interfaces). A block that
    is not on the switch yet is a new block; a block that is on it but not wanted any more is a removal.

    The preview is what the dry run shows and what the operator reads before the apply flag is set.
    """
    out = {}
    for name, lines in blocks.items():
        have = live_blocks.get(name)
        if have is None:
            out[name] = list(lines)
            continue
        gone = undo(have, lines)
        changed = [l for l in lines if l not in have]
        if gone or changed:
            out[name] = gone + changed
    return out


def preview(blocks, live_blocks):
    """The lines the push would send, in the order IOS 12.2 needs them, for the operator to read before an
    apply.

    This is what the push sends, not a summary of it: the push writes the whole block of every interface it
    touches (the config is idempotent, so writing the block again is how a line that was changed by hand is
    put back), so the preview shows the same lines. A block that is on the switch and is not in `blocks` any
    more is a removal and is shown as the "no" lines that take it away.
    """
    out = []
    for key in ("global", "stp", "monitor"):
        for line in blocks.get(key, []):
            out.append(line)
    for name, lines in blocks.items():
        if name in ("global", "stp", "monitor"):
            continue
        out.append(f"interface {name}")
        out += [f" {l}" for l in lines]
    # The blocks that are on the switch and are not wanted any more are taken away.
    for name in sorted(live_blocks):
        if name in blocks or name in ("global", "stp", "monitor"):
            continue
        gone = undo(live_blocks[name], [])
        if gone:
            out.append(f"interface {name}")
            out += [f" {l}" for l in gone]
    return out


def verify(blocks, live_blocks):
    """What the switch runs that is not what the push wrote, in words.

    This is the check the push makes after it read the switch back over a new connection: the lines the
    push wrote must be in the switch's running config now. Only the lines the push wrote are looked at -
    the ports the controller says nothing about are the switch's own business, and a difference there is
    not a push that went wrong.

    A "no" line is satisfied by the switch *not* showing the line it turns off: IOS 12.2 writes
    "switchport trunk native vlan 1" when the line is there and says nothing about it when it is not, so
    "no switchport trunk native vlan" is in the running config when the positive line is not.
    """
    out = []
    for name in sorted(blocks):
        lines = blocks[name]
        have = live_blocks.get(name, [])
        if name == "monitor":
            # The SPAN lines are global lines of the running config.
            have = live_blocks.get("global", [])
        if name == "stp":
            # The err-disable recovery is a global line of the running config, not a spanning-tree one.
            have = list(have) + list(live_blocks.get("global", []))
        for line in lines:
            if line in have:
                continue
            if _is_negation(line):
                if _family_present(have, line[3:]):
                    # The switch still shows the line the agent turned off.
                    out.append(f"{name}: {line}")
                continue
            out.append(f"{name}: {line}")
    return out


def _is_negation(line):
    """Whether the line is a "no" line."""
    return line.startswith("no ")


def _family_present(have, line):
    """Whether `have` holds a line of the same family as `line`."""
    for rx, _neg in _FAMILIES:
        if rx.match(line):
            return any(rx.match(l) for l in have)
    # A family the table does not know: the line itself is the family.
    return line in have


def undo_commands(blocks, live_blocks):
    """The commands that take back what the push wrote.

    This is the rollback the agent runs when a push went wrong: the lines the push wrote are taken back in
    one configuration session. It is not `configure replace` (that needs a saved file on the switch's
    filesystem, which this switch has none of) and not a reload (that needs the console).

    `blocks` is what the push wrote and `live_blocks` is what the switch runs now. A line of `blocks` that
    the switch has is turned off again, so the switch runs what it ran before the push. Only the lines that
    have a "no" form are taken back: a line that cannot be turned off (a description, a VLAN) is left, and
    the switch is left with it.
    """
    out = []
    for name in sorted(blocks):
        lines = blocks[name]
        if name in ("global", "stp", "monitor"):
            continue
        have = live_blocks.get(name, [])
        gone = []
        for line in lines:
            if line not in have:
                continue          # the push did not take: nothing to take back
            if line.startswith("switchport port-security mac-address "):
                gone.append(f"no {line}")
                continue
            if line.startswith("storm-control "):
                gone += wr.storm_undo([line])
                continue
            for rx, neg in _FAMILIES:
                if rx.match(line) and neg not in gone:
                    gone.append(neg)
                    break
        if gone:
            out.append(f"interface {name}")
            out += [f" {l}" for l in gone]
    return out
