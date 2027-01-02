"""The SG300 write path: the controller's config in, the switch's own commands out (docs/sg300.md).

This module holds everything the write path needs that is not the switch's own answering: what the
controller's config says in the 300 series' words, what a push would change, what a push must never
change, and how a drift is told from a difference the agent made itself.

  * `translate()` turns a `portcfg.Config` (the controller's config, read by the shared code) into the
    300 series' configuring commands, and says what it would change.
  * `guard_reasons()` says what a push must never do: the management VLAN and its address, the VLAN the
    agent connects through, and the access point's port (its native VLAN, its tagged set, its admin state
    and its PoE).
  * `drift()` compares what the switch runs with what the agent last applied, so a hand-made change is
    reported instead of being pushed over.

Every command the write path sends is built by `sg300_cli.py`, where the syntax lives. The proof status of
each command is read from `tests/fixtures/sg300/syntax.json`: EMULATED (the emulator answers it, from the
recording of a real SG300-10PP on firmware 1.4.11.4) or ASSUMED-SYNTAX (the syntax is from Cisco's own
CLI guide for the 300 series and has NOT been confirmed on this firmware).

Nothing here talks to a switch: the backend (agent/sg300.py) does that.
"""

import json
import os
import re
from typing import NamedTuple, Optional

import portcfg
import sg300_cli

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "..", "tests", "fixtures", "sg300")
SYNTAX_FILE = os.path.join(FIXTURES, "syntax.json")

EMULATED = "EMULATED"
ASSUMED = "ASSUMED-SYNTAX"
PROVEN = "PROVEN-IN-LAB"


def _load_syntax(path=SYNTAX_FILE):
    """The proof status of every command, from the fixture. A missing file means everything is assumed."""
    try:
        with open(path) as fh:
            return json.load(fh)["commands"]
    except (OSError, ValueError, KeyError):
        return {}


SYNTAX = _load_syntax()


def syntax_key(command):
    """The fixture's name of a command: a single number becomes "N", a list becomes "A,B", and the port
    names become the long form the fixture uses."""
    key = command
    # The switch's own names for its ports: "gi2" is "gigabitethernet 2" in the commands that take a port.
    key = re.sub(r"\bgi(\d+)\b", r"gigabitethernet \1", key)
    # A list of numbers ("20,30" or "20-40") is one word; a single number is another.
    key = re.sub(r"\b\d+(?:[,-]\d+)+\b", "A,B", key)
    key = re.sub(r"\b\d+\b", "N", key)
    return key


def status(command):
    """The proof status of a command the write path sends: EMULATED, ASSUMED-SYNTAX or PROVEN-IN-LAB.

    A command that is not in the fixture is ASSUMED-SYNTAX: the agent does not send a command it cannot
    name, so an unknown command is treated as unproven.
    """
    return SYNTAX.get(syntax_key(command), ASSUMED)


# --- what the switch runs now, and what it would run -----------------------------------------------

class Change(NamedTuple):
    """One thing a push would change: where it is, what it is now, and what it would be."""
    where: str                # "port 3" or "VLAN 30" or "switch"
    field: str                # the field it is about
    now: object               # what the switch runs now
    wanted: object            # what it would run
    commands: tuple = ()      # the commands that make it so

    def words(self):
        """The difference in words, for the log and for the diff preview."""
        return f"{self.where}: {self.field} {self.now!r}, wanted {self.wanted!r}"


class Plan(NamedTuple):
    """What a push would do: the changes, and the commands that make them."""
    changes: tuple            # [Change]
    commands: tuple           # the commands, in the order they are sent

    def __bool__(self):
        return bool(self.changes)

    def preview(self):
        """The diff preview: one line per change, then the commands, as the operator sees them."""
        if not self.changes:
            return ["nothing to change"]
        out = [f"{c.where}: {c.field} {c.now!r} -> {c.wanted!r}" for c in self.changes]
        out += [""] + list(self.commands)
        return out

    def summary(self):
        """One line: how many changes, and where."""
        if not self.changes:
            return "nothing to change"
        where = sorted({c.where for c in self.changes})
        return f"{len(self.changes)} change(s) on {', '.join(where)}"


def _vlan_text(vids):
    """A set of VLAN numbers as the switch writes them: "20,30-40"."""
    return sg300_cli._vlan_text(sorted(vids))


