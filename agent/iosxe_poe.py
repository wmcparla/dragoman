"""PoE only, on a single IOS XE member. SNMP remains read-only.

Unlike a VLAN backend there is no drift repair. Mode changes require a fresh
controller config matching the switch. A cycle-only operator can pin one endpoint
per allowed port for controllers that omit PoE mode. Only a cycle leaves work for a later tick.
"""

import json
import logging
import os
import re
import time
from typing import NamedTuple

import identity
import lifecycle
import portcfg
import snmp
from iosxe_delivery import confirm_delivery
from iosxe_power import PowerCLI, PowerError

log = logging.getLogger("dragoman.iosxe_poe")

CYCLE, COOLDOWN = 5, 60     # seconds without power, minimum interval after a cycle
DIRECT_WINDOW = 120        # seconds from direct cycle intent to verified delivery, including restarts
EEM_WINDOW = 120           # seconds from intent to verified delivery, across agent restarts
EEM_CLOCK_SLOP = 5         # seconds allowed for sampling the switch clock
COMMAND_KEYS = {"_type", "cmd", "port", "port_idx", "device_id", "time", "datetime", "_id", "server_time_in_utc"}


class Refused(ValueError):
    """A check before or after a change failed."""


def require_model_ports(env, ports, setting):
    """Use the same port limit as dragoman.apply_config. A cycle command arrives
    separately and must never target a port whose configuration was filtered out."""
    model = env.get("DEVICE_MODEL", "US24PRO")
    sysid = int(env.get("DEVICE_SYSID", "0")) or None
    count = identity.port_count(model, sysid)
    if count is None or any(n > count for n in ports):
        raise ValueError(f"{setting} needs a known DEVICE_MODEL or DEVICE_SYSID covering every permitted port")


class Port(NamedTuple):
    name: str
    index: str
    entity: int
    pse: str
    mode: str
    delivering: bool

    @property
    def identity(self):
        return [self.name, self.index, self.entity, self.pse]


def modes(text):
    """Never supply a default for an omitted line or choose between duplicate lines."""
    out = {}
    for line in text.split("\n"):
        key = line.partition("=")[0].strip().lower()
        if not key.startswith("switch.port.") or ".poe" not in key:
            continue
        m = re.fullmatch(r"switch\.port\.([1-9][0-9]*)\.poe=(auto|shutdown)\r?", line)
        if not m or int(m[1]) in out:
            raise Refused("ambiguous or unsupported PoE line")
        out[int(m[1])] = "off" if m[2] == "shutdown" else "auto"
    return out


def physical(n, member, index, ifs, aliases, poe):
    """Require an exact IF-MIB name pair and one unambiguous PSE -> entity -> ifIndex chain.
    The read-only backend can also show watts by port number alone. Never guess here."""
    suffix = f"{member}/0/{n}"
    name = "GigabitEthernet" + suffix
    for key, wanted in (("name", "Gi" + suffix), ("descr", name)):
        if [i for i, raw in ifs[key].items() if snmp.label(raw) == wanted] != [index]:
            raise Refused("unexpected physical port")
    if ifs["type"].get(index) not in snmp.ETHERNET or ifs["admin"].get(index) != 1:
        raise Refused("not an enabled Ethernet port")

    rows = [(int(k.split(".")[0]), snmp.text_oid(raw)) for k, raw in aliases.items()]
    entities = [e for e, oid in rows if oid == f"{snmp.IF}.1.{index}"]
    if len(entities) != 1 or entities[0] <= 0 or sum(e == entities[0] for e, _ in rows) != 1:
        raise Refused("missing or ambiguous ENTITY-MIB alias")
    entity = entities[0]
    keys = [k for k, e in poe["entity"].items() if e == entity]
    if len(keys) != 1 or not re.fullmatch(r"[1-9][0-9]*\.[1-9][0-9]*", keys[0]):
        raise Refused("missing or ambiguous PoE row")
    k = keys[0]
    state = poe["admin"].get(k), poe["enable"].get(k), poe["detect"].get(k)
    # pethPsePortAdminEnable, cpeExtPsePortEnable, pethPsePortDetectionStatus.
    # No support for static power, limits, faults or contradicting tables.
    if state not in ((2, 4, 1), (1, 1, 2), (1, 1, 3)):
        raise Refused("inconsistent or unsupported PoE state")
    return Port(name, index, entity, k, "off" if state[0] == 2 else "auto", state[2] == 3)


