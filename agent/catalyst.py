"""Lets UniFi change a Catalyst with classic IOS (2960, 3560, 3750 and their X, S and C models) over SNMPv2c: the snmp backend
with a write side (docs/catalyst-snmp.md).

Changes VLANs per port (access or trunk), port on or off and port names, and with SNMP_POE=1 also PoE on or off and power
cycles. Switched on with CATALYST_CONTROL=1. It then only logs what it would change (dry run) until CATALYST_APPLY=1 as well.

It never makes or deletes a VLAN, and leaves ports in a link aggregation alone. Tables: CISCO-VTP-MIB (trunks),
CISCO-VLAN-MEMBERSHIP-MIB (access ports), CISCO-PAGP-MIB (which ports are aggregated), CISCO-POWER-ETHERNET-EXT-MIB (PoE), CISCO-CONFIG-COPY-MIB (saving).
"""

import json
import logging
import os
import random
import re
import time
from typing import NamedTuple, Optional

import backend
import polled
import portcfg
import snmp
from gs348t import ADMIN, ALIAS, DESCR, OBJECT, GS348TBackend, Writer, integer, octets
from snmp import ACCESS_VLAN, CISCO_PSE, GROUP, LAG_OF, TRUNK, TRUNK_VLANS, VOICE_VLAN, SnmpBackend, SnmpError

log = logging.getLogger("dragoman.snmp")

ENCAPSULATION, NATIVE, MODE, STATUS = (f"{TRUNK}.{n}" for n in (3, 5, 13, 14))
DOT1Q, ON, OFF, NO_NEGOTIATION = 4, 1, 2, 5     # vlanTrunkPortEncapsulationType, then vlanTrunkPortDynamicState
NO_VOICE = 4096
COPY = "1.3.6.1.4.1.9.9.96.1.1.1.1"             # ccCopyEntry: .3 source, .4 destination, .10 state, .14 row status
COPY_STATES = {1: "still waiting", 2: "still saving", 3: "", 4: "the switch reports that it failed"}
FAMILY = re.compile(r"\bC(2960|3560|3750)\w* Software", re.I)
POWER = f"{CISCO_PSE}.1"                         # cpeExtPsePortEnable
POE_AUTO, POE_NEVER = 1, 4                      # its values; 2 (static) and 3 (limit) are set by hand, and give power too
CYCLE = 5               # seconds without power
ACCESS_TRIES = 4        # a second apart: a port that stops being a trunk gets its access VLAN's row a moment later


def stranger(descr, oid):
    """Why the switch with this sysDescr and sysObjectID must not be written to; "" for a Catalyst this was written for."""
    if oid.startswith("1.3.6.1.4.1.9.") and FAMILY.search(descr) and not re.search(r"IOS[- ]XE", descr, re.I):
        return ""
    return (f"the switch does not say that it is a Catalyst 2960, 3560 or 3750 with classic IOS, but {descr[:80]!r} (sysDescr), "
            f"{oid or 'nothing'} (sysObjectID)")


class State(NamedTuple):
    """One port as the switch has it, in the values of its tables."""
    on: bool
    alias: bytes
    mode: Optional[int]
    encapsulation: Optional[int]
    native: Optional[int]
    allowed: tuple              # the four bitmaps, each at full length
    access: Optional[int]       # None for a trunk: the table has no row for it
    voice: Optional[int]
    poe: Optional[int] = None   # POWER; None: no PoE, or not shown


class Raw:
    """What the switch runs, as read: {UniFi port: State}. `pse` is {UniFi port: index in the PoE tables}."""

    def __init__(self, walk, ports, pse=None):
        self.index = dict(enumerate(ports, 1))
        admin, alias, mode, status, kind, native, access, voice, group, lacp = map(
            walk, (ADMIN, ALIAS, MODE, STATUS, ENCAPSULATION, NATIVE, ACCESS_VLAN, VOICE_VLAN, GROUP, LAG_OF))
        columns = [walk(f"{TRUNK}.{n}") for n in TRUNK_VLANS]
        if any(i not in admin for i in ports):
            raise SnmpError("a port is missing from a table")
        power, self.pse = walk(POWER) if pse else {}, pse or {}
        self.ports = {n: State(admin[i] == 1, alias.get(i) or b"", mode.get(i), kind.get(i), native.get(i),
                               tuple((c.get(i) or b"").ljust(128, b"\0") for c in columns), access.get(i), voice.get(i),
                               power.get(self.pse.get(n)))
                      for n, i in self.index.items()}
        self.trunk = {n: status.get(i) == 1 or mode.get(i) in (ON, NO_NEGOTIATION) for n, i in self.index.items()}
        self.lag = sorted(n for n, i in self.index.items() if any(t.get(i, 0) not in (0, int(i)) for t in (group, lacp)))

    def same(self, other):
        return self.ports == other.ports


