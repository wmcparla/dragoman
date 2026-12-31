"""PoE only, on a single IOS XE member. SNMP remains read-only.

Unlike a VLAN backend there is no drift repair. Each run needs a fresh controller
config matching the switch before a change. Only a change to one explicit PoE
line can write, and only a power cycle leaves work for a later tick.
"""

import json
import logging
import os
import re
import time
from typing import NamedTuple

import lifecycle
import portcfg
import snmp
from iosxe_power import PowerCLI, PowerError

log = logging.getLogger("dragoman.iosxe_poe")

CYCLE, COOLDOWN = 5, 60     # seconds without power, minimum interval after a cycle
COMMAND_KEYS = {"_type", "cmd", "port", "port_idx", "device_id", "time", "datetime", "_id", "server_time_in_utc"}


class Refused(ValueError):
    """A check before or after a change failed."""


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


class IosXePoeBackend(snmp.SnmpBackend):
    label, docs = "iosxe_poe", "docs/iosxe-poe.md"
    read_only, skip_saved_config = False, True

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ.get("IOSXE_POE_APPLY") == "1")
        self.member = os.environ.get("IOSXE_POE_MEMBER", "")
        spec = os.environ.get("IOSXE_POE_PORTS", "")
        self.allowed = portcfg.port_numbers(spec)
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
        if self.apply_enabled and self.actions not in ("mode", "cycle", "both"):
            raise ValueError("choose the permitted IOSXE_POE_ACTIONS before enabling writes")
        self.cli = PowerCLI(self.host, os.environ.get("IOSXE_POE_USER"), os.environ.get("IOSXE_POE_PASSWORD"),
                            self.pins, self.pin) if self.apply_enabled else None
        self.journal = os.path.join(state_dir, "iosxe-poe-cycle.json")
        self._baseline = self._unmanaged = None

    @property
    def offers(self):
        return self.features | {"poe"}

    def adopted(self):
        self._baseline = self._unmanaged = None
        super().adopted()

    def forgotten(self):
        self._baseline = self._unmanaged = None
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
        try:
            wanted = modes(system_cfg)
            if not self.allowed <= wanted.keys() or self._stale_since or self._pending():
                raise Refused("missing explicit PoE lines, stale telemetry or unfinished cycle")
            unmanaged = {n: v for n, v in wanted.items() if n not in self.allowed}
            if self._unmanaged is not None and self._unmanaged != unmanaged:
                raise Refused("change outside IOSXE_POE_PORTS")
            live = self._live()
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
                    self.cli.set_mode(live[n].name, current[n], target[n])
                    self._check(n, live[n], target[n])
                    log.info("IOS XE PoE port %d: %s verified", n, target[n])
            self._baseline = wanted, {n: p.identity for n, p in live.items()}
            return True
        except Exception as exc:
            self._baseline = None
            log.warning("IOS XE PoE config held: %s", reason(exc))
            return False

    def command(self, reply):
        # No stack/unit selectors, lists, aliases together, bool, float or implicit port.
        if not isinstance(reply, dict) or reply.get("cmd") != "power-cycle" or reply.get("_type") != "cmd":
            return
        if self.actions not in ("cycle", "both"):
            return
        if ("port" in reply) == ("port_idx" in reply) or reply.keys() - COMMAND_KEYS:
            return
        token = reply.get("_id")
        if not isinstance(token, str) or not re.fullmatch("[0-9a-zA-Z_-]{1,128}", token) or "time" not in reply:
            return
        # Network includes millisecond timestamps on queued commands. Never power-cycle
        # a device for a request left in the controller during a long disconnection.
        for key in ("time", "server_time_in_utc"):
            if key in reply:
                stamp = reply[key]
                if isinstance(stamp, str) and re.fullmatch("[0-9]{13}", stamp):
                    stamp = int(stamp)
                if type(stamp) is not int or abs(round(time.time() * 1000) - stamp) > COOLDOWN * 1000:
                    return
        port = reply.get("port", reply.get("port_idx"))
        if ((type(port) is int and 1 <= port <= 48)
                or (isinstance(port, str) and re.fullmatch("[1-9][0-9]?", port))):
            self._cycle(int(port), token)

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

    def _cycle(self, port, token):
        """Journal the intent before removing power. Never replay the off step."""
        if type(port) is not int or port not in self.allowed or not self.cli or not self._baseline or self._stale_since:
            return
        try:
            last = self._note()
            if last and (last["phase"] != "done" or time.time() - last["time"] < COOLDOWN):
                raise Refused("power cycle pending or too recent")
            seen = last.get("seen", []) if last else []
            if token in seen:
                raise Refused("power cycle command already processed")
            seen = seen[-31:] + [token]
            modes_before, identities = self._baseline
            p = self._live(port)[port]
            if p.identity != identities[port] or modes_before[port] != "auto" or not p.delivering:
                raise Refused("not the same powered port")

            armed = False

            def remember():
                nonlocal armed
                # Only after the SSH preflight succeeds. A concurrent manual shutdown
                # that fails the preflight must never be "recovered" by this agent.
                self._save(dict(phase="down", time=time.time(), host=self.host, pin=self.pin, port=port,
                                identity=p.identity, seen=seen))
                armed = True

            try:
                self.cli.set_mode(p.name, "auto", "off", before_write=remember)
                self._check(port, p, "off")
            finally:
                # A lost acknowledgement or a lagging SNMP table must not shorten the pause.
                if armed:
                    time.sleep(CYCLE)
                    self._restore(waited=True)
        except Exception as exc:
            log.warning("IOS XE power cycle port %d: %s", port, reason(exc))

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
        if not waited and note["phase"] == "down":
            # A restart can fall between the SSH write and the normal pause.
            remaining = CYCLE - (time.time() - note["time"])
            if remaining > 0:
                time.sleep(remaining)
        p = self._live(n)[n]
        if p.identity != note.get("identity") or self.cli.read(p.name) != p.mode:
            raise Refused("cannot verify the port for power recovery")
        if note["phase"] == "down":
            if p.mode == "off":
                self.cli.set_mode(p.name, "off", "auto")
            note["phase"] = "checking"
            self._save(note)
            p = self._check(n, p, "auto")
        if not p.delivering:
            raise Refused("power delivery not yet confirmed")
        self._save(dict(note, phase="done", time=time.time()))
        log.info("IOS XE PoE port %d: power delivery verified", n)

    def tick(self):
        if self.cli:
            try:
                self._restore()
            except Exception as exc:
                log.warning("IOS XE power recovery pending: %s", reason(exc))
        super().tick()