def reason(exc):
    return str(exc) if isinstance(exc, (Refused, PowerError)) else type(exc).__name__


def cycle_request(reply, not_before_ms=0, *, pinned=True):
    """Validate a single command from the adopted controller. Pinned cycles require
    both the enqueue time and the controller's answer time, after arming."""
    if (not isinstance(reply, dict) or reply.get("_type") != "cmd" or reply.get("cmd") != "power-cycle"
            or ("port" in reply) == ("port_idx" in reply) or reply.keys() - COMMAND_KEYS):
        raise Refused("expected one power-cycle target")
    port, token = reply.get("port", reply.get("port_idx")), reply.get("_id")
    if isinstance(port, str) and re.fullmatch("[1-9][0-9]?", port):
        port = int(port)
    if (type(port) is not int or not 1 <= port <= 48 or not isinstance(token, str)
            or not re.fullmatch("[0-9a-zA-Z_-]{1,128}", token)):
        raise Refused("invalid port or command id")
    now = round(time.time() * 1000)
    stamp = None
    for key in ("time", "server_time_in_utc"):
        if not pinned and key == "server_time_in_utc" and key not in reply:
            break
        stamp = reply.get(key)
        if isinstance(stamp, str) and re.fullmatch("[0-9]{13}", stamp):
            stamp = int(stamp)
        if (type(stamp) is not int or abs(now - stamp) > COOLDOWN * 1000
                or pinned and not not_before_ms < stamp <= now + 5000):
            raise Refused("missing or stale cycle timestamp")
    return port, token, stamp


class CycleTarget(NamedTuple):
    entity: int
    pse: str
    mac: str

    @classmethod
    def parse(cls, spec, setting="IOSXE_POE_CYCLE_TARGET"):
        match = re.fullmatch(r"([1-9][0-9]{0,9})/([1-9][0-9]{0,4}\.[1-9][0-9]{0,4})/"
                             r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})", spec)
        if (not match or int(match[1]) > 2147483647 or max(map(int, match[2].split("."))) > 65535
                or int(match[3][:2], 16) & 1 or match[3] == "00:00:00:00:00:00"):
            raise ValueError(f"expected entity/group.port/unicast-MAC for {setting}")
        return cls(int(match[1]), match[2], match[3].lower())

    @classmethod
    def parse_many(cls, spec, allowed):
        """Pin every allowed port explicitly. A partial map must never enable unpinned cycles."""
        targets = {}
        for entry in spec.split(","):
            port, sep, value = entry.partition("=")
            if not sep or not re.fullmatch(r"[1-9][0-9]?", port) or int(port) > 48:
                raise ValueError("IOSXE_POE_CYCLE_TARGETS expects port=entity/group.port/unicast-MAC entries")
            n, target = int(port), cls.parse(value, "IOSXE_POE_CYCLE_TARGETS")
            if n in targets or any(t.entity == target.entity or t.pse == target.pse or t.mac == target.mac
                                   for t in targets.values()):
                raise ValueError("IOSXE_POE_CYCLE_TARGETS requires distinct ports, entities, PSE rows and MACs")
            targets[n] = target
        if targets.keys() != allowed:
            raise ValueError("IOSXE_POE_CYCLE_TARGETS must cover exactly IOSXE_POE_PORTS")
        return targets

    def verify(self, client, p, ifs, uplink_index):
        """The default bridge table only. Never fall back to matching a bridge
        number by eye or use a cached/truncated set of clients from the display."""
        draw = client.walk(snmp.POE_COLUMNS["drawn"]).get(p.pse)
        if ((p.entity, p.pse) != (self.entity, self.pse) or p.mode != "auto" or not p.delivering
                or p.index == uplink_index or ifs["oper"].get(p.index) != 1 or ifs["oper"].get(uplink_index) != 1
                or type(draw) is not int or not 0 < draw <= 30000):
            raise Refused("pinned interface or delivery changed")
        base = client.walk(f"{snmp.D1D}.1.4.1.2")
        ports = [int(k) for k, i in base.items() if i == int(p.index)]
        if len(ports) != 1 or ports[0] <= 0:
            raise Refused("missing or ambiguous bridge port")
        fdb = client.walk(f"{snmp.D1D}.4.3.1.2")
        kind = client.walk(f"{snmp.D1D}.4.3.1.3")
        key = ".".join(str(b) for b in bytes.fromhex(self.mac.replace(":", "")))
        if [k for k, v in fdb.items() if v == ports[0]] != [key] or kind.get(key) != 3:
            raise Refused("expected exactly the pinned learned client")