def _set_text(vids):
    """A set of VLAN numbers in words: "20,30-40" or "none"."""
    return _vlan_text(vids) if vids else "none"


# --- the port's own state, as the controller wants it ---------------------------------------------

class PortWant(NamedTuple):
    """What one port is to be: the fields the 300 series can actually be told."""
    mode: str                 # "access", "trunk" or "general"
    native: Optional[int]     # the untagged VLAN (the PVID)
    tagged: frozenset          # the VLANs it sends tagged
    untagged: frozenset        # the VLANs it sends untagged (a general port)
    name: Optional[str]       # the description
    shutdown: bool            # the port is to be administratively down
    edge: str = "auto"        # "enabled", "disabled" or "auto" (the port's spanning-tree edge)
    guard: bool = False       # BPDU guard
    stp: bool = True          # the port takes part in spanning tree
    lag: Optional[int] = None  # the port-channel it is in
    protected: bool = False   # port isolation (a protected port)
    storm: tuple = ()         # ((kind, level), ...) storm control
    speed: Optional[int] = None    # the forced speed, in Mbit/s
    duplex: Optional[bool] = None  # the forced duplex (True is full)
    poe: Optional[bool] = None     # the port may supply power
    poe_priority: Optional[str] = None   # "critical", "high" or "low"
    poe_limit: Optional[int] = None       # the port's power limit, in mW


def port_want(want, mode=None, current_tagged=frozenset()):
    """What one port is to be, in the 300 series' own terms.

    The controller's `portcfg.Port` says which VLANs the port is tagged in and which one is untagged. That
    is the 300 series' trunk: an untagged VLAN (the native VLAN) and tagged VLANs. A port that carries no
    tagged VLAN is an access port: it carries one VLAN, untagged.

    A general port (the 300 series' full 802.1q port) carries VLANs tagged and VLANs untagged, and its PVID
    is the VLAN that untagged frames belong to. Two things make a port general:

      * the switch already has it general (`show interfaces switchport` says "Port Mode: General"): it is kept
        general and not turned back into a trunk on the way;
      * a VLAN the port carries tagged is to be carried untagged instead. A trunk port cannot carry a VLAN
        both ways, so that is a general port the switch has to be told about.

    The controller's model has only one untagged VLAN, so the second case is the only way to reach one: the
    VLAN that moves from tagged to untagged is the untagged VLAN, and the PVID is that VLAN.

    `mode` is the switch's own mode of the port today. `current_tagged` is the VLANs it carries tagged today.
    """
    tagged = set(want.tagged or ())
    native = want.native
    untagged = set()
    if native is not None and native not in tagged:
        untagged.add(native)
    # A VLAN that is to be untagged but is carried tagged today: the port has to become a general port.
    moved = {vid for vid in untagged if vid in set(current_tagged or ())}
    if mode == "general":
        shape = "general"
    elif moved and tagged:
        # The VLAN that moves is untagged and the port still carries VLANs tagged: the port carries VLANs both
        # ways, which is a general port. A port that carries one VLAN and nothing else is an access port.
        shape = "general"
        tagged -= moved
        untagged |= moved
    elif not tagged:
        shape = "access"
    else:
        shape = "trunk"
    return PortWant(mode=shape, native=native, tagged=frozenset(tagged), untagged=frozenset(untagged),
                     name=want.name, shutdown=not want.enabled, edge=want.edge, guard=want.guard,
                     stp=want.stp, lag=want.lag)


# --- the translator --------------------------------------------------------------------------------

