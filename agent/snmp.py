"""Read-only backend for any managed switch with SNMP: TP-Link Omada, Netgear and others (docs/snmp.md).

It shows the switch in the controller (ports, traffic, clients, spanning tree, LLDP neighbours) and compares its VLANs
with the controller's config, but never changes it: how a switch takes a VLAN change over SNMP differs from vendor to
vendor, and a wrong guess cuts off a network. Standard MIBs are read: IF-MIB, BRIDGE-MIB, Q-BRIDGE-MIB, LLDP-MIB, and with
SNMP_POE=1 POWER-ETHERNET-MIB, plus Cisco's CISCO-POWER-ETHERNET-EXT-MIB for the watts of each port. On a Catalyst with
classic IOS the clients are read VLAN by VLAN, from CISCO-VTP-MIB's list, and the ports' VLANs from that MIB (trunks) and
CISCO-VLAN-MEMBERSHIP-MIB (access ports).

SNMPv2c with a small client of its own (GetBulk over UDP, no package needed). The community travels in clear text:
give the switch a read-only one that answers this host alone.
"""

import functools
import logging
import os
import random
import re
import socket
import time

import backend
import iosxe_sfp
import polled
import portcfg
import uplink
from cisco_lagmirror import annotate
from polled import PolledBackend

log = logging.getLogger("dragoman.snmp")

TIMEOUT, TRIES, BULK = 3, 3, 25
MAX_ROWS = 20000       # of one table: a switch that never ends a walk must not hold the agent
# Seconds for all tables of one read. TIMEOUT counts for one packet, so a switch that sends a row at a time could hold the agent for
# hours. A switch with 52 ports, PoE, neighbours and 2000 clients takes 270 packets, so each may take half a second. And it is less than
# HEARTBEAT_MAX_AGE (300), after which the agent counts as stuck. The MAC table is cut at the half: anybody can fill it.
READ_TIME = 240
READ_EVERY = 20
ETHERNET = (6, 117)    # ifType ethernetCsmacd, gigabitEthernet

IF, IFX = "1.3.6.1.2.1.2.2.1", "1.3.6.1.2.1.31.1.1.1"
D1D, D1Q, LLDP = "1.3.6.1.2.1.17", "1.3.6.1.2.1.17.7.1.4", "1.0.8802.1.1.2.1"
UPTIME = "1.3.6.1.2.1.1.3"
OBJECT, CISCO = "1.3.6.1.2.1.1.2", "1.3.6.1.4.1.9."     # sysObjectID, and what a Cisco switch's starts with
EXTRA_RETRY = 600       # seconds before a table the switch has never answered for is asked for again
# Which aggregation a port is in, by ifIndex: dot3adAggPortAttachedAggID, and for a Catalyst's static channels pagpGroupIfIndex. 0 or
# the port itself for none.
LAG_OF, GROUP = "1.2.840.10006.300.43.1.2.1.1.13", "1.3.6.1.4.1.9.9.98.1.1.1.1.8"
LACP_STATE, PARTNER = "1.2.840.10006.300.43.1.2.1.1.21", "1.2.840.10006.300.43.1.1.1.1.8"    # by port, by aggregation
BUNDLED = 0x1C         # LacpState: synchronization, collecting and distributing
ROUTE_HOP, ARP = "1.3.6.1.2.1.4.21.1.7", "1.3.6.1.2.1.4.22.1.2"    # ipRouteNextHop by destination, ipNetToMediaPhysAddress
GATEWAY_EVERY = 600     # seconds between looks at the switch's default route
VTP_VLANS = "1.3.6.1.4.1.9.9.46.1.3.1.1"     # vtpVlanEntry, by VTP domain and VLAN: .2 state, .3 type
TRUNK = "1.3.6.1.4.1.9.9.46.1.6.1.1"         # vlanTrunkPortEntry, by ifIndex
TRUNK_VLANS = (4, 17, 18, 19)                # its columns with the allowed VLANs, 1024 in each
ACCESS_VLAN, VOICE_VLAN = "1.3.6.1.4.1.9.9.68.1.2.2.1.2", "1.3.6.1.4.1.9.9.68.1.5.1.1.1"   # vmVlan, vmVoiceVlanId, by ifIndex
VLAN_BUDGET, VLAN_RETRY = 5, 600   # seconds: for the VLANs of one read, and before asking one that failed again
# PoE: both port tables have the same index, "group.port"
PSE, MAIN_PSE = "1.3.6.1.2.1.105.1.1.1", "1.3.6.1.2.1.105.1.3.1.1"            # pethPsePortEntry, pethMainPseEntry
CISCO_PSE, CISCO_MAIN = "1.3.6.1.4.1.9.9.402.1.2.1", "1.3.6.1.4.1.9.9.402.1.3.1"   # cpeExtPsePortEntry, cpeExtMainPseEntry
CISCO_CPU, CISCO_MEM = "1.3.6.1.4.1.9.9.109.1.1.1.1", "1.3.6.1.4.1.9.9.48.1.1.1"   # cpmCPUTotalEntry, ciscoMemoryPoolEntry
ARUBA1930_OID = "1.3.6.1.4.1.11.2.3.7.11.200"
ARUBA_PSE = "1.3.6.1.4.1.11.2.108.1.1"     # re-rooted rlPethPsePortEntry: .5 drawn mW, .6 max mW
POE_COLUMNS = {
    "admin": f"{PSE}.3", "detect": f"{PSE}.6", "class": f"{PSE}.10",
    "enable": f"{CISCO_PSE}.1", "max": f"{CISCO_PSE}.6", "drawn": f"{CISCO_PSE}.9", "entity": f"{CISCO_PSE}.11"}
