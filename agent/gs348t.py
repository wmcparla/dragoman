"""Lets UniFi change a Netgear GS348T over SNMPv2c: the snmp backend with a write side (docs/gs348t.md).

Changes three things only: VLANs per port (untagged and tagged), port on or off, port names. Switched on with
GS348T_CONTROL=1. It then only logs what it would change (dry run) until GS348T_APPLY=1 as well.

It never deletes a VLAN, except one it made in a push that it is undoing. Every confirmed change is saved on the switch.
"""

import logging
import os
import random
import re
import socket
import time

import polled
import portcfg
import snmp
from polled import PolledBackend
from snmp import D1Q, IF, IFX, LAG_OF, SnmpBackend, SnmpError, ber_int, ber_oid, tlv

log = logging.getLogger("dragoman.snmp")

EGRESS, UNTAGGED, ROW, VNAME, PVID = f"{D1Q}.3.1.2", f"{D1Q}.3.1.4", f"{D1Q}.3.1.5", f"{D1Q}.3.1.1", f"{D1Q}.5.1.1"
ADMIN, ALIAS = f"{IF}.7", f"{IFX}.18"
CONFIRM = 20
# agentSaveConfig and agentSaveConfigStatus of NETGEAR-SMART-SWITCHING-MIB. The only command of this group that may ever be
# written: its neighbours reset the switch to factory settings (.2) and restart it (.10).
SAVE, SAVED = "1.3.6.1.4.1.4526.11.1.3.1", "1.3.6.1.4.1.4526.11.1.3.11"
SAVE_EVERY = 300   # seconds between tries at a save that failed, beside those for a config the controller sends again
SAVE_STATES = {1: "not started", 2: "still saving", 3: "", 4: "the switch reports that it failed"}
DESCR, OBJECT = "1.3.6.1.2.1.1.1", "1.3.6.1.2.1.1.2"   # sysDescr, sysObjectID
MODEL = "1.3.6.1.4.1.4526.100.4.56"   # the sysObjectID of a GS348T since firmware 1.0.0.26, by its release notes; before, another
RESERVED = (4089,)   # the switch's own Auto-Video VLAN


def integer(n):
    return ber_int(n)