def translate(want, live, running, modes, extra=None):
    """What the switch would have to be told to run `want`, and what that would change.

    `want` is the controller's config as a `portcfg.Config`, `live` is what the switch runs now (the same
    shape, read back from the switch), `running` is the switch's own running config (a
    `sg300_cli.RunningConfig`), and `modes` is the switch's own mode of each port.

    `extra` is the controller's per-port settings the `portcfg.Port` does not carry: the port's speed,
    duplex, storm control, port isolation, PoE mode and PoE limit, each a dict {port: value}. They are
    there because the shared `portcfg.Port` has no field for them; they are read from the controller's
    `system_cfg` by the backend.

    The returned `Plan` holds the changes and the commands. Nothing is sent: the backend shows the plan
    first and sends it only when the operator asked for it.
    """
    changes, commands = [], []
    have_vlans = set(running.vlans) if running else set()

    # The VLANs the controller wants and the switch does not have. `want.vlans` is None when the controller's
    # config names no VLAN at all: the switch's VLANs are then left alone, and none is made.
    if want.vlans:
        for vid in sorted(set(want.vlans) - have_vlans):
            cmds = sg300_cli.config_vlan(vid)
            changes.append(Change(f"VLAN {vid}", "vlan", None, vid, tuple(cmds)))
            commands += cmds

    # The VLANs the switch has and the controller does not want: they are proposed for deletion. A VLAN that
    # is still in use by a port is the switch's business, and deleting one that carries the management address
    # would lock the agent out. The guard refuses the ones that must stay, and the switch itself refuses VLAN 1.
    #
    # An empty `want.vlans` means the controller says nothing about VLANs at all (the shared code leaves
    # it empty when the controller's config names none), and nothing is deleted then either.
    if want.vlans:
        for vid in sorted(have_vlans - set(want.vlans)):
            changes.append(Change(f"VLAN {vid}", "vlan", vid, "deleted",
                                   tuple(sg300_cli.config_vlan_delete(vid))))

    for number in sorted(want.ports):
        settings = want.ports[number]
        have = live.ports.get(number)
        if have is None:
            changes.append(Change(f"port {number}", "port", None, "not found on the switch"))
            continue
        mode = modes.get(number, "trunk")
        entry = running.ports.get(number) if running else None
        current_tagged = set((entry or {}).get("tagged") or ())
        pw = port_want(settings, mode, current_tagged)
        more = (extra or {}).get(number, {})
        cmds, port_changes = _port_commands(number, pw, have, entry, mode, more)
        changes += port_changes
        commands += cmds
    return Plan(tuple(changes), tuple(commands))

def _storm_differs(now, wanted):
    """Whether a port's storm control is not what it is to be: the kinds and the rate of the port (one rate for
    the port, so the stricter of the wanted rates). None is a setting the switch did not say, and differs."""
    if now is None:
        return True
    if not wanted or not now:
        return bool(wanted) != bool(now)
    return ({k for k, _ in now} != {k for k, _ in wanted}
            or min(r for _, r in now) != min(r for _, r in wanted))