ALIAS = "1.3.6.1.2.1.47.1.3.2.1.2"     # entAliasMappingIdentifier, by entity and logical entity: "ifIndex.N" of a port
AF_MOST = 15400        # mW, the most an 802.3af port gives
PORT_COLUMNS = {
    "descr": f"{IF}.2", "type": f"{IF}.3", "admin": f"{IF}.7", "oper": f"{IF}.8", "speed": f"{IFX}.15",
    "name": f"{IFX}.1", "alias": f"{IFX}.18"}
COUNTERS = {
    "rx_bytes": (f"{IFX}.6", f"{IF}.10"), "tx_bytes": (f"{IFX}.10", f"{IF}.16"),   # 64-bit, else 32-bit
    "rx_unicast": (f"{IFX}.7", f"{IF}.11"), "tx_unicast": (f"{IFX}.11", f"{IF}.17"),
    "rx_multicast": (f"{IFX}.8", f"{IFX}.2"), "tx_multicast": (f"{IFX}.12", f"{IFX}.4"),
    "rx_broadcast": (f"{IFX}.9", f"{IFX}.3"), "tx_broadcast": (f"{IFX}.13", f"{IFX}.5"),
    "rx_dropped": (f"{IF}.13",), "tx_dropped": (f"{IF}.19",), "rx_errors": (f"{IF}.14",), "tx_errors": (f"{IF}.20",)}
STP_STATES = {1: "disabled", 2: "discarding", 3: "discarding", 4: "learning", 5: "forwarding", 6: "disabled"}


class SnmpError(ValueError):
    """The switch answered something that is not the SNMP answer asked for."""


class NoVlans(SnmpError, polled.NotCompared):
    """The switch has none of the VLAN tables this backend knows."""


# --- BER ------------------------------------------------------------------------------------------------------------