class PinnedCycle:
    """A read-only preflight. The caller authenticates controller messages, journals
    the action before writing, and owns switch-side authorisation and recovery."""

    def __init__(self, member, indices, port, uplink, target):
        if (not re.fullmatch("[1-8]", member) or type(port) is not int or type(uplink) is not int
                or not 1 <= port <= min(48, len(indices)) or not 1 <= uplink <= len(indices) or port == uplink
                or any(not re.fullmatch("[1-9][0-9]{0,9}", i) or int(i) > 2147483647 for i in indices)
                or len(set(indices)) != len(indices) or not isinstance(target, CycleTarget)):
            raise ValueError("expected one mapped copper port, pinned endpoint and separate uplink")
        self.member, self.indices, self.port, self.uplink = member, tuple(indices), port, uplink
        self.target = target
        self.armed_ms = round(time.time() * 1000)
        self.profile, self.blocked = None, False

    def observe(self, system_cfg):
        """A saved or newly pushed profile can veto a cycle, never request one.
        Once refused, repeated pushes cannot re-arm the same process."""
        if self.blocked:
            raise Refused("review the pinned port profile before restarting")
        self.blocked = True
        wanted = modes(system_cfg)
        profile = {}
        for line in system_cfg.split("\n"):
            key, sep, value = line.removesuffix("\r").partition("=")
            field = re.fullmatch(r"switch\.port\.0*" + str(self.port) + r"\.(.*)", key.strip().lower())
            if not field:
                continue
            k = field[1]
            if (not sep or key != f"switch.port.{self.port}.{k}" or k in profile
                    or k not in {"name", "flowctrl", "opmode", "status", "poe", "pvid"}):
                raise Refused("unknown or ambiguous pinned port profile")
            profile[k] = value
        if (profile.get("opmode", "switch") != "switch" or profile.get("status", "enabled") != "enabled"
                or profile.get("pvid", "1") != "1" or (self.port in wanted and wanted[self.port] != "auto")
                or (self.profile is not None and self.profile != profile)):
            raise Refused("unexpected or changed pinned port profile")
        self.profile, self.blocked = profile, False

    def authorize(self, client, reply, last_server_ms, last_seen_ids, last_cycle_seconds, *, sfp=None):
        """Return the uniquely verified Port. Never use the cached inform table."""
        after = max(self.armed_ms, last_server_ms)
        n, token, _ = cycle_request(reply, after)
        if (self.blocked or n != self.port or token in last_seen_ids or time.time() - last_cycle_seconds < COOLDOWN
                or client.end is not None):
            raise Refused("pinned cycle unavailable or already processed")
        client.end, client.late = time.monotonic() + 10, False
        try:
            ifs = {k: client.walk(snmp.PORT_COLUMNS[k]) for k in ("type", "admin", "oper", "name", "descr")}
            if not set(self.indices) <= ifs["type"].keys():
                raise Refused("incomplete pinned port map")
            if sfp is not None:
                sfp.validate(ifs)
            aliases = client.walk(snmp.ALIAS)
            poe = {k: client.walk(snmp.POE_COLUMNS[k]) for k in ("admin", "enable", "detect", "entity")}
            p = physical(n, self.member, self.indices[n - 1], ifs, aliases, poe)
            self.target.verify(client, p, ifs, self.indices[self.uplink - 1])
            if client.late or time.monotonic() > client.end:
                raise Refused("late or incomplete pinned port check")
            cycle_request(reply, after)
            return p
        finally:
            client.end = None