def gauge(n):
    return tlv(0x42, n.to_bytes(n.bit_length() // 8 + 1))


def octets(b):
    return tlv(4, b)


def bit(size, port):
    """A PortList as a number: its first bit is bridge port 1."""
    return 1 << (size * 8 - port)


def stranger(descr, oid):
    """Why the switch with this sysDescr and sysObjectID must not be written to; "" for a GS348T. The GS348TP and other models
    are strangers too: nobody has tried what a write does there."""
    if oid == MODEL or re.search(r"(?<![A-Z0-9])GS348T(?![A-Z0-9])", descr, re.I):
        return ""
    return f"the switch does not say that it is a GS348T, but {descr[:80]!r} (sysDescr), {oid or 'nothing'} (sysObjectID)"


class Raw:
    """What the switch runs, as read: {VLAN: (egress, untagged)} as numbers, PVIDs, states, names."""

    def __init__(self, walk, ports, base):
        egress, plain = walk(EGRESS), walk(UNTAGGED)
        sizes = {len(v) for v in (*egress.values(), *plain.values())}
        if len(sizes) != 1 or set(egress) != set(plain):
            raise SnmpError("the VLAN tables are incomplete")
        self.size = sizes.pop()
        self.vlans = {int(v): (int.from_bytes(egress[v]), int.from_bytes(plain[v])) for v in egress}
        port_of = {i: p for p, i in base.items()}
        if any(i not in port_of or not 1 <= port_of[i] <= self.size * 8 for i in ports):
            raise SnmpError("a port is missing from the bridge port table")
        self.index = {n: i for n, i in enumerate(ports, 1)}          # UniFi port -> ifIndex
        self.bridge = {n: port_of[i] for n, i in self.index.items()}   # UniFi port -> bridge port
        pvid, admin, alias, lag = walk(PVID), walk(ADMIN), walk(ALIAS), walk(LAG_OF)
        try:
            self.pvid = {n: pvid[str(p)] for n, p in self.bridge.items()}
            self.on = {n: admin[i] == 1 for n, i in self.index.items()}
        except KeyError as exc:
            raise SnmpError(f"port {exc} is missing from a table") from None
        self.alias = {n: alias.get(i) or b"" for n, i in self.index.items()}
        self.lag = sorted(n for n, i in self.index.items() if lag.get(i))

    def same(self, other):
        return all(getattr(self, k) == getattr(other, k) for k in ("vlans", "pvid", "on", "alias"))


def target(want, raw):
    """{VLAN: (egress, untagged)} for `want`. Bits that are not one of our ports (aggregations, CPU) stay."""
    ours = sum(bit(raw.size, p) for p in raw.bridge.values())
    out = {v: [e & ~ours, u & ~ours] for v, (e, u) in raw.vlans.items()}
    for v in want.vlans:
        out.setdefault(v, [0, 0])
    for n, p in want.ports.items():
        b = bit(raw.size, raw.bridge[n])
        for v in p.tagged | {p.native}:
            out[v][0] |= b
        out[p.native][1] |= b
    # Unsettled bits: the switch may keep "untagged" for a port outside a VLAN. That is no membership; leave it.
    for v, (_, u) in raw.vlans.items():
        out[v][1] |= u & ours & ~raw.vlans[v][0] & ~out[v][0]
    return {v: tuple(x) for v, x in out.items()}


def vlan_ops(raw, vid, egress, plain):
    """Two writes, always both and in this order. Seen on a GS348T: a port that joins a VLAN is untagged in it whatever
    the same write says about tagging, so which ports are tagged must follow in a write of its own."""
    return [(f"VLAN {vid}: members", [(f"{EGRESS}.{vid}", octets(egress.to_bytes(raw.size)))]),
            (f"VLAN {vid}: which are untagged", [(f"{UNTAGGED}.{vid}", octets(plain.to_bytes(raw.size)))])]


def moves(raw, old, new, old_pvid, new_pvid):
    """Every port joins its new VLANs, then its untagged VLAN moves, then it leaves the old ones."""
    ops, now = [], dict(old)
    for v in sorted(set(new) - set(old)):
        ops.append((f"VLAN {v}: create", [(f"{ROW}.{v}", integer(4))]))
        now[v] = (0, 0)
    for v, (e, u) in sorted(new.items()):
        have_e, have_u = now[v]
        # a port that joins comes in with its new tagging; one that stays keeps the old until its PVID has moved
        wide = (have_e | e, (have_u & have_e) | (u & ~have_e) | (have_u & ~have_e & ~e))
        if wide != now[v]:
            ops += vlan_ops(raw, v, *wide)
            now[v] = wide
    for n in sorted(new_pvid):
        if new_pvid[n] != old_pvid[n]:
            ops.append((f"port {n}: untagged VLAN {new_pvid[n]}", [(f"{PVID}.{raw.bridge[n]}", gauge(new_pvid[n]))]))
    for v in sorted(new):
        if now[v] != new[v]:
            ops += vlan_ops(raw, v, *new[v])
    return ops


def state_op(raw, n, on):
    return f"port {n}: {'on' if on else 'off'}", [(f"{ADMIN}.{raw.index[n]}", integer(1 if on else 2))]


def name_op(raw, n, name):
    return f"port {n}: name {name.decode('ascii', 'replace')!r}", [(f"{ALIAS}.{raw.index[n]}", octets(name))]


def operations(want, raw):
    ops = moves(raw, raw.vlans, target(want, raw), raw.pvid, {n: p.native for n, p in want.ports.items()})
    for n, p in want.ports.items():
        if portcfg.clean_name(snmp.label(raw.alias[n])) != p.name:
            ops.append(name_op(raw, n, (p.name or "").encode()))
        if p.enabled != raw.on[n]:
            ops.append(state_op(raw, n, p.enabled))
    return ops


def restore(now, raw):
    """From what the switch runs `now` back to `raw`. VLANs made since then are deleted, last."""
    made = sorted(set(now.vlans) - set(raw.vlans))
    ops = moves(raw, now.vlans, {**raw.vlans, **{v: (0, 0) for v in made}}, now.pvid, raw.pvid)
    ops += [name_op(raw, n, raw.alias[n]) for n in raw.alias if raw.alias[n] != now.alias[n]]
    ops += [state_op(raw, n, raw.on[n]) for n in raw.on if raw.on[n] != now.on[n]]
    return ops + [(f"VLAN {v}: delete again", [(f"{ROW}.{v}", integer(6))]) for v in made]


def refusals(want, live, raw, uplink, up, protect, most, mgmt=""):
    """Why `want` must not be sent, in words; empty when it may be. `up` are the ports with a link, `mgmt` is
    GS348T_MGMT_VLAN: "" when it is not known in which VLAN the switch is managed, "untagged", or the VLAN's number."""
    out = []
    if uplink not in want.ports:
        return ["SNMP_UPLINK does not name the uplink port"]
    if no := portcfg.no_link(uplink, up, "SNMP_UPLINK"):
        return no
    w, have = want.ports[uplink], live.ports[uplink]
    if not w.enabled:
        out.append(f"port {uplink} is the uplink and would be turned off")
    if w.native != have.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
    lost = have.tagged - w.tagged
    if mgmt == "untagged":
        pass   # the uplink's untagged VLAN is kept above
    elif mgmt:
        if int(mgmt) not in have.tagged | {have.native}:
            out.append(f"port {uplink} is the uplink and does not carry VLAN {mgmt} (GS348T_MGMT_VLAN), so the switch is not "
                       "managed in it")
        elif int(mgmt) in lost:
            out.append(f"port {uplink} is the uplink and would lose VLAN {mgmt}, which the agent reaches the switch through "
                       "(GS348T_MGMT_VLAN)")
    elif lost:   # the standard MIBs do not say in which VLAN the switch is managed
        out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, one of which may be the one the "
                   "agent reaches the switch through. Say which one is with GS348T_MGMT_VLAN, or take them off that port on "
                   "the switch yourself")
    out += portcfg.protected(want, live, protect, "GS348T_PROTECT")
    bare = [n for n, p in want.ports.items() if p.native is None]
    if bare:
        out.append(f"ports {bare}: a port without an untagged VLAN is not supported")
    if raw.lag:
        out.append(f"ports {raw.lag} are in a link aggregation, which this does not support")
    odd = [n for n, p in live.ports.items() if p.odd]
    if odd:
        out.append(f"ports {odd} have a VLAN setup UniFi cannot express: change them on the switch first")
    used = {v for p in want.ports.values() for v in p.tagged | {p.native}} | set(want.vlans)
    if used & set(RESERVED):
        out.append(f"VLAN {RESERVED[0]} is reserved by the switch")
    cut = [n for n, p in want.ports.items() if n in live.ports and
           (p.native != live.ports[n].native or p.enabled != live.ports[n].enabled)]
    if len(cut) > most:
        out.append(f"{len(cut)} ports would change their untagged VLAN or go on or off at once; the limit is {most} "
                   "(GS348T_MAX_PORTS)")
    return out


class Writer:
    """SNMP Set, with the write community."""

    def __init__(self, host, port, community):
        self.address, self.community = (host, port), community

    def set(self, binds):
        number = random.randrange(1, 1 << 31)
        body = b"".join(tlv(0x30, ber_oid(o) + v) for o, v in binds)
        pdu = tlv(0xA3, ber_int(number) + ber_int(0) + ber_int(0) + tlv(0x30, body))
        packet = tlv(0x30, ber_int(1) + tlv(4, self.community.encode()) + pdu)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(self.address)
            for _ in range(snmp.TRIES):
                sock.send(packet)
                end = time.monotonic() + snmp.TIMEOUT
                while (left := end - time.monotonic()) > 0:
                    sock.settimeout(left)
                    try:
                        if snmp.response(sock.recv(65535), number) is not None:
                            return
                    except TimeoutError:
                        break
        raise ConnectionError("no answer to a change (write community, or its access list on the switch)")


class GS348TBackend(SnmpBackend):
    read_only = False
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ.get("GS348T_APPLY", "0") == "1")
        self.protect = portcfg.port_numbers(os.environ.get("GS348T_PROTECT", ""))
        self.most = int(os.environ.get("GS348T_MAX_PORTS", "8"))
        self.mgmt = os.environ.get("GS348T_MGMT_VLAN", "")
        if self.mgmt not in ("", "untagged") and not 1 <= int(self.mgmt) <= 4094:
            raise ValueError("GS348T_MGMT_VLAN must be untagged or a VLAN number, 1-4094")
        self.limits["max_vlan_count"] = 64
        community = os.environ.get("GS348T_WRITE_COMMUNITY", "")
        if self.apply_enabled and (not community or community == "CHANGE_ME"):
            raise ValueError("GS348T_APPLY=1 needs GS348T_WRITE_COMMUNITY")
        if not self.uplink:
            raise ValueError("GS348T_CONTROL=1 needs SNMP_UPLINK, the port toward the gateway")
        self.writer = Writer(self.host, self.client.address[1], community) if self.apply_enabled else None
        self._raw, self._save_t, self._stranger = None, 0, "the switch has not said what it is"
        self._want = self._live = None   # the config last asked for, and the switch's own as last read
        self.saved = os.path.join(state_dir, "gs348t-saved")   # there while all we changed is saved on the switch
        log.info("GS348T control: VLANs, port on/off and names; %s", "APPLY ON: changes are sent to the switch"
                 if self.apply_enabled else "dry run: changes are only logged")

    def adopt_guard(self, login, url=None):
        return self.first.refusal(login, url, "GS348T_APPLY") if self.apply_enabled else None

    @snmp.in_time
    def read_config(self):
        self._live = None
        self._stranger = "the switch has not said what it is"   # until it has, each time: another may answer at its address
        descr, oid = self.client.walk(DESCR).get("0"), self.client.walk(OBJECT).get("0")
        self._stranger = stranger(snmp.label(descr), snmp.text_oid(oid) if oid else "")
        live = super().read_config()
        self._raw = Raw(self.client.walk, self.ports, self._bridge())
        self._live = live
        return live

    def fit(self, want, notes):
        want = super().fit(want, notes)
        self._want = want._replace(ports={i: p._replace(name=(p.name or "")[:64].rstrip() or None)
                                          for i, p in want.ports.items()})
        return self._want

    def _reconcile(self, drift=False):
        if not self.ports:
            try:
                self._ports()
            except polled.ERRORS as exc:
                log.info("snmp: cannot read %s (%s)", self.host, exc)
                return None
        result = PolledBackend._reconcile(self, drift)
        if result is not True or not self.apply_enabled or os.path.exists(self.saved):
            return result
        # True also stands for a difference left for a later repair: what a broken-off push left behind is never saved
        if self._live is None or portcfg.diff(
                portcfg.leave_vlans(portcfg.left_alone(self._want, self._live, self._cfg)[0], self._live, self.vlans_off)[0],
                self._live):
            return result
        if drift and time.time() - self._save_t < SAVE_EVERY:
            return result
        self._save_t = time.time()
        # None: not reported as applied, so the controller goes on showing the switch as Provisioning and sends it again
        return True if self.save() else None

    def refused(self, want, live):
        if self._stranger:
            return [self._stranger]
        up = {n for n, i in enumerate(self.ports, 1) if self._ifs["oper"].get(i) == 1}
        return refusals(want, live, self._raw, self.uplink, up, self.protect, self.most, self.mgmt)

    def _operations(self, want, raw):
        return operations(want, raw)

    def _restore(self, now, raw):
        return restore(now, raw)

    def rehearse(self, want, live):
        for words, _ in self._operations(want, self._raw):
            log.info("translator: dry run, would send: %s", words)

    def _set(self, binds):
        """Every write goes through here."""
        if self._stranger:
            raise SnmpError(f"nothing is written: {self._stranger}")
        self.writer.set(binds)

    def _send(self, ops):
        for words, binds in ops:
            log.info("  %s", words)
            self._set(binds)

    def push(self, want, live):
        raw, no = self._raw, self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        ops = self._operations(want, raw)
        log.info("translator: %d changes for %s", len(ops), self.host)
        if os.path.exists(self.saved):   # before the first write: a crash from here on leaves "not saved"
            os.remove(self.saved)
        try:
            self._send(ops)
            left = self._wait(lambda: "; ".join(f"{w}: {t}" for w, t, _ in portcfg.diff(want, self.read_config())))
        except polled.ERRORS as exc:
            left = f"a change failed: {exc}"
        if not left:
            return True   # _reconcile saves it
        log.info("translator: NOT CONFIRMED on %s (%s); putting the old settings back", self.host, left)
        return self._undo(raw)

    def save(self):
        """Saves what the switch runs, so that it survives a restart: a change made over SNMP is otherwise lost then. False
        when that failed and is to be tried again. A failure undoes nothing: the change works until a restart."""
        try:
            able = self.client.walk(SAVE).get("0") is not None
            if able:
                self._set([(f"{SAVE}.0", integer(1))])
                left = self._wait(lambda: SAVE_STATES.get(self.client.walk(SAVED).get("0"), "unknown status"))
            else:
                left = "it has no save command"
        except polled.ERRORS as exc:
            able, left = True, str(exc)
        if left:
            log.info("WARNING: the settings of %s are NOT SAVED (%s): a restart of the switch loses them", self.host, left)
            if able:
                return False
        else:
            log.info("translator: saved on %s", self.host)
        with open(self.saved, "w") as fh:   # also without the command: trying again would not help
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S\n"))
        return True

    def _wait(self, check):
        end = time.monotonic() + CONFIRM
        while True:
            try:
                left = check()
            except polled.ERRORS as exc:
                left = str(exc)
            if not left or time.monotonic() >= end:
                return left
            time.sleep(1)

    def _undo(self, raw):
        """False once the switch runs its old settings again, None when that is not known."""
        def differs():
            self.read_config()
            return "" if self._raw.same(raw) else "the old settings do not read back"
        try:
            self.read_config()
            self._send(self._restore(self._raw, raw))
            left = self._wait(differs)
        except polled.ERRORS as exc:
            left = str(exc)
        if left:
            log.info("WARNING: the old settings of %s are not confirmed (%s). Check its VLANs and ports on the "
                     "switch's own page", self.host, left)
            return None
        log.info("translator: %s runs its settings from before the change again", self.host)
        return False