def tlv(tag, body):
    n = len(body)
    size = bytes([n]) if n < 128 else (lambda b: bytes([0x80 | len(b)]) + b)(n.to_bytes((n.bit_length() + 7) // 8))
    return bytes([tag]) + size + body


def ber_int(n):
    return tlv(2, n.to_bytes(n.bit_length() // 8 + 1, signed=True))


def ber_oid(oid):
    first, second, *rest = map(int, oid.split("."))
    out = bytearray()
    for n in (first * 40 + second, *rest):
        part = [n & 0x7F]
        while n := n >> 7:
            part.append(0x80 | n & 0x7F)
        out += bytes(reversed(part))
    return tlv(6, bytes(out))


def read_tlv(data, at):
    """(tag, value, position after it). Raises SnmpError for a value that runs past the data."""
    try:
        tag, size, at = data[at], data[at + 1], at + 2
        if size & 0x80:
            n = size & 0x7F
            size, at = int.from_bytes(data[at:at + n]), at + n
    except IndexError:
        raise SnmpError("answer cut short") from None
    if at + size > len(data):
        raise SnmpError("answer cut short")
    return tag, data[at:at + size], at + size


def items(data):
    at = 0
    while at < len(data):
        tag, value, at = read_tlv(data, at)
        yield tag, value


def text_oid(raw):
    out, n = [], 0
    for b in raw:
        n = n << 7 | b & 0x7F
        if not b & 0x80:
            out.append(n)
            n = 0
    if not out:
        raise SnmpError("empty OID")
    first = min(out[0] // 40, 2)
    return ".".join(map(str, [first, out[0] - 40 * first, *out[1:]]))


def value(tag, raw):
    """int for the number types, bytes for strings, None for "no such object" and "end of the MIB". The longest number SNMP has is
    Counter64, nine bytes with its sign: a longer one is an SnmpError, since a number of thousands of digits cannot be sent on."""
    if tag in (2, 0x41, 0x42, 0x43, 0x46) and len(raw) > 9:
        raise SnmpError(f"a number of {len(raw)} bytes")
    if tag == 2:
        return int.from_bytes(raw, signed=True)
    if tag in (0x41, 0x42, 0x43, 0x46):   # Counter32, Gauge32, TimeTicks, Counter64
        return int.from_bytes(raw)
    return None if tag in (5, 0x80, 0x81, 0x82) else raw


def request(community, number, oids, bulk):
    names = b"".join(tlv(0x30, ber_oid(o) + tlv(5, b"")) for o in oids)
    pdu = tlv(0xA5, ber_int(number) + ber_int(0) + ber_int(bulk) + tlv(0x30, names))
    return tlv(0x30, ber_int(1) + tlv(4, community.encode()) + pdu)


def response(data, number):
    """[(OID, value)] of the answer to request `number`; None for anything else. Anybody can send a packet with the switch's address
    as its source: one without the number must not end the wait for the real answer."""
    try:
        tag, body, _ = read_tlv(data, 0)
        parts = list(items(body))
        if tag != 0x30 or len(parts) != 3 or parts[2][0] != 0xA2:
            return None
        pdu = list(items(parts[2][1]))
        if len(pdu) != 4 or value(*pdu[0]) != number:
            return None
    except SnmpError:
        return None
    if value(*pdu[1]):
        raise SnmpError(f"SNMP error {value(*pdu[1])}")
    out = []
    for _, bind in items(pdu[3][1]):
        pair = list(items(bind))
        if len(pair) != 2:
            raise SnmpError("odd variable in the answer")
        out.append((text_oid(pair[0][1]), value(*pair[1])))
    return out


class Client:
    def __init__(self, host, port, community):
        self.address, self.community = (host, port), community
        self._sock = self._peer = None         # the socket, and the switch's address as its answers have it
        self.end, self.late = None, False      # when the read under way has to be over; whether a table was cut for that

    def _socket(self):
        """One socket for all reads, so the requests keep their source port (a NAT in between drops fewer of them). It is not connected:
        a connected one takes an ICMP "port unreachable" from any sender for the switch's word, and anybody who knows the two addresses can
        send those, without seeing the traffic. So a port where nothing listens is no answer, like a switch that is off."""
        if self._sock is None:
            self._peer = (socket.gethostbyname(self.address[0]), self.address[1])
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        return self._sock

    def _reset_socket(self):
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _ask(self, oid):
        number = random.randrange(1, 1 << 31)
        for _ in range(TRIES):
            sock = self._socket()
            try:
                sock.sendto(request(self.community, number, [oid], BULK), self._peer)
                end = time.monotonic() + TIMEOUT
                while (left := end - time.monotonic()) > 0:
                    sock.settimeout(left)
                    try:
                        data, sender = sock.recvfrom(65535)
                    except TimeoutError:
                        self._reset_socket()
                        break
                    if sender == self._peer and (got := response(data, number)) is not None:
                        return got
            except OSError:
                self._reset_socket()
        raise ConnectionError("no SNMP answer (address, community, or the switch's SNMP access list)")

    def walk(self, column, cut=False):
        """{index: value} of one table column; {} when the switch does not have it. More than MAX_ROWS rows, or no end in
        time, are an error, or with `cut` the end of it: the rows read until then are returned."""
        out, at, end = {}, column, (self.end or time.monotonic() + READ_TIME) - (READ_TIME / 2 if cut else 0)
        while True:
            if time.monotonic() > end:
                if cut:
                    self.late = True
                    return out
                raise TimeoutError(f"the switch's tables take longer than {READ_TIME} s")
            got = self._ask(at)
            if not got:
                raise SnmpError(f"{column}: an answer with nothing in it")
            for oid, v in got:
                if v is None or not oid.startswith(column + ".") or oid[len(column) + 1:] in out:
                    return out
                out[oid[len(column) + 1:]] = v
                at = oid
            if len(out) > MAX_ROWS:
                if cut:
                    return out
                raise SnmpError(f"{column} has more than {MAX_ROWS} rows")


def in_time(read):
    """A backend's method whose walks, taken together, have READ_TIME seconds. A table with values of another type than its MIB says is
    an SnmpError too, so that a push whose check reads one gets to its undo."""
    @functools.wraps(read)
    def run(self, *args):
        if self.client.end:         # part of a longer read
            return read(self, *args)
        self.client.end, self.client.late = time.monotonic() + READ_TIME, False
        try:
            return read(self, *args)
        except (AttributeError, LookupError, TypeError, OverflowError) as exc:
            raise SnmpError(f"a table is not as its MIB says ({type(exc).__name__}: {exc})") from None
        finally:
            self.client.end = None
    return run


# --- meaning --------------------------------------------------------------------------------------------------------

def label(raw):
    return raw.decode("utf-8", "replace").strip("\0 ") if isinstance(raw, bytes) else ""


def ports_in(bitmap):
    """The bridge port numbers set in a PortList: the first bit is port 1."""
    return {i * 8 + bit + 1 for i, byte in enumerate(bitmap or b"") for bit in range(8) if byte & 0x80 >> bit}


def has_port(bitmap, port):
    """Whether a PortList has the bit of one bridge port."""
    at, bit = divmod(port - 1, 8)
    return port > 0 and at < len(bitmap or b"") and bool(bitmap[at] & 0x80 >> bit)


def mac(numbers):
    return ":".join(f"{int(n):02x}" for n in numbers)


def chassis_mac(kind, raw):
    """The neighbour's MAC address, or None. Netgear's GS348T gives it as text ("02:00:...", subtype 7)."""
    if kind == 4 and len(raw) == 6:
        return mac(raw).upper()
    text = label(raw).replace("-", ":")
    return text.upper() if re.fullmatch(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", text) else None


def remote_port(port_id):
    """The port number a neighbour's LLDP port id names: "Port 7" or "7", else None (e.g. "Fa0/46", a MAC)."""
    m = re.fullmatch(r"(?:Port\s+)?([1-9][0-9]{0,3})", port_id or "")
    return int(m.group(1)) if m and int(m.group(1)) <= 1024 else None


def pick(ifs, spec):
    """The ifIndexes of the mapped ports, in order: "auto" is every Ethernet interface but a Catalyst's management port
    (Fa0; its switch ports have a slash in the name) and VLAN interfaces, which a TP-Link says are Ethernet too
    ("Vlan-interface1"), else a list like "1-24,49"."""
    if spec == "auto":
        return [i for i in sorted(ifs["type"], key=int)
                if ifs["type"][i] in ETHERNET and
                not re.match(r"Fa0$|vlan", label(ifs["name"].get(i)) or label(ifs.get("descr", {}).get(i)), re.I)]
    out = []
    for part in spec.split(","):
        lo, _, hi = part.strip().partition("-")
        out += [str(n) for n in range(int(lo), int(hi or lo) + 1)]
    return out


def read_counters(walk):
    """Prefer each 64-bit IF-MIB counter column to its 32-bit counterpart."""
    return {key: next((t for t in map(walk, columns) if t), {}) for key, columns in COUNTERS.items()}


def cisco_stats(walk):
    """CPU and Processor memory of a Cisco switch, when CISCO-PROCESS-MIB and CISCO-MEMORY-POOL-MIB answer."""
    out = {}
    cpu = walk(f"{CISCO_CPU}.8")         # cpmCPUTotal5minRev
    values = [v for v in cpu.values() if isinstance(v, int) and 0 <= v <= 100]
    if values:
        out["cpu"] = str(max(values))
    names, used, free = (walk(f"{CISCO_MEM}.{n}") for n in (2, 5, 6))
    for key in sorted(names, key=lambda k: int(k) if str(k).isdigit() else 0):
        if label(names[key]).lower() != "processor":
            continue
        u, f = used.get(key), free.get(key)
        if isinstance(u, int) and isinstance(f, int) and u + f > 0:
            out.update(mem_total=u + f, mem_used=u)
        break
    return out


def bridge_macs(client, base, note_cut=None):
    """Learned MACs by ifIndex and whether the switch supplied a Q-BRIDGE table."""
    out = {}
    table = client.walk(f"{D1D}.7.1.2.2.1.2", cut=True)      # index: filtering database, then the MAC
    plain = {} if table else client.walk(f"{D1D}.4.3.1.2", cut=True)
    kind = client.walk(f"{D1D}.7.1.2.2.1.3" if table else f"{D1D}.4.3.1.3", cut=True)
    if note_cut:
        note_cut(table or plain, client.late)
    databases = {str(v): int(k.rpartition(".")[2]) for k, v in client.walk(f"{D1Q}.2.1.3").items()} if table else {}
    for key, p in (table or plain).items():
        parts = key.split(".")
        if kind.get(key, 3) != 3 or p not in base or len(parts) < 6:   # 3: learned
            continue
        vid = databases.get(parts[0], int(parts[0])) if len(parts) == 7 else 1
        out.setdefault(base[p], []).append({"mac": mac(parts[-6:]), "vlan": vid, "static": False, "age": 0})
    return out, bool(table)


def vtp_vlans(walk):
    """{VLAN id: state} of a Catalyst's Ethernet VLANs (1002-1005 are none)."""
    kinds = walk(f"{VTP_VLANS}.3")
    return {int(k.rpartition(".")[2]): state for k, state in walk(f"{VTP_VLANS}.2").items() if kinds.get(k) == 1}


class VlanMacs:
    """Catalysts without Q-BRIDGE use the plain FDB for VLAN 1 and community@VLAN for the rest."""

    def __init__(self, client):
        self.client = client
        self._vlan_macs, self._vlan_at = {}, {}
        self._retry = 0

    def add_to(self, out, walk=None, read=None):
        """Longest unread first. What does not fit in VLAN_BUDGET waits until the next poll."""
        if self._retry > time.time():
            return
        try:
            vlans = {v for v, state in vtp_vlans(walk or self.client.walk).items() if state == 1 and 1 < v < 4095}
        except (OSError, SnmpError):
            if walk or self._vlan_at:   # The generic reader handles optional columns, or VTP worked before.
                raise
            self._retry = time.time() + VLAN_RETRY   # No VTP access should not hide VLAN 1.
            return
        self._vlan_macs = {v: m for v, m in self._vlan_macs.items() if v in vlans}
        self._vlan_at = {v: self._vlan_at.get(v, 0) for v in vlans}
        end = min(time.monotonic() + VLAN_BUDGET, self.client.end - READ_TIME / 2)
        for vid in sorted(vlans, key=lambda v: (self._vlan_at[v], v)):
            if self._vlan_at[vid] > time.time() or time.monotonic() > end:
                break
            try:
                self._vlan_macs[vid] = (read or self.table)(vid)
                self._vlan_at[vid] = time.time()
            except (OSError, SnmpError) as exc:
                self._vlan_macs.pop(vid, None)
                self._vlan_at[vid] = time.time() + VLAN_RETRY
                log.info("snmp: cannot read the clients of VLAN %d (%s); trying again in %d minutes", vid, exc,
                         VLAN_RETRY // 60)
        for found in self._vlan_macs.values():
            for i, entries in found.items():
                out.setdefault(i, []).extend(entries)

    def table(self, vid, note_cut=None):
        """The bridge port numbers, too, are local to this VLAN."""
        client = Client(*self.client.address, f"{self.client.community}@{vid}")
        client.end = self.client.end
        try:
            found = client.walk(f"{D1D}.4.3.1.2", cut=True)
            if note_cut:
                note_cut(found, client.late, vid)
            if not found:
                return {}
            kind, base = client.walk(f"{D1D}.4.3.1.3", cut=True), client.walk(f"{D1D}.1.4.1.2")
        finally:
            client._reset_socket()
        out = {}
        for key, p in found.items():
            if kind.get(key, 3) == 3 and str(p) in base:
                out.setdefault(str(base[str(p)]), []).append(
                    {"mac": mac(key.split(".")[-6:]), "vlan": vid, "static": False, "age": 0})
        return out


def lldp_row(idx, chassis_id, port, descr):
    """The shared LLDP fields once a backend has mapped the local port."""
    printable = all(32 <= b < 127 for b in port)
    return {"chassis_id": chassis_id, "is_wired": True, "local_port_idx": idx,
            "local_port_name": f"Port {idx}", "port_descr": label(descr),
            "port_id": port.decode() if printable else mac(port)}


def poe_rows(tables, ports, base, entities):
    """{UniFi port: index in the PoE tables}, or {} when the switch does not say which port a row is.

    Cisco names the hardware of each row, and ENTITY-MIB its interface. The standard table only has a number: it is taken as
    the ifIndex, or as the bridge port when the numbers run from 1 without a gap. The order of the rows proves nothing."""
    keys = {**tables["admin"], **tables["enable"]}
    index = {i: n for n, i in enumerate(ports, start=1)}
    if any(tables["entity"].values()):
        found = {index.get(entities.get(e)): k for k, e in tables["entity"].items() if k in keys}
    else:
        number = {k: k.rpartition(".")[2] for k in keys}
        if set(number.values()) <= set(index) and len(set(number.values())) == len(number):
            found = {index[n]: k for k, n in number.items()}
        elif sorted(map(int, number.values())) == list(range(1, len(keys) + 1)):
            found = {index.get(base.get(int(n))): k for k, n in number.items()}
        else:
            found = {}
    found.pop(None, None)
    return found


def vlans_of(tables, ports, end=None):
    """({bridge port: {VLAN ids}}, {bridge port: {VLAN ids sent untagged}}, all VLAN ids) for the bridge ports `ports`, from the
    static VLAN table, or the current one where a switch has no static table. The switch says how long a port list is and how
    many there are: only the bits of `ports` are looked at, and after `end` (time.monotonic()) it is a TimeoutError."""
    egress, untagged = tables["egress"], tables["untagged"]
    if not egress:   # indexed by a time filter and the VLAN id
        egress = {k.rpartition(".")[2]: v for k, v in tables["egress_now"].items()}
        untagged = {k.rpartition(".")[2]: v for k, v in tables["untagged_now"].items()}
    member, plain = {p: set() for p in ports}, {p: set() for p in ports}
    for vid, bitmap in egress.items():
        if end and time.monotonic() > end:
            raise TimeoutError(f"the switch's tables take longer than {READ_TIME} s")
        for p in ports:
            if has_port(bitmap, p):
                member[p].add(int(vid))
                if has_port(untagged.get(vid), p):
                    plain[p].add(int(vid))
    return member, plain, {int(v) for v in egress}


def allowed_on(bitmaps):
    """The VLAN ids a trunk allows, from the TRUNK_VLANS columns: in each the first bit is VLAN 0, 1024, 2048 or 3072, and what a
    switch sends after its 1024 bits is not looked at."""
    return {n * 1024 + bit - 1 for n, bitmap in enumerate(bitmaps) for bit in ports_in((bitmap or b"")[:128])} & set(range(1, 4095))


def every_vlan(allowed, vlans):
    """Whether a trunk allows all VLANs, IOS's default, and not just each of `vlans`, those that exist."""
    return allowed >= set(range(1, 1002)) | vlans


class SnmpBackend(PolledBackend):
    label, docs = "snmp", "docs/snmp.md"
    read_only, read_every = True, READ_EVERY
    features = frozenset({"device-ssh"})

    def __init__(self, state_dir, mac=None, apply=False):
        self.spec = os.environ.get("SNMP_PORTS", "auto")
        self.sfp = iosxe_sfp.from_env(os.environ)
        super().__init__(state_dir, mac, os.environ["SNMP_HOST"], [], int(os.environ.get("SNMP_UPLINK", "0") or 0),
                         apply, False, "")
        self.client = Client(self.host, int(os.environ.get("SNMP_PORT", "161")), os.environ["SNMP_COMMUNITY"])
        self._ifs = {}
        self._gateway_at = 0
        self._cisco, self._answered, self._silent = None, set(), {}      # _extra()'s: tables that answered, {table: when to ask again}
        self._vlan_macs = VlanMacs(self.client)
        self._cut = set()        # the VLANs whose MAC table was too long to read whole, None for the table of all
        self.poe = os.environ.get("SNMP_POE", "0") == "1"
        self._poe_keys = {}      # {UniFi port: its index in the PoE tables}
        self._poe, self._poe_plus, self._budget, self._poe_said = {}, False, 0, None

    def _extra(self, column):
        """walk() of a table the ports can be shown without. Some switches drop a request for a table they do not have instead of saying
        so: such a table counts as empty. One that has answered before is a failed read, as any other."""
        if self._silent.get(column, 0) > time.time():
            return {}
        try:
            found = self.client.walk(column)
        except ConnectionError:
            if column in self._answered:
                raise
            if column not in self._silent:
                log.info("snmp: %s does not answer for the table %s; going on without it", self.host, column)
            self._silent[column] = time.time() + EXTRA_RETRY
            return {}
        self._answered.add(column)
        self._silent.pop(column, None)
        return found

    def _is_cisco(self):
        """Whether to ask for Cisco's own tables: not when the switch says that it is another vendor's."""
        if self._cisco is None:
            oid = next(iter(self._extra(OBJECT).values()), None)
            if not isinstance(oid, bytes) or not oid:
                return True
            self._cisco = text_oid(oid).startswith(CISCO)
        return self._cisco

    @in_time
    def _ports(self):
        """Log the map once. Recheck an explicit IOS XE map on every read."""
        ifs = {k: self.client.walk(oid) for k, oid in PORT_COLUMNS.items()}
        if not ifs["type"]:
            raise SnmpError("no interface table (IF-MIB)")
        if self.sfp:
            try:
                self.sfp.validate(ifs)
            except ValueError as exc:
                raise SnmpError(str(exc)) from None
            if self.ports and tuple(self.ports) != self.sfp.indices:
                raise SnmpError("SNMP_PORTS: changed IOS XE map")
        if not self.ports:
            found = list(self.sfp.indices) if self.sfp else [i for i in pick(ifs, self.spec) if i in ifs["type"]]
            if not found:
                raise SnmpError(f"no interface matches SNMP_PORTS={self.spec}")
            self.ports = found
            for idx, i in enumerate(found, start=1):
                log.info("snmp: UniFi port %d is interface %s (%s)", idx, i, label(ifs["name"].get(i)) or
                         label(ifs["descr"].get(i)))
        self._ifs = ifs
        return ifs

    def _bridge(self):
        """{bridge port number: ifIndex}; the same number where the switch has no such table."""
        return {int(p): str(i) for p, i in self.client.walk(f"{D1D}.1.4.1.2").items()} or \
            {int(i): i for i in self.ports}

    @in_time
    def read_state(self):
        ifs, base = self._ports(), self._bridge()
        counters = read_counters(self.client.walk)
        macs, channels = self._macs(base), self._channels()
        for agg, members in channels.items():       # what is behind an aggregation is shown on its first port with a link
            first = next((n for n in members if ifs["oper"].get(self.ports[n - 1]) == 1), members[0])
            macs.setdefault(self.ports[first - 1], []).extend(macs.get(agg, []))
        in_channel = {n: agg for agg, members in channels.items() for n in members}
        state, cost = self.client.walk(f"{D1D}.2.15.1.3"), self.client.walk(f"{D1D}.2.15.1.5")
        port_of, root = {i: p for p, i in base.items()}, next(iter(self.client.walk(f"{D1D}.2.7").values()), 0)
        rows = []
        for idx, i in enumerate(self.ports, start=1):
            up, name = ifs["oper"].get(i) == 1, label(ifs["name"].get(i)) or label(ifs["descr"].get(i))
            mbps, p = ifs["speed"].get(i, 0), port_of.get(i) or port_of.get(in_channel.get(idx), 0)    # its spanning tree is the channel's
            sfp = idx > self.sfp.copper if self.sfp else mbps >= 10000 or bool(re.search(r"sfp|ten|xg|10g", name, re.I))
            c = {k: t[i] for k, t in counters.items() if i in t}
            for way in ("rx", "tx"):
                if f"{way}_unicast" in c:
                    c[f"{way}_packets"] = c.pop(f"{way}_unicast") + c.get(f"{way}_multicast", 0) + \
                        c.get(f"{way}_broadcast", 0)
            s = STP_STATES.get(state.get(str(p)))
            role = None if s in (None, "disabled") else "root" if p == root else "designated" if s == "forwarding" \
                else "alternate"
            row = polled.row(idx, name, up, mbps, sfp, True, ifs["admin"].get(i) != 2, macs.get(i, []), c,
                             **polled.stp_fields(role, s, cost.get(str(p), 0), False, up))
            if self.sfp and sfp and name.startswith("Gi"):
                row.update(media="SFP", speed_caps=iosxe_sfp.SFP_1G_CAPS)
            rows.append(row)
        self._show_channels(rows, channels)
        if self.poe:
            self._read_poe(base)
        kind, own = (next(iter(self._extra(f"{LLDP}.3.{n}").values()), None) for n in (1, 2))
        self.chassis = (chassis_mac(kind, own) or "").lower() or self.chassis
        if not self.uplink:
            self._read_gateway()
        ticks = next(iter(self.client.walk(UPTIME).values()), None)
        system = {} if ticks is None else {"uptime": ticks // 100}
        if self._is_cisco():
            system.update(cisco_stats(self._extra))
        return rows, system, self._neighbours(ifs, base), {}

    def _channels(self):
        """{ifIndex of an aggregation: [its UniFi ports]}. A switch may give each port in none an aggregation of its own: such a one
        has one port, and is not shown as one."""
        found = {}
        for table in (self._extra(LAG_OF), self._extra(GROUP) if self._is_cisco() else {}):
            for n, i in enumerate(self.ports, start=1):
                agg = str(table.get(i, 0))
                if agg not in ("0", i) and agg not in self.ports:
                    found.setdefault(agg, set()).add(n)
        return {agg: sorted(members) for agg, members in sorted(found.items(), key=lambda x: int(x[0]))}

    def _show_channels(self, rows, channels):
        shown = {k: v for k, v in channels.items() if len(v) > 1}
        if not shown:
            return
        states, partners, live = self._extra(LACP_STATE), self._extra(PARTNER), {}
        for lag, (agg, members) in enumerate(shown.items(), start=1):
            said = {n: states[self.ports[n - 1]] for n in members if states.get(self.ports[n - 1])}
            partner = partners.get(agg)
            if said:        # LACP, not a static channel
                live[lag] = {"bundled": {n for n, s in said.items() if s[0] & BUNDLED == BUNDLED},
                             "partner": mac(partner) if partner and len(partner) == 6 and any(partner) else None}
        annotate(rows, dict(enumerate(shown.values(), start=1)), live)

    # --- PoE ----------------------------------------------------------------------------------------------------------
    def _read_poe(self, base):
        cisco = self._is_cisco()
        tables = {k: self._extra(oid) if cisco or not oid.startswith(CISCO) else {} for k, oid in POE_COLUMNS.items()}
        if not tables["drawn"]:
            sys_oid = self._extra("1.3.6.1.2.1.1.2").get("0")
            if isinstance(sys_oid, bytes) and sys_oid and text_oid(sys_oid) == ARUBA1930_OID:
                tables["drawn"] = self._extra(f"{ARUBA_PSE}.5")
                tables["max"] = self._extra(f"{ARUBA_PSE}.6")
        keys = {**tables["admin"], **tables["enable"]}
        entities = {}
        if any(tables["entity"].values()):
            for key, row in self._extra(ALIAS).items():
                oid = text_oid(row) if isinstance(row, bytes) and row else ""
                if oid.startswith(f"{IF}.1."):
                    entities[int(key.split(".")[0])] = oid.rpartition(".")[2]
        found = poe_rows(tables, self.ports, base, entities)
        if self.sfp:
            found = {n: key for n, key in found.items() if n <= self.sfp.copper}
        said = "the switch reports no PoE ports" if not keys else \
            f"{len(found)} of the switch's {len(keys)} PoE ports matched to UniFi ports"
        if said != self._poe_said:
            self._poe_said = said
            log.info("snmp: PoE: %s", said)
        self._poe_keys = found
        self._poe = {n: self._reading(tables, k) for n, k in found.items()}
        self._poe_plus = any(mw > AF_MOST for k in ("max", "drawn") for mw in tables[k].values())
        watts = sum(self._extra(f"{MAIN_PSE}.2").values())
        if not watts and cisco:   # Cisco's own table, in mW: used and remaining
            watts = sum(sum(self._extra(f"{CISCO_MAIN}.{c}").values()) for c in (4, 5)) // 1000
        self._budget = watts

    @staticmethod
    def _reading(tables, key):
        """One port. A device that was only detected, or refused, is not powered."""
        watts = tables["drawn"].get(key, 0) / 1000
        detect = tables["detect"].get(key)
        on = detect == 3 if detect is not None else watts > 0       # 3: deliveringPower
        off = tables["admin"].get(key) == 2 or tables["enable"].get(key) == 4
        kind = tables["class"].get(key, 0)      # 1 is class 0
        return {"poe_mode": "off" if off else "auto", "poe_enable": on, "poe_good": on,
                "poe_class": f"Class {kind - 1}" if on and kind else "Unknown", "poe_power": f"{watts if on else 0:.2f}"}

    def poe_ports(self):
        return dict.fromkeys(self._poe, backend.POE_8023AF | (backend.POE_8023AT if self._poe_plus else 0))

    def poe_budget(self):
        return self._budget if self._poe else 0

    def poe_status(self):
        return self._poe

    def _note_cut(self, table, late, vid=None):
        """Log a MAC table that walk() cut, for its length or because it was `late`, once until it fits again."""
        if len(table) <= MAX_ROWS and not late:
            self._cut.discard(vid)
        elif vid not in self._cut:
            self._cut.add(vid)
            log.info("snmp: the MAC table of %s%s %s; the clients after those are not shown", self.host,
                     f" for VLAN {vid}" if vid else "", f"was not read in time, only {len(table)} entries" if late else
                     f"has more than {MAX_ROWS} entries")

    def _macs(self, base):
        """{ifIndex: MAC table entries} from the per-VLAN table, or the plain one. Any device can fill these tables with made-up
        addresses, so a long one is cut: it must not fail the read of the ports."""
        out, table = bridge_macs(self.client, base, self._note_cut)
        if not table and self._is_cisco():
            self._vlan_macs.add_to(out, self._extra, self._vlan_table)
        return out

    def _vlan_table(self, vid):
        return self._vlan_macs.table(vid, self._note_cut)

    def _read_gateway(self):
        """The router's MAC: the next hop of the switch's default route, in its ARP table. Many switches have neither."""
        if time.time() - self._gateway_at < GATEWAY_EVERY:
            return
        self._gateway_at, self.gateways = time.time(), ()
        try:
            hop = self.client.walk(f"{ROUTE_HOP}.0.0.0").get("0")
            if hop and len(hop) == 4 and any(hop):
                want = "." + ".".join(map(str, hop))
                self.gateways = tuple(mac(raw) for key, raw in self.client.walk(ARP).items() if key.endswith(want) and len(raw) == 6)
        except (OSError, SnmpError) as exc:
            log.info("snmp: cannot read the switch's default route (%s)", exc)

    def _neighbours(self, ifs, base):
        """Match LLDP by local interface name. Only generic maps fall back to ifIndex or bridge port."""
        self.uplink_remote_port = None
        chassis = self.client.walk(f"{LLDP}.4.1.1.5")
        enabled, self.kinds = self._extra(f"{LLDP}.4.1.1.12") if chassis and not self.uplink else {}, {}
        if not chassis:
            return []
        kinds, remote = self.client.walk(f"{LLDP}.4.1.1.4"), self.client.walk(f"{LLDP}.4.1.1.7")
        local, descr = self.client.walk(f"{LLDP}.3.7.1.3"), self.client.walk(f"{LLDP}.4.1.1.8")
        named = {label(ifs[k].get(i)): i for k in ("descr", "name") for i in self.ports if label(ifs[k].get(i))}
        out = []
        for key, raw in chassis.items():
            number = key.split(".")[1]
            i = named.get(label(local.get(number)))
            if not i and not self.sfp:    # an unmapped IOS XE name may be a management port or the unused alias of a cage
                i = number if number in self.ports else base.get(int(number))
            if i in self.ports and (found := uplink.kind(enabled.get(key))):
                self.kinds[self.ports.index(i) + 1] = found
            chassis_id = chassis_mac(kinds.get(key), raw)
            if chassis_id is None or i not in self.ports:
                continue
            out.append(lldp_row(self.ports.index(i) + 1, chassis_id, remote.get(key, b""), descr.get(key)))
        # The neighbour on the uplink port names the port it is on: "Port 7" or "7". The controller uses it
        # for the parent's port in the topology (if_table's uplink_remote_port). Two neighbours on that port
        # (e.g. a phone behind a phone) may disagree or name no port, so then no port is reported.
        uplink_ids = [n["port_id"] for n in out if n["local_port_idx"] == self.uplink]
        if len(uplink_ids) == 1:
            self.uplink_remote_port = remote_port(uplink_ids[0])
        return out

    @in_time
    def read_config(self):
        ifs, base = self._ports(), self._bridge()
        tables = {"egress": f"{D1Q}.3.1.2", "untagged": f"{D1Q}.3.1.4", "egress_now": f"{D1Q}.2.1.4",
                  "untagged_now": f"{D1Q}.2.1.5"}
        tables = {k: self.client.walk(oid) for k, oid in tables.items()}
        pvid, port_of = self.client.walk(f"{D1Q}.5.1.1"), {i: p for p, i in base.items()}
        member, plain, vlans = vlans_of(tables, [port_of[i] for i in self.ports if i in port_of], self.client.end)
        if not vlans or not pvid:
            if not self._is_cisco():
                raise NoVlans("the switch does not report its VLANs (Q-BRIDGE-MIB), so they are not compared")
            return self._cisco_config(ifs)
        ports = {}
        for idx, i in enumerate(self.ports, start=1):
            p = port_of.get(i)
            if p is None:
                ports[idx] = portcfg.Port(odd="not a bridge port (in a link aggregation, or routed)")
                continue
            native = pvid.get(str(p), 1)
            also = sorted(plain[p] - {native})
            ports[idx] = portcfg.Port(
                enabled=ifs["admin"].get(i) != 2, name=portcfg.clean_name(label(ifs["alias"].get(i))),
                native=native if native in plain[p] else None, tagged=frozenset(member[p] - plain[p]),
                odd=f"also untagged in VLAN {also}" if also else "")
        return portcfg.Config(ports, frozenset(vlans))

    def _cisco_config(self, ifs):
        """read_config() for a Catalyst without Q-BRIDGE-MIB's VLAN tables."""
        vlans, access = set(vtp_vlans(self.client.walk)), self.client.walk(ACCESS_VLAN)
        mode, now = self.client.walk(f"{TRUNK}.13"), self.client.walk(f"{TRUNK}.14")
        if not vlans or not (access or mode):
            raise NoVlans("the switch does not report its VLANs (Q-BRIDGE-MIB or Cisco's own tables), so they are not compared")
        native, voice = self.client.walk(f"{TRUNK}.5"), self.client.walk(VOICE_VLAN)
        columns = [self.client.walk(f"{TRUNK}.{n}") for n in TRUNK_VLANS]
        ports = {}
        for idx, i in enumerate(self.ports, start=1):
            port = portcfg.Port(enabled=ifs["admin"].get(i) != 2, name=portcfg.clean_name(label(ifs["alias"].get(i))))
            if now.get(i) == 1 or mode.get(i) in (1, 5):     # a trunk now, or set to be one (without a link it is none now)
                allowed = allowed_on([c.get(i) for c in columns])
                own = native.get(i) if native.get(i) in allowed else None
                port = port._replace(native=own, tagged=portcfg.ALL if every_vlan(allowed, vlans) else frozenset(allowed & vlans - {own}))
            elif access.get(i):
                port = port._replace(native=access[i], tagged=frozenset({voice.get(i)} & set(range(1, 4095)) - {access[i]}))
            else:
                port = port._replace(odd="no VLAN reported (in a link aggregation, or routed)")
            ports[idx] = port
        return portcfg.Config(ports, frozenset(vlans))

    def fit(self, want, notes):
        """Standard MIBs do not say how a port's spanning tree is set up, so it is not compared."""
        return want._replace(ports={i: p._replace(edge="auto", guard=False, stp=True) for i, p in want.ports.items()},
                             priority=None)

    def _reconcile(self, drift=False):
        if not self.ports:   # the port map comes from the switch
            try:
                self._ports()
            except polled.ERRORS as exc:
                log.info("snmp: cannot read %s (%s)", self.host, exc)
                return None
        super()._reconcile(drift)
        return True   # nothing is ever sent, whatever the comparison said

    def push(self, want, live):
        raise AssertionError("the SNMP backend is read-only")