class ControllerGuard:
    """SSH adoption can invalidate a push while the switch is answering a preflight."""
    _owner = None

    def adopted(self):
        self._owner = object()
        super().adopted()

    def forgotten(self):
        self._owner = object()
        super().forgotten()

    def _guard(self):
        owner = self._owner

        def check():
            if self._owner is not owner:
                raise Refused("controller changed during preflight")

        return check


class IosXePoeBackend(ControllerGuard, snmp.SnmpBackend):
    label, docs = "iosxe_poe", "docs/iosxe-poe.md"
    read_only, skip_saved_config = False, True

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ.get("IOSXE_POE_APPLY") == "1")
        self.member = os.environ.get("IOSXE_POE_MEMBER", "")
        spec = os.environ.get("IOSXE_POE_PORTS", "")
        self.allowed = portcfg.port_numbers(spec)
        if self.allowed & portcfg.port_numbers(os.environ.get("IOSXE_PROTECT", "")):
            raise ValueError("IOSXE_PROTECT overlaps IOSXE_POE_PORTS")
        self.indices = self.spec.split(",")
        if (os.environ.get("IOSXE_POE_CONTROL") != "1" or not self.poe or not re.fullmatch("[1-8]", self.member)
                or not self.uplink or self.uplink in self.allowed or not 1 <= self.uplink <= len(self.indices)
                or not re.fullmatch(r"[1-9][0-9]*(,[1-9][0-9]*)*", self.spec) or len(set(self.indices)) != len(self.indices)
                or any(int(i) > 2147483647 for i in self.indices)
                or not re.fullmatch(r"[1-9][0-9]?(,[1-9][0-9]?)*", spec) or len(self.allowed) != len(spec.split(","))
                or max(self.allowed) > min(48, len(self.indices))):
            raise ValueError("IOSXE_POE_CONTROL needs SNMP_POE, explicit mappings, member, uplink and allowed copper ports")
        self.pin = os.environ.get("IOSXE_POE_HOST_KEY")
        self.actions = os.environ.get("IOSXE_POE_ACTIONS")
        if self.apply_enabled:
            require_model_ports(os.environ, self.allowed, "IOSXE_POE_PORTS")
        if self.apply_enabled and self.actions not in ("mode", "cycle", "both"):
            raise ValueError("choose the permitted IOSXE_POE_ACTIONS before enabling writes")
        self.pinned = {}
        if "IOSXE_POE_CYCLE_TARGET" in os.environ or "IOSXE_POE_CYCLE_TARGETS" in os.environ:
            if not self.apply_enabled or self.actions != "cycle" or os.environ.get("FIRST_PUSH", "hold") != "hold":
                raise ValueError("pinned cycles require cycle only, APPLY=1 and FIRST_PUSH=hold")
            if "IOSXE_POE_CYCLE_TARGETS" in os.environ:
                if "IOSXE_POE_CYCLE_TARGET" in os.environ:
                    raise ValueError("set only one of IOSXE_POE_CYCLE_TARGET and IOSXE_POE_CYCLE_TARGETS")
                targets = CycleTarget.parse_many(os.environ["IOSXE_POE_CYCLE_TARGETS"], self.allowed)
            else:
                if len(self.allowed) != 1:
                    raise ValueError("IOSXE_POE_CYCLE_TARGET requires one port")
                targets = {int(spec): CycleTarget.parse(os.environ["IOSXE_POE_CYCLE_TARGET"])}
            self.pinned = {n: PinnedCycle(self.member, self.indices, n, self.uplink, target)
                           for n, target in targets.items()}
            # The saved config is never a source of commands. A previous shutdown
            # or an unrecognised profile must still block cycles after restarting.
            try:
                with open(os.path.join(state_dir, "system_cfg.txt"), newline="") as saved:
                    IosXePoeBackend.apply(self, saved.read())
            except FileNotFoundError:
                pass
        if os.environ.get("IOSXE_POE_EEM", "0") not in ("0", "1"):
            raise ValueError("IOSXE_POE_EEM must be 0 or 1")
        self.eem = os.environ.get("IOSXE_POE_EEM") == "1"
        transport = PowerCLI
        if self.eem:
            if not self.pinned:
                raise ValueError("IOSXE_POE_EEM requires pinned cycle-only targets")
            from iosxe_trigger import CycleTrigger
            transport = CycleTrigger
        self.cli = transport(self.host, os.environ.get("IOSXE_POE_USER"), os.environ.get("IOSXE_POE_PASSWORD"),
                             self.pins, self.pin) if self.apply_enabled else None
        self.journal = os.path.join(state_dir, "iosxe-poe-cycle.json")
        self._cycle_problem = None
        self._baseline = self._unmanaged = None

    @property
    def offers(self):
        return self.features | {"poe"}

    def _disarm(self):
        self._baseline = self._unmanaged = None
        for guard in self.pinned.values():
            guard.blocked = True

    def adopted(self):
        self._disarm()
        super().adopted()

    def forgotten(self):
        self._disarm()
        super().forgotten()

    @snmp.in_time
    def _live(self, only=None):
        """A new read on every decision, including recovery. Never act on the cached inform table."""
        start = time.monotonic()
        ifs = self._ports()
        if self.ports != self.indices or not set(self.indices) <= ifs["type"].keys():
            raise Refused("incomplete or changed SNMP_PORTS map")
        aliases = self.client.walk(snmp.ALIAS)
        poe = {k: self.client.walk(snmp.POE_COLUMNS[k]) for k in ("admin", "enable", "detect", "entity")}
        if self.client.late or time.monotonic() - start > 10:
            raise Refused("incomplete or slow PoE read")
        # A fault on a different port must not strand a device in the off half of a cycle.
        ports = self.allowed if only is None else {only}
        result = {n: physical(n, self.member, self.ports[n - 1], ifs, aliases, poe) for n in ports}
        if any(self._poe_keys and self._poe_keys.get(n) != p.pse for n, p in result.items()):
            raise Refused("PoE row no longer matches the displayed port")
        if any(r["port_idx"] in ports and (r.get("is_uplink") or r.get("lag_member") or r.get("sfp")) for r in self.table()):
            raise Refused("uplink, aggregation member or optical port")
        return result

    def _check(self, port, before, mode):
        now = self._live(port)[port]
        if now.identity != before.identity or now.mode != mode:
            raise Refused("PoE change did not read back on the same port")
        self._read_t = 0
        return now

    def apply(self, system_cfg):
        """Only a fresh edge from a matching baseline. A rejected change disarms further attempts:
        the controller retries the same config, even after a partial or uncertain write."""
        guard = self._guard()
        try:
            if self.pinned:
                for pin in self.pinned.values():
                    pin.observe(system_cfg)
                guard()
                return True
            wanted = modes(system_cfg)
            if not self.allowed <= wanted.keys() or self._stale_since or self._pending():
                raise Refused("missing explicit PoE lines, stale telemetry or unfinished cycle")
            unmanaged = {n: v for n, v in wanted.items() if n not in self.allowed}
            if self._unmanaged is not None and self._unmanaged != unmanaged:
                raise Refused("change outside IOSXE_POE_PORTS")
            live = self._live()
            guard()
            current = {n: p.mode for n, p in live.items()}
            target = {n: wanted[n] for n in self.allowed}
            if self._baseline is None:
                if target != current:
                    log.info("IOS XE first push: align allowed PoE settings with the switch before changing them")
                    return lifecycle.HELD
                self._unmanaged = unmanaged
                if self.first.held and self.cli:
                    self.first.release()
            else:
                previous, identities = self._baseline
                if identities != {n: p.identity for n, p in live.items()} or any(current[n] != previous[n] for n in current):
                    raise Refused("mapping or live mode changed outside UniFi")
                changed = {n for n in self.allowed if target[n] != previous[n]}
                if len(changed) > 1:
                    raise Refused("only one allowed port may change")
                if changed:
                    n = changed.pop()
                    self._baseline = None
                    if not self.cli:
                        log.info("IOS XE dry run: would change PoE on port %d to %s", n, target[n])
                        return True
                    if self.actions not in ("mode", "both"):
                        raise Refused("mode changes disabled by IOSXE_POE_ACTIONS")
                    self.cli.set_mode(live[n].name, current[n], target[n], guard=guard)
                    self._check(n, live[n], target[n])
                    log.info("IOS XE PoE port %d: %s verified", n, target[n])
            guard()
            self._baseline = wanted, {n: p.identity for n, p in live.items()}
            return True
        except Exception as exc:
            if self.pinned:
                # The rejected profile may also affect ports we have yet to inspect.
                self._disarm()
            else:
                self._baseline = None
            log.warning("IOS XE PoE config held: %s", reason(exc))
            return False

    def command(self, reply):
        if self.actions not in ("cycle", "both"):
            return
        try:
            port, token, _ = cycle_request(reply, pinned=bool(self.pinned))
        except Refused:
            return
        self._cycle(port, token, reply)

    def _note(self):
        try:
            with open(self.journal) as fh:
                note = json.load(fh)
        except FileNotFoundError:
            return None
        if (not isinstance(note, dict) or note.get("phase") not in ("down", "checking", "done")
                or type(note.get("port")) is not int or type(note.get("time")) not in (float, int)
                or not isinstance(note.get("seen"), list) or not 1 <= len(note["seen"]) <= 32
                or not all(isinstance(s, str) and re.fullmatch("[0-9a-zA-Z_-]{1,128}", s) for s in note["seen"])
                or not 0 < note["time"] <= time.time()):
            raise Refused("invalid cycle record or clock")
        return note

    def _pending(self):
        note = self._note()
        return note if note and note["phase"] != "done" else None

    def _save(self, note):
        tmp = self.journal + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(note, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.journal)
        # The renamed file must survive a host crash before power is removed.
        if hasattr(os, "O_DIRECTORY"):
            directory = os.open(os.path.dirname(self.journal), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    @snmp.in_time
    def _link_clock(self, index):
        """ifLastChange and sysUpTime share the switch's centisecond clock."""
        self.client.end = min(self.client.end, time.monotonic() + EEM_CLOCK_SLOP)
        change = self.client.walk(f"{snmp.IF}.9").get(index)
        uptime = self.client.walk(snmp.UPTIME).get("0")
        if (self.client.late or time.monotonic() > self.client.end
                or type(change) is not int or type(uptime) is not int or not 0 < change <= uptime <= 4294967295):
            raise Refused("missing or inconsistent ifLastChange and sysUpTime")
        return change, uptime

    def _cycle(self, port, token, reply=None):
        """Journal the intent before removing power. Never replay the off step."""
        check_owner = self._guard()
        if (type(port) is not int or port not in self.allowed or not self.cli or self._stale_since
                or not (self._baseline or self.pinned)):
            return
        try:
            last = self._note()
            if last and (last["phase"] != "done" or time.time() - last["time"] < COOLDOWN):
                raise Refused("power cycle pending or too recent")
            seen = last.get("seen", []) if last else []
            if token in seen:
                raise Refused("power cycle command already processed")
            p = self._live(port)[port]
            guard = self.pinned[port] if self.pinned else None
            if guard:
                pinned = guard.authorize(self.client, reply, 0, seen, last["time"] if last else 0, sfp=self.sfp)
                if p != pinned:
                    raise Refused("pinned snapshot changed")
            else:
                modes_before, identities = self._baseline
                if p.identity != identities[port] or modes_before[port] != "auto" or not p.delivering:
                    raise Refused("not the same powered port")
            seen = seen[-31:] + [token]

            prepared = None

            def remember():
                nonlocal prepared
                check_owner()
                if prepared is not None:
                    raise Refused("cycle request already journalled")
                if self.eem:
                    before, uptime = self._link_clock(p.index)
                check_owner()
                if guard and (guard.blocked or cycle_request(reply, guard.armed_ms)[:2] != (port, token)):
                    raise Refused("pinned port disarmed or request changed")
                # Only after the SSH preflight succeeds. A concurrent manual shutdown
                # that fails the preflight must never be "recovered" by this agent.
                note = dict(phase="down", time=time.time(), host=self.host, pin=self.pin, port=port,
                            identity=p.identity, seen=seen)
                if guard:
                    note["client"] = guard.target.mac
                if self.eem:
                    # The switch owns both transitions. From this point a
                    # timeout or process restart only permits observation.
                    note.update(phase="checking", eem=True, before=before, uptime=uptime, ack=False)
                else:
                    # Older down records cannot prove that Auto was never sent.
                    note["restore_once"] = True
                self._save(note)
                prepared = note
                if self.eem:
                    # A slow fsync can outlive the command or race a new adoption.
                    # Keep the intent pending on failure. Never resend it.
                    if (self._pending() != note or guard.blocked or self._stale_since
                            or cycle_request(reply, guard.armed_ms)[:2] != (port, token)):
                        raise Refused("EEM request changed before transmission")

            if self.eem:
                self.cli.trigger(p.name, remember)
                # Only the exact EEM acknowledgement and original prompt let
                # trigger() return. Persist that receipt before checking delivery.
                if prepared is None or self._pending() != prepared:
                    raise Refused("EEM acknowledgement has no matching intent")
                self._save(dict(prepared, ack=True))
                self._read_t = 0
                self._restore()
                return

            try:
                self.cli.set_mode(p.name, "auto", "off", before_write=remember)
                self._check(port, p, "off")
            finally:
                # A lost acknowledgement or a lagging SNMP table must not shorten the pause.
                if prepared is not None:
                    time.sleep(CYCLE)
                    self._restore(waited=True)
        except Exception as exc:
            log.warning("IOS XE power cycle port %d: %s", port, reason(exc))

    def _direct_check(self, note):
        if self._pending() != note or not 0 <= time.time() - note["time"] <= DIRECT_WINDOW:
            raise Refused("changed or expired direct cycle needs manual review")

    def _direct_restore(self, note, waited):
        """Only a new down record can authorise one Auto. Consume that permission
        durably before transmission, even if the SSH reply never reaches us."""
        if note.get("restore_once") is not True:
            raise Refused("unconfirmed previous recovery needs manual review")
        if not waited:
            remaining = CYCLE - (time.time() - note["time"])
            if remaining > 0:
                time.sleep(remaining)
        self._direct_check(note)
        n = note["port"]
        p = self._live(n)[n]
        if p.identity != note.get("identity") or self.cli.read(p.name) != p.mode:
            raise Refused("cannot verify the port for power recovery")
        checking = dict(note, phase="checking", restore_once=False)

        def consume():
            self._direct_check(note)
            self._save(checking)
            self._read_t = 0
            self._direct_check(checking)   # A slow fsync may outlive the permission.

        if p.mode == "off":
            self.cli.set_mode(p.name, "off", "auto", guard=consume)
        else:
            consume()
        return checking

    def _restore(self, waited=False):
        """If the previous connection broke after switching off, only restore the very same port.
        After auto reads back, wait for delivery without overriding a subsequent manual change."""
        note = self._pending()
        if not note:
            return
        if self.actions not in ("cycle", "both"):
            raise Refused("cycle recovery disabled by IOSXE_POE_ACTIONS")
        n = note["port"]
        if n not in self.allowed or note.get("host") != self.host or note.get("pin") != self.pin:
            raise Refused("unfinished cycle belongs to another switch or port")
        target = self.pinned[n].target if self.pinned else None
        if note.get("client") != (target.mac if target else None):
            raise Refused("unfinished cycle belongs to another endpoint")
        if note.get("eem", False) is not self.eem or self.eem and note["phase"] != "checking":
            raise Refused("unfinished cycle belongs to another transport")
        if self.eem and (note.get("ack") is not True or time.time() - note["time"] > EEM_WINDOW):
            raise Refused("unconfirmed or expired EEM cycle needs manual review")
        if target:
            expected = Port(f"GigabitEthernet{self.member}/0/{n}", self.indices[n - 1], target.entity,
                            target.pse, "auto", False)
            if expected.identity != note.get("identity"):
                raise Refused("pinned mapping changed during recovery")
        if note["phase"] == "down":
            note = self._direct_restore(note, waited)
        if not self.eem:
            self._direct_check(note)
        if target:
            # The watt meter and learned MAC can lag Auto by several polls. From
            # checking onwards, even after restart, use only a fresh SNMP read.
            if not confirm_delivery(self.client, expected, target, self.indices[self.uplink - 1]):
                return
            if self.eem:
                # A later link flap alone is insufficient. The link must have
                # changed after the preflight on the same switch clock, within
                # the confirmation window. Reject reboots, wraps and clock steps.
                change, uptime = self._link_clock(expected.index)
                start = note.get("uptime")
                elapsed = time.time() - note["time"]
                if (type(start) is not int or type(note.get("before")) is not int
                        or not 0 < note["before"] <= start < change
                        or not 0 <= elapsed <= EEM_WINDOW
                        or uptime / 100 <= elapsed + EEM_CLOCK_SLOP
                        or abs((uptime - start) / 100 - elapsed) > EEM_CLOCK_SLOP
                        or self._pending() != note):
                    return
            self._read_t = 0
        else:
            # A PD can report "delivering" before the watt meter moves. During
            # checking only observe the original port, even after a restart.
            p = self._live(n)[n]
            if p.identity != note.get("identity") or not confirm_delivery(self.client, p):
                return
            self._read_t = 0
        if not self.eem:
            self._direct_check(note)
        elif self._pending() != note:
            raise Refused("cycle record changed during delivery check")
        self._save(dict(note, phase="done", time=time.time()))
        log.info("IOS XE PoE port %d: power delivery verified", n)

    def problem(self):
        return super().problem() or self._cycle_problem

    def _recover(self):
        try:
            self._restore()
            self._cycle_problem = None
        except Exception as exc:
            issue = "IOS XE power recovery pending: " + reason(exc)
            if issue != self._cycle_problem:
                log.warning("%s", issue)
            self._cycle_problem = issue

    def idle(self):
        # An inform may be 300 s away. EEM owns both transitions, so this
        # path can only observe delivery, never send an SSH command.
        if self.eem:
            self._recover()

    def tick(self):
        if self.cli:
            self._recover()
        super().tick()