def _port_commands(number, pw, have, entry, mode, more):
    """The commands that put one port the way it is to be, and the changes they make."""
    changes, commands = [], []
    where = f"port {number}"
    name = sg300_cli.port_name(number)
    current = entry or {}
    # The untagged VLAN of the port as the switch runs it now. The running config writes
    # `switchport trunk native vlan N` only when N is not the default, so the config says nothing about the
    # native VLAN of a port that carries VLAN 1 untagged. The live port is the switch's own state in the shared
    # shape, and it carries the native VLAN the `show vlan` table gave.
    native_now = have.native if have is not None else current.get("native")

    # The mode, and the VLANs that go with it.
    mode_changed = pw.mode != mode
    if mode_changed:
        changes.append(Change(where, "mode", mode, pw.mode))
    if pw.mode == "access":
        settings = {"native": pw.native, "name": pw.name, "shutdown": pw.shutdown}
        cmds = sg300_cli.config_access_port(name, settings)
        if pw.native is not None and native_now != pw.native:
            changes.append(Change(where, "native", native_now, pw.native))
    elif pw.mode == "general":
        settings = {"native": pw.native, "tagged": pw.tagged, "untagged": pw.untagged,
                    "name": pw.name, "shutdown": pw.shutdown}
        cmds = sg300_cli.config_general_port(name, settings)
        if pw.native is not None and native_now != pw.native:
            changes.append(Change(where, "native", native_now, pw.native))
    else:
        settings = {"mode": "trunk", "native": pw.native, "tagged": pw.tagged, "untagged": set(),
                    "name": pw.name, "shutdown": pw.shutdown,
                    "current": set(current.get("tagged") or ()) | set(current.get("untagged") or ())}
        cmds = sg300_cli.config_port(name, settings)
        if pw.native is not None and native_now != pw.native:
            changes.append(Change(where, "native", native_now, pw.native))
    if set(current.get("tagged") or ()) != set(pw.tagged):
        changes.append(Change(where, "tagged", _set_text(current.get("tagged") or ()),
                              _set_text(pw.tagged)))
    if (current.get("name") or None) != (pw.name or None):
        changes.append(Change(where, "name", current.get("name"), pw.name))
    if bool(current.get("shutdown", False)) != bool(pw.shutdown):
        changes.append(Change(where, "shutdown", bool(current.get("shutdown", False)), bool(pw.shutdown)))

    # The port's own settings that the shared port shape does not carry, and the ones it does that this switch says in
    # its own words. Each is sent only when it differs from what the switch runs: a command that is not needed is a
    # command the switch could refuse, and a refusal stops the whole push.
    want_speed, want_duplex, want_neg = more.get("speed"), more.get("duplex"), more.get("autoneg")
    link_changes = []
    if want_speed is not None and current.get("speed") != want_speed:
        link_changes.append(Change(where, "speed", current.get("speed"), want_speed))
    if want_duplex is not None and current.get("duplex") != want_duplex:
        link_changes.append(Change(where, "duplex", current.get("duplex"), want_duplex))
    if want_neg is not None and current.get("autoneg") != want_neg:
        link_changes.append(Change(where, "autoneg", current.get("autoneg"), want_neg))
    if link_changes:
        cmds = cmds[:-1] + sg300_cli.config_link(want_speed, want_duplex, want_neg) + cmds[-1:]
        changes += link_changes
    if more.get("storm") is not None and _storm_differs(current.get("storm"), more["storm"]):
        cmds = cmds[:-1] + sg300_cli.config_storm_control(more["storm"]) + cmds[-1:]
        changes.append(Change(where, "storm", current.get("storm"), more["storm"]))
    if more.get("protected") is not None:
        cmds = cmds[:-1] + sg300_cli.config_protected(more["protected"]) + cmds[-1:]
        if bool(current.get("protected", False)) != bool(more["protected"]):
            changes.append(Change(where, "protected", bool(current.get("protected", False)),
                                  bool(more["protected"])))
    if more.get("poe") is not None:
        cmds = cmds[:-1] + sg300_cli.config_poe(number, enabled=more["poe"]) + cmds[-1:]
        # The running config writes `power inline auto` only when it is not the default, so the config says
        # nothing about the PoE of a port that supplies power: the state comes from `show power inline`. When
        # that is not known either, the change is recorded anyway, so that the guard can refuse it.
        if current.get("poe") is None or bool(current["poe"]) != bool(more["poe"]):
            changes.append(Change(where, "poe", current.get("poe"), more["poe"]))
    if pw.lag != current.get("lag"):
        cmds = cmds[:-1] + sg300_cli.config_lag(pw.lag) + cmds[-1:]
        changes.append(Change(where, "lag", current.get("lag"), pw.lag))
    elif pw.lag is None and current.get("lag") is not None:
        # The switch keeps a port in its channel until the channel is taken off it, so a port that is to leave
        # its channel is told so even when the change is not one the config names.
        cmds = cmds[:-1] + sg300_cli.config_lag(None) + cmds[-1:]
        changes.append(Change(where, "lag", current.get("lag"), None))
    elif pw.lag is None and mode_changed:
        # A port the agent is already changing is told its channel membership, so a channel the switch has and
        # the config does not mention is taken off it: a port in a channel the controller knows nothing about
        # is a port whose traffic goes somewhere else than the controller thinks.
        cmds = cmds[:-1] + sg300_cli.config_lag(None) + cmds[-1:]
    stp_changes = []
    if have is not None:
        if have.edge != pw.edge:
            stp_changes.append(Change(where, "edge", have.edge, pw.edge))
        if bool(have.guard) != bool(pw.guard):
            stp_changes.append(Change(where, "guard", bool(have.guard), bool(pw.guard)))
        if bool(have.stp) != bool(pw.stp):
            stp_changes.append(Change(where, "stp", bool(have.stp), bool(pw.stp)))
    if stp_changes:
        back = ["no spanning-tree disable"] if pw.stp and have is not None and not have.stp else []
        cmds = cmds[:-1] + back + sg300_cli.config_stp_port(pw.edge, pw.guard, pw.stp) + cmds[-1:]
        changes += stp_changes
    return cmds, changes


# --- the guard -------------------------------------------------------------------------------------