def bitmaps(vlans):
    out = [bytearray(128) for _ in TRUNK_VLANS]
    for v in vlans:
        out[v // 1024][v % 1024 // 8] |= 0x80 >> v % 8
    return tuple(map(bytes, out))


def target(p, have, trunk, vlans, power=POE_AUTO):
    """(State, whether it is a trunk) for the Port `p` on a port that is `have` now. `vlans` are those the switch has, `power` is
    the way it gave power before it was switched off."""
    to = have._replace(on=p.enabled)
    if have.poe is not None and p.poe is not None and p.poe != (have.poe != POE_NEVER):
        to = to._replace(poe=power if p.poe else POE_NEVER)
    if portcfg.clean_name(snmp.label(have.alias)) != p.name:
        to = to._replace(alias=(p.name or "").encode())
    voice = have.voice if have.voice in range(1, 4095) else None
    if not p.tagged or not trunk and p.tagged == {voice}:     # an access port, with its voice VLAN or without
        return to._replace(mode=OFF if trunk else have.mode, access=p.native,
                           voice=have.voice if p.tagged or voice is None else NO_VOICE), False
    # a trunk keeps what it allows of VLANs the switch does not have, so its default stays "all but these"
    now = snmp.allowed_on(have.allowed)
    allowed = (vlans if p.tagged == portcfg.ALL else p.tagged | {p.native}) | (now - vlans if trunk else set())
    if allowed != now:
        to = to._replace(allowed=bitmaps(allowed))
    return to._replace(mode=have.mode if trunk else ON, native=p.native, access=None,
                       encapsulation=have.encapsulation and DOT1Q), True


def steps(n, i, have, to, trunk, pse=None):
    """[(words, variables)] that take port `n`, interface `i` and PoE port `pse`, from `have` to `to`. A new trunk gets its VLANs
    before it is one."""
    def change(field, oid, value, words):
        return [(f"port {n}: {words}", [(f"{oid}.{i}", value)])] if getattr(have, field) != getattr(to, field) else []
    lists = change("encapsulation", ENCAPSULATION, integer(to.encapsulation or DOT1Q), "802.1Q trunks")
    for part, (column, a, b) in enumerate(zip(TRUNK_VLANS, have.allowed, to.allowed), 1):
        if a != b:
            lists.append((f"port {n}: VLANs of the trunk, part {part} of 4: {portcfg.ranges(snmp.allowed_on(to.allowed)) or 'none'}",
                          [(f"{TRUNK}.{column}.{i}", octets(b))]))
    lists += change("native", NATIVE, integer(to.native or 1), f"untagged VLAN of the trunk {to.native}")
    mode = change("mode", MODE, integer(to.mode or OFF), "a trunk" if trunk else "an access port")
    if trunk:
        ops = lists + mode
    else:
        ops = mode + (change("access", ACCESS_VLAN, integer(to.access), f"untagged VLAN {to.access}") if to.access else [])
        ops += (change("voice", VOICE_VLAN, integer(to.voice), "no voice VLAN" if to.voice == NO_VOICE else f"voice VLAN {to.voice}")
                if to.voice is not None else []) + lists
    return ops + change("alias", ALIAS, octets(to.alias), f"name {to.alias.decode('ascii', 'replace')!r}") + \
        change("on", ADMIN, integer(1 if to.on else 2), "on" if to.on else "off") + \
        ([(f"port {n}: PoE {'off' if to.poe == POE_NEVER else 'on'}", [(f"{POWER}.{pse}", integer(to.poe))])]
         if pse and None not in (have.poe, to.poe) and have.poe != to.poe else [])


def refusals(want, live, raw, uplink, up, protect, most):
    """Why `want` must not be sent, in words; empty when it may be. `up` are the ports with a link."""
    if uplink not in want.ports:
        return ["SNMP_UPLINK does not name the uplink port"]
    if no := portcfg.no_link(uplink, up, "SNMP_UPLINK"):
        return no
    out, w, have = [], want.ports[uplink], live.ports[uplink]
    if not w.enabled:
        out.append(f"port {uplink} is the uplink and would be turned off")
    if w.native != have.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
    if uplink not in raw.lag and not raw.trunk[uplink] and w.tagged != have.tagged:
        out.append(f"port {uplink} is the uplink and an access port on the switch, and would become a trunk: set it to no tagged VLANs "
                   "in UniFi, or make it a trunk on the switch yourself")
    out += portcfg.powerless(want, live, uplink)
    out += portcfg.protected(want, live, protect, "CATALYST_PROTECT")
    changed = {n: (p, live.ports[n]) for n, p in want.ports.items() if p != live.ports[n]}
    if bare := [n for n, (p, _) in changed.items() if p.native is None]:
        out.append(f"ports {bare}: a port without an untagged VLAN is not supported")
    if gone := sorted({p.native for p, _ in changed.values() if p.native} - live.vlans):
        out.append(f"VLANs {gone} do not exist on the switch: make them there first")
    cut = [n for n, (p, h) in changed.items() if (p.native, p.enabled, bool(p.tagged), p.poe) != (h.native, h.enabled, bool(h.tagged), h.poe)]
    if len(cut) > most:
        out.append(f"{len(cut)} ports would change their untagged VLAN, become a trunk or stop being one, or they or their PoE go on or off "
                   f"at once; the limit is {most} (CATALYST_MAX_PORTS)")
    return out


class CatalystBackend(GS348TBackend):
    """The GS348T's way of changing a switch (read back every change, put the old settings back when it did not take) with
    IOS's tables."""

    def __init__(self, state_dir, mac=None):
        SnmpBackend.__init__(self, state_dir, mac, os.environ.get("CATALYST_APPLY", "0") == "1")
        self.protect = portcfg.port_numbers(os.environ.get("CATALYST_PROTECT", ""))
        self.most = int(os.environ.get("CATALYST_MAX_PORTS", "8"))
        self.saving = os.environ.get("CATALYST_SAVE", "0") == "1"
        community = os.environ.get("CATALYST_WRITE_COMMUNITY", "")
        if self.apply_enabled and (not community or community == "CHANGE_ME"):
            raise ValueError("CATALYST_APPLY=1 needs CATALYST_WRITE_COMMUNITY")
        if not self.uplink:
            raise ValueError("CATALYST_CONTROL=1 needs SNMP_UPLINK, the port toward the gateway")
        self.writer = Writer(self.host, self.client.address[1], community) if self.apply_enabled else None
        self._raw, self._save_t, self._stranger = None, 0, "the switch has not said what it is"
        self._want = self._live = None
        self.saved = os.path.join(state_dir, "catalyst-saved")
        self._journal = os.path.join(state_dir, "catalyst-note.json")
        try:
            with open(self._journal) as fh:
                self._note = dict(json.load(fh))
        except (OSError, ValueError, TypeError):
            self._note = {}
        self._hold_if_new()
        log.info("Catalyst control: VLANs, port on/off%s and names; %s", ", PoE" if self.poe else "", "APPLY ON: changes are sent to the switch"
                 if self.apply_enabled else "dry run: changes are only logged")

    @property
    def offers(self):
        return self.features | ({"poe"} if self.poe else set())

    def _write_note(self, **change):
        """What must survive a restart of the agent. "cycle": {UniFi port: how it gave power} of ports in a power cycle; "power": the
        same of ports switched off; "offers". None forgets a key."""
        self._note = {k: v for k, v in {**self._note, **change}.items() if v is not None}
        with open(os.open(self._journal + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(self._note, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(self._journal + ".tmp", self._journal)

    def _hold_if_new(self):
        """Up to 0.23.0 PoE was only shown, and UniFi says "on" for every port. That must not switch on what is off on the switch:
        the next config is held, as after an adoption, until UniFi agrees with it."""
        new = set(self.offers) - set(self._note.get("offers", self.features))
        if new and not self.first.held:
            log.info("snmp: new for the controller: %s. Its config is held until it matches %s", ", ".join(sorted(new)), self.host)
            self.first.forgotten()
        if self._note.get("offers") != sorted(self.offers):
            self._write_note(offers=sorted(self.offers))

    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, "CATALYST_APPLY") if self.apply_enabled else None

    @snmp.in_time
    def read_config(self):
        self._live = None
        self._stranger = "the switch has not said what it is"   # until it has, each time: another may answer at its address
        descr, oid = self.client.walk(DESCR).get("0"), self.client.walk(OBJECT).get("0")
        self._stranger = stranger(snmp.label(descr), snmp.text_oid(oid) if oid else "")
        live = self._cisco_config(self._ports())
        if self.poe:
            self._read_poe(self._bridge())
        self._raw = Raw(self.client.walk, self.ports, self._poe_keys if self.poe else None)
        live = live._replace(ports={n: p if self._raw.ports[n].poe is None else p._replace(poe=self._raw.ports[n].poe != POE_NEVER)
                                    for n, p in live.ports.items()})
        self._live = live
        return live

    def fit(self, want, notes):
        """What a push must not touch is taken from the switch, each with a note: ports in an aggregation, VLANs the switch does not
        have, switch-only VLANs already carried on a port, and the VLANs its uplink carries, one of which may lead to the agent."""
        want, live, ports, left, kept = SnmpBackend.fit(self, want, notes), self._live, {}, [], {}
        local = live.vlans - want.vlans if want.vlans else frozenset()
        asked = dict(line.partition("=")[::2] for line in (self._cfg or "").split("\n"))
        modes = backend.poe_modes(asked, [n for n, p in live.ports.items() if p.poe is not None and f"switch.port.{n}.poe" in asked])
        for n, p in want.ports.items():
            have = live.ports[n]
            # A port that is off gives no power either way: its PoE setting stays what it is.
            p = p._replace(name=(p.name or "")[:64].rstrip() or None,
                           poe=modes[n] == "auto" if modes.get(n) in ("auto", "off") and p.enabled else have.poe)
            if n in self._raw.lag or have.odd:
                left += [n] if p != have else []
                ports[n] = have
                continue
            tagged = p.tagged & live.vlans
            if n == self.uplink and have.tagged and have.tagged != portcfg.ALL:
                tagged |= have.tagged - {p.native}
            elif n != self.uplink and local and have.tagged and p.tagged:
                have_tagged = live.vlans if have.tagged == portcfg.ALL else have.tagged
                keep = (have_tagged & local) - {p.native}
                if keep - tagged:
                    kept[n] = keep - tagged
                    tagged |= keep
            if have.tagged == portcfg.ALL and n == self.uplink or self._raw.trunk[n] and tagged >= live.vlans - {p.native} and \
                    snmp.every_vlan(snmp.allowed_on(self._raw.ports[n].allowed) | live.vlans, live.vlans):
                tagged = portcfg.ALL        # how read_config() will read it
            ports[n] = p._replace(tagged=tagged)
        if left:
            notes.append(f"ports {left} are in a link aggregation, or routed: left as they are on the switch")
        if kept:
            vlans = frozenset().union(*kept.values())
            notes.append(f"ports {sorted(kept)} carry VLANs {portcfg.ranges(vlans)} that UniFi does not have: left on those ports")
        if missing := want.vlans - live.vlans:
            notes.append(f"VLANs {portcfg.ranges(missing)} do not exist on the switch, so no port carries them: make them there first")
        self._want = want._replace(ports=ports, vlans=want.vlans & live.vlans)
        return self._want

    def refused(self, want, live):
        if self._stranger:
            return [self._stranger]
        up = {n for n, i in enumerate(self.ports, 1) if self._ifs["oper"].get(i) == 1}
        for members in self._channels().values():       # a channel leads to the agent as long as one of its links does
            up |= set(members) if up & set(members) else set()
        return refusals(want, live, self._raw, self.uplink, up, self.protect, self.most)

    def _operations(self, want, raw):
        ops = []
        for n, p in want.ports.items():
            if p != self._live.ports[n]:
                to, trunk = target(p, raw.ports[n], raw.trunk[n], self._live.vlans, self._note.get("power", {}).get(str(n), POE_AUTO))
                ops += steps(n, raw.index[n], raw.ports[n], to, trunk, raw.pse.get(n))
        return ops

    def push(self, want, live):
        off = {str(n): self._raw.ports[n].poe for n, p in want.ports.items() if p.poe is False and live.ports[n].poe}
        if off and not self.refused(want, live):       # so that switching it on again brings back "static" or "limit"
            self._write_note(power={**self._note.get("power", {}), **off})
        return super().push(want, live)

    # --- power cycle ------------------------------------------------------------------------------------------------
    def power_cycle(self, port):
        why = "a dry run" if not self.apply_enabled else "the first config is held" if self.first.held else \
            "the uplink" if port == self.uplink else "in CATALYST_PROTECT" if port in self.protect else ""
        if not why:
            try:
                self.read_config()
                have = self._raw.ports.get(port)
                why = self._stranger or ("no PoE there, or it is off" if not have or have.poe in (None, POE_NEVER) else
                                         "in a link aggregation" if port in self._raw.lag else "")
            except polled.ERRORS as exc:
                why = str(exc)
        if why:
            log.info("power-cycle port %d: not done (%s)", port, why)
            return
        # Written down first: a port must not stay without power because the agent or the connection stopped here.
        self._write_note(cycle={**self._note.get("cycle", {}), str(port): have.poe})
        try:
            self._set([(f"{POWER}.{self._raw.pse[port]}", integer(POE_NEVER))])
            log.info("power-cycle port %d: power off for %d s", port, CYCLE)
            time.sleep(CYCLE)
        except polled.ERRORS as exc:
            log.info("power-cycle port %d: %s", port, exc)
        self._power_back()

    def _power_back(self):
        """Ends every power cycle; what fails is tried again at the next tick. True when none is left."""
        for port, mode in list(self._note.get("cycle", {}).items()):
            try:
                if not self.writer:
                    raise SnmpError("CATALYST_APPLY is 0")
                self.read_config()
                key = self._raw.pse[int(port)]
                self._set([(f"{POWER}.{key}", integer(mode))])
                if self.client.walk(POWER).get(key) != mode:
                    raise SnmpError("it does not read back")
            except (*polled.ERRORS, KeyError) as exc:
                log.info("WARNING: port %s may be without PoE after a power cycle (%s); trying again", port, exc)
                return False
            left = {k: v for k, v in self._note["cycle"].items() if k != port}
            self._write_note(cycle=left or None)
            log.info("power-cycle port %s: power is on again", port)
        return True

    def tick(self):
        if self._note.get("cycle"):
            self._power_back()
        super().tick()

    def unsettled(self):
        return not self._power_back()

    def _restore(self, now, raw):
        return [op for n, old in raw.ports.items()
                for op in steps(n, raw.index[n], now.ports[n], old, old.access is None, raw.pse.get(n))]

    def _send(self, ops):
        for words, binds in ops:
            log.info("  %s", words)
            tries = ACCESS_TRIES if binds[0][0].startswith(ACCESS_VLAN + ".") else 1
            for left in range(tries - 1, -1, -1):
                try:
                    self._set(binds)
                    break
                except SnmpError:
                    if not left or self._stranger:
                        raise
                    time.sleep(1)

    def save(self):
        """With CATALYST_SAVE=1 copies the running config to the startup config, as `write memory` does. False: try again later."""
        left = "CATALYST_SAVE is 0; `write memory` on the switch saves them"
        if self.saving:
            row = random.randrange(1, 1 << 31)
            try:
                self._set([(f"{COPY}.3.{row}", integer(4)), (f"{COPY}.4.{row}", integer(3)), (f"{COPY}.14.{row}", integer(4))])
                left = self._wait(lambda: COPY_STATES.get(self.client.walk(f"{COPY}.10").get(str(row)), "unknown status"))
            except polled.ERRORS as exc:
                left = str(exc)
        if left:
            log.info("%sthe settings of %s are not saved (%s): a restart of the switch loses them", "WARNING: " if self.saving else "",
                     self.host, left)
            if self.saving:
                return False
        else:
            log.info("translator: saved on %s", self.host)
        with open(self.saved, "w") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S\n"))
        return True