class Guard(NamedTuple):
    """What a push must never do, and how the agent knows what must not be touched."""
    management_vlans: frozenset     # the VLANs the switch's own address is on
    agent_vlans: frozenset          # the VLANs the agent connects through
    ap_ports: frozenset             # the ports the access point is on
    uplink_ports: frozenset         # the ports the switch above is on
    management_addresses: tuple = ()   # the addresses the agent reaches the switch on
    kept_vlans: frozenset = frozenset()  # the VLANs the access point's and the uplink's ports carry
    blind: str = ""                 # why the guard cannot tell which ports are the AP's and the uplink's, else ""
    write_ports: Optional[frozenset] = None   # the only ports a push may change (SG300_WRITE_PORTS); None: any

    def __bool__(self):
        return bool(self.management_vlans or self.agent_vlans or self.ap_ports or self.uplink_ports)


def guard_from(running, lldp_ports=(), uplink_ports=(), blind=""):
    """The guard of this switch, from its own configuration and what it says about its neighbours.

    The management VLAN is the VLAN the switch's own address is on: it is read from the running config
    (`interface vlan N` with an `ip address` line), not from a setting.

    The access point's port is the port whose LLDP neighbour says it is a wireless access point: the 300
    series prints the neighbour's capabilities in `show lldp neighbors`, and "W" is the WLAN Access Point
    capability. So the port is found from the switch's own answer, not written down.

    The uplink's port is the port whose LLDP neighbour is a switch, or the one the operator names.
    """
    management = frozenset(vid for vid, _ in running.management)
    ap = frozenset(lldp_ports)
    uplink = frozenset(uplink_ports)
    # The VLANs the two protected kinds of port carry: deleting one of them cuts the Wi-Fi or the management
    # path as surely as changing the port does.
    kept = set()
    for number in ap | uplink:
        entry = (running.ports.get(number) if running else None) or {}
        kept |= set(entry.get("tagged") or ()) | set(entry.get("untagged") or ())
        if entry.get("native") is not None:
            kept.add(entry["native"])
    return Guard(management_vlans=management, agent_vlans=management,
                 ap_ports=ap, uplink_ports=uplink,
                 management_addresses=tuple(addr for _, addr in running.management),
                 kept_vlans=frozenset(kept), blind=blind)


# The changes that can cut a port, or the network behind it, off. A guard that cannot tell which ports
# are the access point's and the uplink's refuses every one of them.
RISKY = frozenset({"native", "tagged", "mode", "shutdown", "poe", "lag", "speed", "duplex", "protected"})


def write_ports_reasons(allowed, changes):
    """The changes that are outside the ports the operator allows (SG300_WRITE_PORTS), in words.

    A plan that touches any other port is refused whole, not trimmed: a plan the controller made for the whole
    switch is not the plan of the allowed ports. A VLAN may be created, because a port that is allowed needs it
    to exist; one is never deleted, and no change that is not a port's or a VLAN's is let through.
    """
    listed = ", ".join(str(n) for n in sorted(allowed)) or "none"
    out = []
    for change in changes:
        where = change.where
        if where.startswith("port "):
            number = int(where.split()[1])
            if number not in allowed:
                out.append(f"{where}: {change.field} would change, but only port(s) {listed} may "
                           f"(SG300_WRITE_PORTS)")
        elif where.startswith("VLAN "):
            if change.wanted == "deleted":
                out.append(f"{where} would be deleted, and SG300_WRITE_PORTS (port(s) {listed}) lets no VLAN go")
        else:
            out.append(f"{where}: {change.field} would change, and SG300_WRITE_PORTS (port(s) {listed}) lets only "
                       f"those ports and new VLANs change")
    return out


def guard_reasons(guard, changes):
    """What a push of these changes would do that it must not do, in words. Empty when it may go.

    The rules, each one a way of cutting the network off:

      * the VLAN the switch's own address is on is never deleted;
      * the VLAN the agent connects through is never deleted;
      * a VLAN the access point's or the uplink's port carries is never deleted;
      * the access point's port keeps its native VLAN, its tagged set and its mode, is never disabled, never
        loses its PoE, and keeps its link settings and its channel: the access point is powered from that
        port, and a wrong native VLAN there takes the Wi-Fi down;
      * the uplink's port (the switch above: the management path runs over it) keeps its native VLAN, its
        tagged set, its mode and its channel, and is never disabled;
      * when the guard cannot tell which ports those are (`guard.blind`: no neighbour could be read, and the
        operator named none), every change that could cut a port off is refused.
    """
    out = []
    if guard.write_ports is not None:
        out += write_ports_reasons(guard.write_ports, changes)
    management = guard.management_vlans
    agent = guard.agent_vlans
    if guard.blind:
        for change in changes:
            risky = (change.field == "vlan" and change.wanted == "deleted") or \
                    (change.where.startswith("port ") and change.field in RISKY)
            if risky:
                out.append(f"{change.where}: {change.field} would change, but {guard.blind}")
    for change in changes:
        where, field = change.where, change.field
        if field == "vlan" and change.wanted == "deleted":
            vid = change.now
            if vid in management:
                out.append(f"VLAN {vid} carries the switch's own address "
                           f"({', '.join(guard.management_addresses)}) and would be deleted")
            elif vid in agent:
                out.append(f"VLAN {vid} is the VLAN the agent connects through and would be deleted")
            elif vid in guard.kept_vlans:
                out.append(f"VLAN {vid} is carried by the access point's or the uplink's port and would be deleted")
        if not where.startswith("port "):
            continue
        number = int(where.split()[1])
        if number in guard.ap_ports:
            ap = f"port {number} is the access point's port and its"
            if field == "native":
                out.append(f"{ap} untagged VLAN would change ({change.now} -> {change.wanted})")
            elif field == "tagged":
                out.append(f"{ap} tagged VLANs would change ({change.now} -> {change.wanted})")
            elif field == "mode":
                out.append(f"{ap} mode would change ({change.now} -> {change.wanted})")
            elif field == "shutdown" and change.wanted:
                out.append(f"port {number} is the access point's port and would be disabled")
            elif field == "poe" and change.wanted is False:
                out.append(f"port {number} is the access point's port and its PoE would be turned off")
            elif field in ("speed", "duplex", "lag", "protected"):
                out.append(f"{ap} {field} would change ({change.now} -> {change.wanted})")
        if number in guard.uplink_ports:
            up = f"port {number} is the uplink to the switch above and its"
            if field == "native":
                out.append(f"{up} untagged VLAN would change ({change.now} -> {change.wanted}): "
                           f"the management path runs over it")
            elif field in ("tagged", "mode", "lag"):
                out.append(f"{up} {field} would change ({change.now} -> {change.wanted}): "
                           f"the management path runs over it")
            elif field == "shutdown" and change.wanted:
                out.append(f"port {number} is the uplink to the switch above and would be disabled")
    return out


# --- the drift -------------------------------------------------------------------------------------

class Drift(NamedTuple):
    """A change made by hand: what the switch runs that the agent did not put there."""
    where: str
    field: str
    now: object
    wanted: object

    def words(self):
        return f"{self.where}: {self.field} {self.now!r}, wanted {self.wanted!r}"


def drift(live, applied):
    """What the switch runs that the agent's last applied state does not say, and the other way round.

    `live` is the switch's own config (a `portcfg.Config`), `applied` is what the agent last applied (the
    same shape, saved in the state directory). A difference is drift when it is on a field the agent wrote:
    the switch was changed by hand since the last push.

    A field the agent never wrote is not drift: the switch may have settings of its own that the controller
    knows nothing about, and the agent does not touch them.
    """
    out = []
    for number, have in sorted(live.ports.items()):
        was = applied.ports.get(number)
        if was is None:
            continue
        for field in ("enabled", "name", "native", "tagged"):
            a, b = getattr(have, field), getattr(was, field)
            if a != b:
                out.append(Drift(f"port {number}", field, a, b))
    return out


def applied_state(live, changes):
    """The state the agent would have after these changes: `live` with the changes put in.

    This is what is written to the state directory after a confirmed push, and what the next drift check
    compares the switch against.
    """
    ports = dict(live.ports)
    for change in changes:
        if not change.where.startswith("port "):
            continue
        number = int(change.where.split()[1])
        port = ports.get(number)
        if port is None:
            continue
        fields = {}
        if change.field == "shutdown":
            fields["enabled"] = not change.wanted
        elif change.field == "name":
            fields["name"] = change.wanted
        elif change.field == "native":
            fields["native"] = change.wanted
        elif change.field == "tagged":
            fields["tagged"] = frozenset(change.wanted or ())
        if fields:
            ports[number] = port._replace(**fields)
    return live._replace(ports=ports)
