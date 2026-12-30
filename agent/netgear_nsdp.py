"""Netgear ProSAFE Plus NSDP backend: GS108PEv2, GS116Ev2 and JGS516PE behind UniFi (docs/netgear-nsdp.md).

  read     NSDP v1 over UDP (host 63321 -> switch 63322): identity, link/speed (0x0c00), counters (0x1000),
           VLAN engine mode (0x2000), 802.1Q VLAN table (0x2800), PVIDs (0x3000), IGMP-used VLAN (0x6800),
           LAG state (0x8800, GS116Ev2/JGS516PE), port admin (0x9400, GS116Ev2/JGS516PE), and on patched GS116Ev2/JGS516PE firmware the
           read-only FDB table (0x0015, paged with a fresh auth-v2 token from 0x0017 each page; stock firmware
           answers TLV unsupported once, is not asked again, and mac_table stays empty)
  write    op=3 with credential TLV first: 0x000a XOR v1 (GS108PEv2) or 0x001a auth-v2 token from a fresh
           0x0017 salt (GS116Ev2); then one of 0x2800 (VLAN membership), 0x3000 (PVID), 0x2c00 (delete VLAN),
           or 0x9400 (port enable/disable, GS116Ev2 only)
  safety   require 802.1Q Advanced VLAN mode (mode 4); never change the VLAN mode, disable or re-PVID the
           uplink, or touch protected ports; widen VLANs, move PVIDs, narrow, then delete; confirm with a
           fresh readback and roll back to the previous raw state on mismatch; an authentication failure
           (0x0700/0x0d00/0x0e00) in answer to a write or an FDB page blocks every later write until the
           agent restarts

Reads are unauthenticated (except the optional patched-GS116Ev2/JGS516PE FDB TLV 0x0015, which authenticates each
page with a fresh auth-v2 token), and the switch does not enforce VLAN boundaries for NSDP. Keep the agent on the
management VLAN so its own credential-bearing writes stay there; it does not stop reads from other ports.
"""

from dataclasses import dataclass, field
import logging
import os
import re
import socket
import struct
import time
from typing import Optional

import polled
import portcfg
from polled import PolledBackend

log = logging.getLogger("dragoman.netgear_nsdp")

HOST_PORT = 63321
SWITCH_PORT = 63322
TIMEOUT = 1.0
READ_RETRIES = 2
CONFIRM = 20
READ_EVERY = 30
XOR_KEY = b"NtgrSmartSwitchRock"
HOST_MAC = bytes.fromhex("024e53445001")
SIGNATURE = b"NSDP"
END_MARKER = b"\xff\xff\x00\x00"

RESULT_OK = 0x0000
RESULT_VERSION = 0x0100
RESULT_COMMAND = 0x0200
RESULT_TLV = 0x0300
RESULT_LENGTH = 0x0400
RESULT_VALUE = 0x0500
RESULT_AUTH_REQUIRED = 0x0600
RESULT_PASSWORD = 0x0700
RESULT_TOKEN = 0x0d00
RESULT_LOCKOUT = 0x0e00
RESULT_DISABLED = 0x0f00

FDB_TAG = 0x0015
FDB_STALE_AFTER = 180  # seconds of failed FDB reads before the last MAC table is cleared
FDB_MAX_RECORDS = 6
FDB_PAGE_HEADER = struct.Struct(">HH")
FDB_RECORD = struct.Struct(">BBH6s")
FDB_MAX_PAGE_LEN = 4 + FDB_MAX_RECORDS * FDB_RECORD.size  # 64 bytes, the firmware handler buffer
FDB_END = 0xffff
FDB_MAX_ENTRIES = 0xffff
FDB_TIME = 30  # seconds for all pages of one FDB read; each request has its own timeout, and a page is two requests

RESULT_MESSAGES = {
    RESULT_OK: "OK",
    RESULT_VERSION: "protocol version not supported",
    RESULT_COMMAND: "TLV/command not supported in current state",
    RESULT_TLV: "TLV type not supported",
    RESULT_LENGTH: "TLV length error",
    RESULT_VALUE: "TLV value error",
    RESULT_AUTH_REQUIRED: "authentication TLV (0x001a) is required first",
    RESULT_PASSWORD: "wrong NSDP password",
    RESULT_TOKEN: "wrong NSDP auth-v2 token",
    RESULT_LOCKOUT: "NSDP authentication lockout",
    RESULT_DISABLED: "NSDP management disabled (enable Plus Utility)",
}

SPEED_MBPS = {0: 0, 1: 10, 2: 10, 3: 100, 4: 100, 5: 1000, 6: 10000}

# GS108PEv2 emits empty values for these tags as a bare 2-byte tag without a length field.
TYPE_ONLY_EMPTY_TAGS = frozenset({
    0x0009, 0x000a, 0x0010, 0x0011, 0x0012, 0x0800, 0x3c00, 0x4000, 0x4400, 0x4800,
    0x8000, 0x8400, 0x8800, 0x8c00,
})

IDENTITY_TAGS = (
    0x0001, 0x0004, 0x000d, 0x000e, 0x000c, 0x000f, 0x0014, 0x6000, 0x6400, 0x7400, 0x7800,
)


# --- pure NSDP codec -----------------------------------------------------------------------------------------------

def pack_header(op, seq, host_mac=HOST_MAC, switch_mac=b"\x00" * 6):
    """The 32-byte NSDP v1 header, big-endian."""
    if len(host_mac) != 6 or len(switch_mac) != 6:
        raise ValueError("NSDP host and switch MACs must be 6 bytes")
    if not 0 <= seq <= 0xffff:
        raise ValueError("NSDP sequence must fit in 16 bits")
    return struct.pack(">BBHH2s6s6sHH4s4s", 1, op, 0, 0, b"\x00\x00", host_mac, switch_mac,
                       0, seq, SIGNATURE, b"\x00\x00\x00\x00")


def parse_reply(data):
    """Decode the 32-byte NSDP header of `data` (a reply or request)."""
    if len(data) < 32:
        raise ValueError("NSDP message shorter than 32 bytes")
    version, op, result, blamed, _r1, host_mac, switch_mac, _r2, seq, signature, _r3 = \
        struct.unpack(">BBHH2s6s6sHH4s4s", data[:32])
    return {"version": version, "op": op, "result": result, "blamed": blamed,
            "host_mac": host_mac, "switch_mac": switch_mac, "seq": seq, "signature": signature}


def build_tlv(tag, value=b""):
    if not 0 <= tag <= 0xffff:
        raise ValueError("NSDP TLV tag must fit in 16 bits")
    value = bytes(value)
    if len(value) > 0xffff:
        raise ValueError("NSDP TLV value is too long")
    return struct.pack(">HH", tag, len(value)) + value


def parse_tlvs(body, type_only_tags=frozenset()):
    """Parse the TLVs after the NSDP header, both the GS108PEv2 type-only quirk and explicit lengths."""
    body = bytes(body)
    out, off, terminated = [], 0, False
    while len(body) - off >= 2:
        tag = struct.unpack(">H", body[off:off + 2])[0]
        off += 2
        if tag == 0xffff:
            if len(body) - off < 2:
                raise ValueError("truncated TLV")
            if body[off:off + 2] != b"\x00\x00":
                raise ValueError("missing NSDP end marker")
            terminated = True
            break
        if len(body) - off < 2:
            raise ValueError("truncated TLV")
        if tag in type_only_tags and body[off:off + 2] != b"\x00\x00":
            out.append((tag, b""))
            continue
        length = struct.unpack(">H", body[off:off + 2])[0]
        off += 2
        if off + length > len(body):
            raise ValueError("truncated TLV")
        out.append((tag, body[off:off + length]))
        off += length
    if not terminated:
        if off < len(body):
            raise ValueError("truncated TLV")
        raise ValueError("missing NSDP end marker")
    return out


def _password_bytes(password):
    if not isinstance(password, str):
        raise ValueError("NSDP password must be text")
    try:
        raw = password.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("NSDP password must be ASCII") from None
    if len(raw) > 19:
        raise ValueError("NSDP password must be at most 19 bytes")
    return raw


def xor_password(password):
    """GS108PEv2 v1 password TLV value: password XOR the repeating public key."""
    raw = _password_bytes(password)
    return bytes(c ^ XOR_KEY[i % len(XOR_KEY)] for i, c in enumerate(raw))


def auth_v2_token(password, mac, salt):
    """GS116Ev2 8-byte auth-v2 token from password, 6-byte switch MAC and 4-byte salt."""
    raw = _password_bytes(password)
    mac, salt = bytes(mac), bytes(salt)
    if len(mac) != 6:
        raise ValueError("auth-v2 switch MAC must be 6 bytes")
    if len(salt) != 4:
        raise ValueError("auth-v2 salt must be 4 bytes")
    k = raw + b"\x00" * (20 - len(raw))
    m = mac
    s = salt
    return bytes((
        k[0] ^ k[1] ^ k[2] ^ m[1] ^ m[5] ^ s[2] ^ s[3],
        k[3] ^ k[4] ^ k[5] ^ m[0] ^ m[4] ^ s[1] ^ s[3],
        k[6] ^ k[7] ^ k[8] ^ m[2] ^ m[3] ^ s[0] ^ s[2],
        k[9] ^ k[10] ^ k[11] ^ m[4] ^ m[5] ^ s[0] ^ s[1],
        k[12] ^ k[13] ^ k[14] ^ m[1] ^ m[5] ^ s[2] ^ s[3],
        k[15] ^ k[16] ^ k[17] ^ m[0] ^ m[4] ^ s[1] ^ s[3],
        k[18] ^ k[19] ^ k[0] ^ m[2] ^ m[3] ^ s[0] ^ s[2],
        k[1] ^ k[3] ^ k[5] ^ m[4] ^ m[5] ^ s[0] ^ s[1],
    ))


def bitmap_to_ports(bitmap):
    """MSB-first port bitmap bytes -> set of 1-based port numbers (port 1 = 0x80 of byte 0)."""
    out = set()
    for idx, byte in enumerate(bytes(bitmap)):
        for bit in range(8):
            if byte & (0x80 >> bit):
                out.add(idx * 8 + bit + 1)
    return out


def ports_to_bitmap(ports, port_count):
    """Set of 1-based port numbers -> MSB-first bitmap of ceil(port_count / 8) bytes."""
    if port_count < 1:
        raise ValueError("port count must be positive")
    out = bytearray((port_count + 7) // 8)
    for port in ports:
        if not isinstance(port, int) or not 1 <= port <= port_count:
            raise ValueError(f"port {port!r} is not in 1-{port_count}")
        idx = port - 1
        out[idx // 8] |= 0x80 >> (idx % 8)
    return bytes(out)


def decode_link(records, ports):
    """Decode 0x0c00 records [port][speed code][flow byte], exactly ports 1..N."""
    if len(records) != ports:
        raise ValueError(f"expected {ports} link records, got {len(records)}")
    out = []
    for expected, rec in enumerate(records, 1):
        rec = bytes(rec)
        if len(rec) != 3:
            raise ValueError(f"port {expected}: link record must be 3 bytes")
        port, code, flow = rec
        if port != expected:
            raise ValueError(f"expected port {expected} in link table, got {port}")
        if code not in SPEED_MBPS:
            raise ValueError(f"port {port}: unknown link speed code {code}")
        out.append({"port": port, "speed_code": code, "speed": SPEED_MBPS[code],
                    "up": code != 0, "full_duplex": code not in (1, 3), "flow": flow})
    return out


def decode_stats(records, ports):
    """Decode 0x1000 records [port][6 x u64 BE], exactly ports 1..N."""
    if len(records) != ports:
        raise ValueError(f"expected {ports} counter records, got {len(records)}")
    out = []
    for expected, rec in enumerate(records, 1):
        rec = bytes(rec)
        if len(rec) != 49:
            raise ValueError(f"port {expected}: counter record must be 49 bytes")
        if rec[0] != expected:
            raise ValueError(f"expected port {expected} in counter table, got {rec[0]}")
        vals = struct.unpack(">6Q", rec[1:49])
        out.append({"port": expected, "rx_bytes": vals[0], "tx_bytes": vals[1], "rx_errors": vals[5]})
    return out


def decode_vlans(records, ports):
    """Decode 0x2800 records [vid u16][member bitmap][tagged bitmap] -> {vid: (untagged, tagged)}."""
    width = (ports + 7) // 8
    out = {}
    for idx, rec in enumerate(records):
        rec = bytes(rec)
        if len(rec) != 2 + 2 * width:
            raise ValueError(f"VLAN record {idx + 1}: expected {2 + 2 * width} bytes, got {len(rec)}")
        vid = struct.unpack(">H", rec[:2])[0]
        if vid in out:
            raise ValueError(f"duplicate VLAN id {vid}")
        members = bitmap_to_ports(rec[2:2 + width])
        tagged = bitmap_to_ports(rec[2 + width:2 + 2 * width])
        if any(p > ports for p in members):
            raise ValueError(f"VLAN {vid}: member bitmap names a port beyond {ports}")
        if not tagged <= members:
            raise ValueError(f"VLAN {vid}: tagged ports are not a subset of member ports")
        out[vid] = (frozenset(members - tagged), frozenset(tagged))
    if 1 not in out:
        raise ValueError("VLAN 1 is missing from the 802.1Q VLAN table")
    return out


def decode_pvids(records, ports):
    """Decode 0x3000 records [port][vid u16] -> {port: vid}."""
    if len(records) != ports:
        raise ValueError(f"expected {ports} PVID records, got {len(records)}")
    out = {}
    for expected, rec in enumerate(records, 1):
        rec = bytes(rec)
        if len(rec) != 3:
            raise ValueError(f"port {expected}: PVID record must be 3 bytes")
        if rec[0] != expected:
            raise ValueError(f"expected port {expected} in PVID table, got {rec[0]}")
        out[expected] = struct.unpack(">H", rec[1:3])[0]
    return out


def decode_lag(records, ports):
    """Decode 0x8800 LAG records [id][enabled][member bitmap] -> [(id, enabled, member set)]."""
    width = (ports + 7) // 8
    out = []
    for idx, rec in enumerate(records):
        rec = bytes(rec)
        if len(rec) != 2 + width:
            raise ValueError(f"LAG record {idx + 1}: expected {2 + width} bytes, got {len(rec)}")
        members = bitmap_to_ports(rec[2:])
        if any(p > ports for p in members):
            raise ValueError(f"LAG group {rec[0]}: member bitmap names a port beyond {ports}")
        out.append((rec[0], rec[1], frozenset(members)))
    return out


def decode_admin(records, ports):
    """Decode 0x9400 records [port][speed code][flow] -> {port: (speed code, flow)}."""
    if len(records) != ports:
        raise ValueError(f"expected {ports} port-admin records, got {len(records)}")
    out = {}
    for expected, rec in enumerate(records, 1):
        rec = bytes(rec)
        if len(rec) != 3:
            raise ValueError(f"port {expected}: port-admin record must be 3 bytes")
        if rec[0] != expected:
            raise ValueError(f"expected port {expected} in port-admin table, got {rec[0]}")
        speed, flow = rec[1], rec[2]
        if speed > 6:
            raise ValueError(f"port {expected}: unknown port-admin speed code {speed}")
        if flow > 1:
            raise ValueError(f"port {expected}: unknown port-admin flow code {flow}")
        out[expected] = (speed, flow)
    return out


def decode_tlv_bitmap(raw8):
    """Decode the 8-byte 0x7400 supported-TLV bitmap -> 1-based bit numbers (bit N = family N*0x400)."""
    raw8 = bytes(raw8)
    if len(raw8) != 8:
        raise ValueError("supported-TLV bitmap must be 8 bytes")
    value = int.from_bytes(raw8, "big")
    return {i + 1 for i in range(64) if value & (1 << i)}


def synthetic_lldp(chassis_mac, port_id, uplink, links):
    """Synthetic LLDP neighbour on the uplink for topology-aware controllers.

    The GS116Ev2/JGS516PE have no LLDP. When an operator configures the upstream device's
    chassis MAC (and its port id), report one wired neighbour on the uplink while
    that port has a link, matching the lldp_table entries real backends parse.
    """
    if not chassis_mac:
        return []
    if not 1 <= uplink <= len(links) or not links[uplink - 1]["up"]:
        return []
    return [{"chassis_id": chassis_mac, "is_wired": True, "local_port_idx": uplink,
             "local_port_name": f"Port {uplink}", "port_id": port_id, "port_descr": port_id}]


def active_firmware_version(values):
    """Decode the running image's firmware version from identity TLVs.

    TLV 0x000d is image A's version and 0x000e is image B's; TLV 0x000f is the
    running image (1 = A, 2 = B). Trust 0x000f when it is present, falling back
    to image A as the original code did.
    """
    tag = 0x000e if values.get(0x000f) == b"\x02" else 0x000d
    raw = values.get(tag, values.get(0x000d, b""))
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        return raw.hex()


def decode_fdb_page(value):
    """Decode one TLV 0x0015 page -> (next_start, records).

    Wire layout: u16 next_start, u16 returned_count (0..6), then returned_count 10-byte
    records (u8 iftype, u8 ifid, u16 vid, 6-byte MAC). A value is 4..64 bytes and exactly
    4 + 10 * returned_count bytes long. Each decoded record is
    {"iftype": int, "ifid": int, "vlan": int, "mac": "aa:bb:cc:dd:ee:ff"}.
    """
    value = bytes(value)
    if len(value) < FDB_PAGE_HEADER.size:
        raise ValueError(f"FDB page (TLV 0x0015) shorter than 4 bytes: {len(value)}")
    if len(value) > FDB_MAX_PAGE_LEN:
        raise ValueError(f"FDB page (TLV 0x0015) longer than {FDB_MAX_PAGE_LEN} bytes: {len(value)}")
    next_start, count = FDB_PAGE_HEADER.unpack_from(value, 0)
    if count > FDB_MAX_RECORDS:
        raise ValueError(f"FDB page (TLV 0x0015) claims {count} records; at most {FDB_MAX_RECORDS} allowed")
    expected = FDB_PAGE_HEADER.size + FDB_RECORD.size * count
    if len(value) != expected:
        raise ValueError(f"FDB page (TLV 0x0015): {count} records need {expected} bytes, got {len(value)}")
    records = []
    off = FDB_PAGE_HEADER.size
    for _ in range(count):
        iftype, ifid, vid, mac = FDB_RECORD.unpack_from(value, off)
        off += FDB_RECORD.size
        records.append({"iftype": iftype, "ifid": ifid, "vlan": vid,
                        "mac": ":".join(f"{b:02x}" for b in mac)})
    return next_start, records


def read_fdb_pages(read_page, max_entries=FDB_MAX_ENTRIES, seconds=FDB_TIME):
    """Read all TLV 0x0015 pages, calling read_page(start) -> raw page value bytes.

    Starts at cursor 0 and follows next_start until returned_count == 0, next_start == 0xffff,
    or a malformed/cyclic cursor raises ValueError. Also rejects more than max_entries records,
    and raises TimeoutError when the pages together take longer than `seconds`.
    """
    if not isinstance(max_entries, int) or max_entries < 0:
        raise ValueError("FDB entry limit must be a non-negative integer")
    records, seen, start, end = [], set(), 0, time.monotonic() + seconds
    while True:
        if start in seen:
            raise ValueError(f"FDB paging repeated cursor {start}")
        if time.monotonic() > end:
            raise TimeoutError(f"FDB table not read within {seconds} s")
        seen.add(start)
        next_start, page = decode_fdb_page(read_page(start))
        records.extend(page)
        if len(records) > max_entries:
            raise ValueError(f"FDB table exceeds {max_entries} entries")
        if not page or next_start == FDB_END:
            break
        expected = start + len(page)
        if expected > 0xffff or next_start != expected:
            raise ValueError(f"FDB page at cursor {start} with {len(page)} records returned "
                             f"next_start=0x{next_start:04x} (expected 0x{expected:04x} or 0xffff)")
        start = next_start
    return records


def fdb_port_tables(records, ports):
    """Group decoded TLV 0x0015 records into {port: [mac_table entries]}.

    iftype 1 entries name a direct port via the 1-based ifid returned by protocol v1
    (1..ports); ifid 0 and out-of-range ids are skipped with a debug note. iftype 2
    trunk entries and unknown iftypes are skipped (with a debug note) rather than
    misattributed to a member port.
    """
    if not isinstance(ports, int) or ports < 1:
        raise ValueError("port count must be positive")
    tables = {p: [] for p in range(1, ports + 1)}
    for rec in records:
        iftype, ifid = rec.get("iftype"), rec.get("ifid")
        if iftype == 1:
            if not isinstance(ifid, int) or not 1 <= ifid <= ports:
                log.debug("netgear_nsdp: skipping FDB access record with ifid %r (ports 1-%d)", ifid, ports)
                continue
            tables[ifid].append({"mac": rec["mac"], "vlan": rec["vlan"], "static": False, "age": 0})
        elif iftype == 2:
            log.debug("netgear_nsdp: skipping trunk FDB record ifid=%r mac=%s vlan=%r",
                      ifid, rec.get("mac"), rec.get("vlan"))
        else:
            log.debug("netgear_nsdp: skipping FDB record with unknown iftype %r", iftype)
    return tables


# --- model profiles ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelProfile:
    model: str
    ports: int
    max_vlans: int
    auth: str
    plus_utility_gate: bool
    port_admin: bool
    lag: bool
    type_only_empty_tags: frozenset
    fdb: bool = False


PROFILES = {
    "GS108PEv2": ModelProfile("GS108PEv2", 8, 32, "xor-v1", False, False, False, TYPE_ONLY_EMPTY_TAGS),
    "GS116Ev2": ModelProfile("GS116Ev2", 16, 100, "auth-v2", True, True, True, frozenset(), fdb=True),
    # JGS516PE is Netgear's PoE sibling and shares the JGS516PE/GS116Ev2 firmware image; untested on its hardware.
    "JGS516PE": ModelProfile("JGS516PE", 16, 100, "auth-v2", True, True, True, frozenset(), fdb=True),
}


# --- UDP client ----------------------------------------------------------------------------------------------------

class NsdpClient:
    def __init__(self, host, port=SWITCH_PORT, client_port=HOST_PORT, password="",
                 timeout=TIMEOUT, read_retries=READ_RETRIES, type_only_tags=frozenset(), auth=None):
        self.host, self.port, self.client_port = host, port, client_port
        self.password = password
        self.timeout, self.read_retries = timeout, read_retries
        self.type_only_tags = type_only_tags
        self.auth = auth
        self.switch_mac = b"\x00" * 6    # set by the backend from its identity read; no later reply changes it
        self.auth_blocked = False
        self._seq = int.from_bytes(os.urandom(2), "big") or 1

    def _next_seq(self):
        self._seq = (self._seq + 1) & 0xffff
        if self._seq == 0:
            self._seq = 1
        return self._seq

    def _socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("", self.client_port))
        except OSError as exc:
            sock.close()
            raise OSError(f"cannot bind UDP {self.client_port}: {exc} "
                          f"(is another agent or the ProSAFE Plus Utility running?)") from None
        return sock

    def _receive(self, sock, seq, expect_op):
        """Read one matching NSDP reply datagram, ignoring unrelated packets until timeout."""
        expected_ip = self.host
        try:
            expected_ip = socket.gethostbyname(self.host)
        except OSError:
            pass
        end = time.monotonic() + self.timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError()
            sock.settimeout(left)
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                raise TimeoutError() from None
            if addr[0] != expected_ip and addr[0] != self.host:
                continue
            if len(data) < 32 or data[24:28] != SIGNATURE:
                continue
            try:
                header = parse_reply(data)
            except ValueError:
                continue
            if header["op"] != expect_op or header["seq"] != seq:
                continue
            return header["result"], header["blamed"], data[32:]

    def _send_receive(self, op, raw_tlvs, expect_op, retries=0):
        last = None
        for attempt in range(retries + 1):
            seq = self._next_seq()
            packet = pack_header(op, seq, HOST_MAC, self.switch_mac) + b"".join(raw_tlvs) + END_MARKER
            try:
                sock = self._socket()
                try:
                    sock.sendto(packet, (self.host, self.port))
                    return self._receive(sock, seq, expect_op)
                finally:
                    sock.close()
            except TimeoutError as exc:
                last = exc
                if attempt < retries:
                    time.sleep(0.1)
        raise last

    def _raise_result(self, result, blamed, credential=False):
        """Raise for a failed request. Only the answer to a request that carried a credential blocks later writes:
        a read presents nothing to refuse, and anyone on the network can send an answer to one."""
        if result == RESULT_OK:
            return
        if result in (RESULT_PASSWORD, RESULT_TOKEN, RESULT_LOCKOUT):
            if not credential:
                raise ValueError(f"authentication result 0x{result:04x} for a request without a credential")
            self.auth_blocked = True
            if result == RESULT_PASSWORD:
                raise PermissionError(f"{self.host} refused the NSDP password (NETGEAR_NSDP_PW)")
            if result == RESULT_TOKEN:
                raise PermissionError(f"{self.host} refused the NSDP authentication token (NETGEAR_NSDP_PW)")
            raise PermissionError(f"{self.host} locked out NSDP authentication (NETGEAR_NSDP_PW); "
                                  f"fix NETGEAR_NSDP_PW and restart the agent")
        if result == RESULT_VERSION:
            raise ValueError("protocol version not supported")
        if result == RESULT_COMMAND:
            raise ValueError("TLV/command not supported in current state")
        if result == RESULT_TLV:
            raise ValueError(f"TLV 0x{blamed:04x} not supported by this switch")
        if result == RESULT_LENGTH:
            raise ValueError("TLV length error")
        if result == RESULT_VALUE:
            raise ValueError("TLV value error")
        if result == RESULT_AUTH_REQUIRED:
            raise ValueError("write rejected: authentication TLV (0x001a) is required first")
        if result == RESULT_DISABLED:
            raise ValueError("NSDP management is disabled on the switch; enable Plus Utility in its web UI")
        raise ValueError(f"NSDP request failed with result 0x{result:04x}")

    def _read_raw(self, raw_tlvs, tags):
        last = None
        for attempt in range(self.read_retries + 1):
            try:
                return self._send_receive(1, raw_tlvs, 2, retries=0)
            except TimeoutError as exc:
                last = exc
                if attempt >= self.read_retries:
                    break
                time.sleep(0.1)
        raise TimeoutError(f"no NSDP reply from {self.host} for TLVs "
                           f"{', '.join(f'0x{tag:04x}' for tag in tags)}") from last

    def _read_body(self, tags):
        tags = list(tags)
        return self._read_raw([build_tlv(tag) for tag in tags], tags)

    def read(self, tags, type_only_tags=None):
        tags = list(tags)
        result, blamed, body = self._read_body(tags)
        self._raise_result(result, blamed)
        parser_tags = self.type_only_tags if type_only_tags is None else type_only_tags
        return parse_tlvs(body, parser_tags)

    def read_with_value(self, tag, value, credential=False):
        """Read one TLV while sending a request value, with the same retry/result/TLV parsing as read().

        `credential` says the value holds an auth-v2 token, so a refusal blocks later writes."""
        result, blamed, body = self._read_raw([build_tlv(tag, value)], [tag])
        self._raise_result(result, blamed, credential)
        return parse_tlvs(body, self.type_only_tags)

    def read_single(self, tag):
        """Read one tag; a bare tag followed by the end marker is the type-only empty quirk."""
        result, blamed, body = self._read_body([tag])
        self._raise_result(result, blamed)
        if len(body) >= 2 and struct.unpack(">H", body[:2])[0] == tag:
            if body[2:] == b"\xff\xff\x00\x00":
                return [(tag, b"")]
        return parse_tlvs(body, frozenset())

    def read_salt(self):
        """Read the 4-byte auth-v2 salt (fresh for every 0x0017 read)."""
        for tag, value in self.read([0x0017]):
            if tag == 0x0017:
                if len(value) != 4:
                    raise ValueError("the switch returned a salt that is not 4 bytes")
                return value
        raise ValueError("the switch did not return an auth-v2 salt (TLV 0x0017)")

    def write(self, config_tlvs):
        if self.auth_blocked:
            raise PermissionError(f"{self.host}: NSDP authentication failed earlier; writes are blocked "
                                  f"until the agent restarts")
        if self.auth == "xor-v1":
            credential = build_tlv(0x000a, xor_password(self.password))
        elif self.auth == "auth-v2":
            salt = self.read_salt()
            credential = build_tlv(0x001a, auth_v2_token(self.password, self.switch_mac, salt))
        elif self.auth is None:
            raise ValueError("no supported NSDP authentication scheme is selected")
        else:
            raise ValueError(f"unknown NSDP authentication scheme {self.auth!r}")
        if isinstance(config_tlvs, (bytes, bytearray)):
            config_tlvs = [config_tlvs]
        elif isinstance(config_tlvs, tuple) and len(config_tlvs) == 2 and isinstance(config_tlvs[0], int):
            config_tlvs = [config_tlvs]
        raw = [credential]
        config_tags = []
        for item in config_tlvs:
            if isinstance(item, (bytes, bytearray)):
                raw.append(bytes(item))
                if len(item) >= 2:
                    config_tags.append(struct.unpack(">H", bytes(item[:2]))[0])
            elif isinstance(item, tuple) and len(item) == 2:
                raw.append(build_tlv(item[0], item[1]))
                config_tags.append(item[0])
            else:
                raise TypeError("config TLVs must be (tag, value) pairs or encoded TLV bytes")
        try:
            result, blamed, body = self._send_receive(3, raw, 4, retries=0)
        except TimeoutError:
            raise TimeoutError(f"no NSDP write reply from {self.host} for TLVs "
                               f"{', '.join(f'0x{tag:04x}' for tag in config_tags)}") from None
        self._raise_result(result, blamed, credential=True)
        if body in (b"", END_MARKER):
            return []
        return parse_tlvs(body, self.type_only_tags)


# --- configuration and planner -------------------------------------------------------------------------------------

@dataclass
class Raw:
    """The switch's raw NSDP configuration, read by read_config()."""
    count: int
    mode: int
    vlans: dict
    pvids: dict
    igmp_used_vid: Optional[int] = None
    lags: list = field(default_factory=list)
    admin: Optional[dict] = None
    max_vlans: int = 1000


def config(raw):
    """The switch's Raw configuration as a portcfg.Config."""
    ports = {}
    for p in range(1, raw.count + 1):
        native = raw.pvids.get(p)
        tagged = frozenset(vid for vid, (_u, t) in raw.vlans.items() if p in t)
        odd = []
        if native is None or native not in raw.vlans or p not in raw.vlans[native][0]:
            if native is not None:
                odd.append(f"its PVID {native} is not an untagged VLAN of the port")
        extra = sorted(vid for vid, (u, _t) in raw.vlans.items() if p in u and vid != native)
        if extra:
            odd.append(f"also untagged in VLAN {extra}")
        enabled = True
        if raw.admin is not None and p in raw.admin:
            enabled = raw.admin[p][0] != 0
        ports[p] = portcfg.Port(enabled=enabled, name=None, native=native, tagged=tagged, odd="; ".join(odd))
    return portcfg.Config(ports, vlans=frozenset(raw.vlans))


def target(want):
    """{vid: (untagged ports, tagged ports)} for every VLAN the controller wants, including empty ones."""
    out = {vid: (set(), set()) for vid in (want.vlans or ())}
    for idx, port in want.ports.items():
        if port.native is not None:
            out.setdefault(port.native, (set(), set()))[0].add(idx)
        tagged = want.vlans or () if port.tagged == portcfg.ALL else port.tagged
        for vid in tagged:
            out.setdefault(vid, (set(), set()))[1].add(idx)
    return out


def moves(old, old_pvids, new, new_pvids, ports=None):
    """Planner: widen memberships, move PVIDs, narrow/empty obsolete VLANs, delete obsolete VLANs."""
    ops = []
    old_v = {vid: (set(u), set(t)) for vid, (u, t) in old.items()}
    new_v = {vid: (set(u), set(t)) for vid, (u, t) in new.items()}
    widened = {}
    for vid in sorted(new_v):
        u_new, t_new = new_v[vid]
        u_old, t_old = old_v.get(vid, (set(), set()))
        u1 = u_new | u_old
        t1 = (t_new | t_old) - u1
        widened[vid] = (u1, t1)
        if vid not in old_v or (u1, t1) != old_v[vid]:
            ops.append(("vlan", vid, u1, t1))
    for p in sorted(new_pvids):
        if old_pvids.get(p) != new_pvids[p]:
            ops.append(("pvid", p, new_pvids[p]))
    for vid in sorted(set(old_v) | set(new_v)):
        if vid in new_v:
            u_new, t_new = new_v[vid]
            interim = widened[vid]
            if interim != (u_new, t_new):
                if vid == 1 and not u_new and not t_new:
                    continue
                ops.append(("vlan", vid, set(u_new), set(t_new)))
        elif vid != 1:
            ops.append(("vlan", vid, set(), set()))
    for vid in sorted(set(old_v) - set(new_v)):
        if vid != 1:
            ops.append(("vlan_delete", vid))
    return ops


def _port_admin_ops(want_enabled, current_admin, port):
    speed, flow = current_admin.get(port, (1, 0))
    if want_enabled == (speed != 0):
        return []
    new_speed = (speed if speed != 0 else 1) if want_enabled else 0
    return [("port_admin", port, new_speed, flow)]


def operations(want, raw, profile=None):
    """Operations that make the switch run `want`, from the switch's current Raw."""
    old_vlans = {vid: (set(u), set(t)) for vid, (u, t) in raw.vlans.items()}
    new_vlans = target(want)
    new_pvids = {p: want.ports[p].native for p in range(1, raw.count + 1)
                 if p in want.ports and want.ports[p].native is not None}
    ops = moves(old_vlans, dict(raw.pvids), new_vlans, new_pvids, raw.count)
    if profile is not None and profile.port_admin and raw.admin is not None:
        for p in range(1, raw.count + 1):
            if p in want.ports:
                ops += _port_admin_ops(want.ports[p].enabled, raw.admin, p)
    return ops


def restore(now, raw, profile=None):
    """Operations that put the switch back from `now` to the saved raw state `raw`."""
    ops = moves({vid: (set(u), set(t)) for vid, (u, t) in now.vlans.items()}, dict(now.pvids),
                {vid: (set(u), set(t)) for vid, (u, t) in raw.vlans.items()}, dict(raw.pvids), raw.count)
    if profile is not None and profile.port_admin and raw.admin is not None and now.admin is not None:
        for p in range(1, raw.count + 1):
            old, current = raw.admin.get(p), now.admin.get(p)
            if old is not None and current is not None and old != current:
                ops.append(("port_admin", p, old[0], old[1]))
    return ops


_UNSET = object()


def refusals(want, live, raw, uplink, protect=frozenset(), profile=None, auth=_UNSET,
             auth_blocked=False, model=None, auth_flags=0, up=frozenset()):
    """Why `want` must not be sent to the switch, in words; empty when it may be. `up` are the ports with a link."""
    protect = protect or frozenset()
    out = []
    if auth_blocked:
        out.append("a previous NSDP authentication failure blocks writes; fix NETGEAR_NSDP_PW and restart the agent")
    if auth is None:
        name = model if model is not None else (profile.model if profile is not None else "?")
        out.append(f"unsupported NSDP password scheme 0x{auth_flags:08x} for model {name}; writes are disabled")
    out += portcfg.no_link(uplink, up, "NETGEAR_NSDP_UPLINK")
    w, have = want.ports[uplink], live.ports[uplink]
    if not w.enabled:
        out.append(f"port {uplink} is the uplink and would be disabled")
    if w.native != have.native:
        out.append(f"port {uplink} is the uplink and its untagged VLAN would change from {have.native} to {w.native}")
    if have.odd:
        out.append(f"port {uplink} is the uplink and a push would change what UniFi cannot express there ({have.odd}), "
                   "which can cut the agent off: change it on the switch yourself")
    all_vlans = live.vlans if live.vlans is not None else raw.vlans
    had = (set(all_vlans) if have.tagged == portcfg.ALL else set(have.tagged)) - {have.native}
    wanted = target(want)
    planned = {vid for vid, (untagged, tagged) in wanted.items()
               if uplink in tagged and uplink not in untagged} - {w.native}
    lost = had - planned
    if lost:
        out.append(f"port {uplink} is the uplink and would lose the tagged VLANs {sorted(lost)}, one of which may be "
                   "the management VLAN. If the agent does not need them, take them off that port on the switch yourself")
    out += portcfg.protected(want, live, protect, "NETGEAR_NSDP_PROTECT")
    bare = sorted(i for i, p in want.ports.items() if p.native is None)
    if bare:
        out.append(f"ports {bare}: this switch has no port without an untagged VLAN")
    wanted = target(want)
    if 1 not in wanted or wanted[1] == (set(), set()):
        out.append("VLAN 1 would have no member ports; this backend never empties or deletes VLAN 1")
    max_vlans = getattr(raw, "max_vlans", profile.max_vlans if profile is not None else 1000)
    if len(set(raw.vlans) | set(wanted) | {1}) > max_vlans:
        out.append(f"more than {max_vlans} VLANs")
    igmp = raw.igmp_used_vid
    if igmp is not None and igmp in raw.vlans and igmp not in wanted and igmp != 1:
        out.append(f"VLAN {igmp} is enabled for IGMP Snooping and cannot be deleted")
    for lag_id, enabled, members in raw.lags:
        if enabled == 1 or members:
            out.append(f"LAG group {lag_id} is enabled on the switch; disable it on the switch first "
                       f"(the agent does not manage LAG)")
    if raw.mode != 4:
        out.append("the switch is not in 802.1Q Advanced VLAN mode")
    return out


# --- the backend ---------------------------------------------------------------------------------------------------

class NetgearNsdpBackend(PolledBackend):
    label, docs = "netgear_nsdp", "docs/netgear-nsdp.md"
    read_every = READ_EVERY
    features = frozenset({"device-ssh", "vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac, os.environ["NETGEAR_NSDP_HOST"], [], int(os.environ["NETGEAR_NSDP_UPLINK"]),
                         os.environ.get("NETGEAR_NSDP_APPLY", "0") == "1", False, "")
        self.protect = portcfg.port_numbers(os.environ.get("NETGEAR_NSDP_PROTECT", ""))
        self.client = NsdpClient(os.environ["NETGEAR_NSDP_HOST"],
                                 int(os.environ.get("NETGEAR_NSDP_PORT", "63322")),
                                 int(os.environ.get("NETGEAR_NSDP_CLIENT_PORT", "63321")),
                                 password=os.environ["NETGEAR_NSDP_PW"])
        self.limits["max_vlan_count"] = 1000
        self._profile = None
        self._model = None
        self._auth = None
        self._auth_flags = 0
        self._auth_blocked = False
        self._identified = False
        self._raw = None
        self._links_up = frozenset()
        self._mac_tables = None
        self._fdb_note = None
        self._fdb_failed_since = None
        self._fdb_stale_cleared = False
        self._fdb_unsupported = False
        self._fdb_read = False    # a table was read in this run, so the firmware has TLV 0x0015
        self.uplink_chassis_mac = (os.environ.get("NETGEAR_NSDP_UPLINK_CHASSIS_MAC") or "").strip().upper()
        self.uplink_port_id = (os.environ.get("NETGEAR_NSDP_UPLINK_PORT_ID") or "").strip()
        if self.uplink_chassis_mac:
            if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", self.uplink_chassis_mac):
                raise ValueError("NETGEAR_NSDP_UPLINK_CHASSIS_MAC must be six hex bytes separated by colons")
            if not self.uplink_port_id:
                raise ValueError("NETGEAR_NSDP_UPLINK_PORT_ID is required when NETGEAR_NSDP_UPLINK_CHASSIS_MAC is set")

    @property
    def auth(self):
        return self._auth

    # --- identity ------------------------------------------------------------------------------------------------
    def _identity_values(self):
        tlvs = None
        disabled_exc = None
        try:
            tlvs = self.client.read(IDENTITY_TAGS, type_only_tags=frozenset())
        except ValueError as exc:
            if "Plus Utility" in str(exc) or "NSDP management is disabled" in str(exc):
                disabled_exc = exc
            tlvs = []
            for tag in IDENTITY_TAGS:
                try:
                    got = self.client.read_single(tag)
                except ValueError as one:
                    if "Plus Utility" in str(one) or "NSDP management is disabled" in str(one):
                        disabled_exc = one
                    continue
                tlvs.extend(got)
                for t, value in got:
                    if t == 0x0004 and len(value) == 6:
                        self.client.switch_mac = value
        values = {}
        for tag, value in tlvs:
            values[tag] = value
        missing = [tag for tag in (0x0001, 0x0004, 0x000d, 0x6000) if tag not in values]
        if missing:
            if disabled_exc is not None:
                raise ValueError("NSDP management is disabled on the switch; enable Plus Utility in its web UI")
            raise ValueError("NSDP identity is missing required TLVs "
                             + ", ".join(f"0x{tag:04x}" for tag in missing))
        return values

    def _identify(self):
        if self._identified:
            return
        values = self._identity_values()
        try:
            model = values[0x0001].decode("ascii")
        except UnicodeDecodeError:
            raise ValueError("the switch's NSDP model name is not ASCII") from None
        mac = values[0x0004]
        if len(mac) != 6:
            raise ValueError("the switch's NSDP MAC (TLV 0x0004) is not 6 bytes")
        self.client.switch_mac = mac
        firmware = active_firmware_version(values)
        port_bytes = values[0x6000]
        if len(port_bytes) != 1:
            raise ValueError("the switch's port count (TLV 0x6000) is not 1 byte")
        ports = port_bytes[0]
        if not 1 <= ports <= 64:
            raise ValueError(f"the switch reports {ports} ports; expected 1-64")
        profile = PROFILES.get(model)
        max_vlans = None
        if profile is not None:
            if ports != profile.ports:
                raise ValueError(f"model {model} reports {ports} ports; expected {profile.ports}")
            if 0x6400 not in values or len(values[0x6400]) != 2:
                raise ValueError(f"model {model}: missing max-VLAN TLV 0x6400")
            max_vlans = struct.unpack(">H", values[0x6400])[0]
            if not 1 <= max_vlans <= profile.max_vlans:
                raise ValueError(f"model {model}: switch reports {max_vlans} VLANs; "
                                 f"the profile allows at most {profile.max_vlans}")
        else:
            if 0x6400 in values and len(values[0x6400]) == 2:
                candidate = struct.unpack(">H", values[0x6400])[0]
                if candidate > 0:
                    max_vlans = candidate
        if not 1 <= self.uplink <= ports:
            raise ValueError(f"NETGEAR_NSDP_UPLINK={self.uplink}: the switch has {ports} ports")
        if any(p > ports for p in self.protect):
            raise ValueError(f"NETGEAR_NSDP_PROTECT names port {max(self.protect)}: the switch has {ports} ports")
        if profile is not None and profile.plus_utility_gate:
            tlvs = self.client.read([0xF800], type_only_tags=profile.type_only_empty_tags)
            vals = [value for tag, value in tlvs if tag == 0xF800]
            if len(vals) != 1 or vals[0] != b"\x00":
                raise ValueError("Plus Utility is disabled on the switch; enable it in the switch's web UI "
                                 "so NSDP reads work")
        flags = None
        if 0x0014 in values and len(values[0x0014]) == 4:
            flags = struct.unpack(">I", values[0x0014])[0]
        scheme = None
        if profile is not None and flags is not None:
            if profile.auth == "auth-v2" and (flags & 0x10) and not (flags & 0x08) and not (flags & ~0x11):
                scheme = "auth-v2"
            elif profile.auth == "xor-v1" and flags == 0x00000001:
                scheme = "xor-v1"
        self._model, self._hardware = model, (model, firmware)
        self._profile = profile
        self._auth = scheme
        self._auth_flags = flags or 0
        self.client.auth = scheme
        self.client.type_only_tags = profile.type_only_empty_tags if profile is not None else frozenset()
        if max_vlans is not None:
            self.limits["max_vlan_count"] = max_vlans
        elif profile is None:
            self.limits.pop("max_vlan_count", None)
        self.ports = [f"port{i}" for i in range(1, ports + 1)]
        self._identified = True
        if profile is not None:
            log.info("%s: %s at %s: model %s firmware %s, %d ports, max %d VLANs, auth %s",
                     self.label, model, self.host, model, firmware, ports, self.limits["max_vlan_count"],
                     scheme or "unsupported")
            if max_vlans != profile.max_vlans:
                log.info("%s: %s reports %d VLANs (profile %d)", self.label, model, max_vlans, profile.max_vlans)
        else:
            log.info("%s: unknown model %s at %s (firmware %s), %d ports: read-only",
                     self.label, model, self.host, firmware, ports)

    def _read_optional_single(self, tag):
        try:
            return [value for t, value in self.client.read_single(tag) if t == tag]
        except ValueError as exc:
            if "not supported" in str(exc) or "not applicable" in str(exc):
                return []
            raise

    def _read_links_up(self):
        """Fresh TLV 0x0c00 read -> the set of ports whose link is up (used before any write)."""
        tlvs = self.client.read([0x0c00])
        records = [value for tag, value in tlvs if tag == 0x0c00]
        return frozenset(link["port"] for link in decode_link(records, len(self.ports)) if link["up"])

    def _fdb_stale(self, empty):
        """The last MAC table during a failed-read grace period, or empty once it is stale."""
        if self._fdb_failed_since is None:
            return self._mac_tables if self._mac_tables is not None else empty
        elapsed = time.monotonic() - self._fdb_failed_since
        if elapsed < FDB_STALE_AFTER:
            return self._mac_tables if self._mac_tables is not None else empty
        if not self._fdb_stale_cleared:
            log.info("%s: %s: last MAC table cleared after %d s of failed FDB TLV 0x0015 reads",
                     self.label, self.host, int(elapsed))
            self._fdb_stale_cleared = True
        self._mac_tables = empty
        return empty

    def _read_fdb_tables(self, count):
        """Per-port mac_table lists from TLV 0x0015 (patched GS116Ev2/JGS516PE firmware only)."""
        empty = {p: [] for p in range(1, count + 1)}
        if self._fdb_unsupported:
            return empty
        if self._profile is None or not self._profile.fdb:
            return empty
        if self.client.auth_blocked:
            if self._fdb_failed_since is None:   # a write was refused, not an FDB read
                self._fdb_failed_since = time.monotonic()
            return self._fdb_stale(empty)
        if self.client.auth != "auth-v2":
            if self._fdb_note != "auth-scheme":
                log.info("%s: %s: FDB TLV 0x0015 requires NSDP auth-v2; mac_table stays empty",
                         self.label, self.host)
            self._fdb_note = "auth-scheme"
            self._mac_tables = empty
            return empty

        def read_page(cursor):
            salt = self.client.read_salt()
            token = auth_v2_token(self.client.password, self.client.switch_mac, salt)
            value = struct.pack(">H", cursor) + token
            tlvs = self.client.read_with_value(FDB_TAG, value, credential=True)
            values = [value for tag, value in tlvs if tag == FDB_TAG]
            if len(values) != 1:
                raise ValueError(f"expected one FDB TLV (0x0015) page for cursor {cursor}, got {len(values)}")
            return values[0]

        try:
            records = read_fdb_pages(read_page, seconds=FDB_TIME)
        except PermissionError as exc:
            if self._fdb_failed_since is None:
                self._fdb_failed_since = time.monotonic()
            if self._fdb_note != "auth":
                log.info("%s: %s: FDB TLV 0x0015 authentication failed (%s); keeping the last MAC table",
                         self.label, self.host, exc)
            self._fdb_note = "auth"
            return self._fdb_stale(empty)
        except polled.ERRORS as exc:
            message = str(exc)
            # 0x0300 only: 0x0200 may pass. After a table was read it is a failed read like any other.
            if re.match(r"TLV 0x[0-9a-f]{4} not supported", message) and not self._fdb_read:
                if self._fdb_note != "unsupported":
                    log.info("%s: %s: FDB TLV 0x0015 is not available (%s); mac_table stays empty",
                             self.label, self.host, exc)
                self._fdb_note = "unsupported"
                self._fdb_unsupported = True
                self._fdb_failed_since = None
                self._mac_tables = empty
                return empty
            if self._fdb_failed_since is None:
                self._fdb_failed_since = time.monotonic()
            if self._fdb_note != message:
                log.info("%s: %s: cannot read FDB TLV 0x0015 (%s); keeping the last MAC table",
                         self.label, self.host, exc)
            self._fdb_note = message
            return self._fdb_stale(empty)
        if self._fdb_note is not None:
            log.info("%s: %s: FDB TLV 0x0015 reads work again", self.label, self.host)
        self._fdb_note = None
        self._fdb_failed_since = None
        self._fdb_stale_cleared = False
        self._fdb_read = True
        tables = fdb_port_tables(records, count)
        self._mac_tables = tables
        return tables

    # --- read ---------------------------------------------------------------------------------------------------
    def read_state(self):
        self._identify()
        count = len(self.ports)
        admin = None
        if self._profile is not None:
            tags = [0x0c00, 0x1000]
            if self._profile.port_admin:
                tags.append(0x9400)
            tlvs = self.client.read(tags)
            link_records = [value for tag, value in tlvs if tag == 0x0c00]
            stat_records = [value for tag, value in tlvs if tag == 0x1000]
            admin_records = [value for tag, value in tlvs if tag == 0x9400] if self._profile.port_admin else []
            links = decode_link(link_records, count)
            stats = decode_stats(stat_records, count)
            if self._profile.port_admin:
                admin = decode_admin(admin_records, count)
        else:
            link_records = self._read_optional_single(0x0c00)
            links = decode_link(link_records, count)
            stat_records = self._read_optional_single(0x1000)
            stats = decode_stats(stat_records, count) if stat_records else [{} for _ in range(count)]
        self._links_up = frozenset(link["port"] for link in links if link["up"])
        mac_tables = self._read_fdb_tables(count)
        rows = []
        for i in range(1, count + 1):
            link = links[i - 1]
            enabled = admin[i][0] != 0 if admin is not None and i in admin else True
            counters = None
            if stats and stats[i - 1]:
                counters = {k: stats[i - 1][k] for k in ("rx_bytes", "tx_bytes", "rx_errors")}
            rows.append(polled.row(i, f"Port {i}", link["up"], link["speed"], False,
                                   full_duplex=link["full_duplex"], enable=enabled, counters=counters,
                                   macs=mac_tables.get(i, ())))
        lldp = synthetic_lldp(self.uplink_chassis_mac, self.uplink_port_id, self.uplink, links)
        return rows, {}, lldp, {}

    def read_config(self):
        self._identify()
        if self._profile is None:
            raise ValueError(f"no NSDP profile for model {self._model!r} (supported: GS108PEv2, GS116Ev2, JGS516PE); read-only")
        tlvs = self.client.read([0x2000])
        mode_vals = [value for tag, value in tlvs if tag == 0x2000]
        if len(mode_vals) != 1 or len(mode_vals[0]) != 1:
            raise ValueError("the switch did not return a one-byte VLAN mode (TLV 0x2000)")
        mode = mode_vals[0][0]
        if mode == 0:
            raise ValueError("VLAN is disabled on the switch; set it to 802.1Q Advanced mode there first "
                             "(changing the VLAN mode resets all VLAN membership)")
        if mode in (1, 2):
            raise ValueError("the switch is in a port-based VLAN mode; set it to 802.1Q Advanced mode there first")
        if mode == 3:
            raise ValueError("the switch is in 802.1Q Basic mode; set it to 802.1Q Advanced mode there first")
        if mode != 4:
            raise ValueError(f"unknown VLAN mode {mode}")
        tags = [0x2800, 0x3000, 0x6800]
        if self._profile.lag:
            tags.append(0x8800)
        if self._profile.port_admin:
            tags.append(0x9400)
        tlvs = self.client.read(tags)
        count = len(self.ports)
        vlans = decode_vlans([value for tag, value in tlvs if tag == 0x2800], count)
        pvids = decode_pvids([value for tag, value in tlvs if tag == 0x3000], count)
        igmp_vals = [value for tag, value in tlvs if tag == 0x6800]
        if len(igmp_vals) != 1 or len(igmp_vals[0]) != 4:
            raise ValueError("the switch did not return a 4-byte IGMP snooping TLV (0x6800)")
        igmp_enabled, igmp_vid = struct.unpack(">HH", igmp_vals[0])
        lags = decode_lag([value for tag, value in tlvs if tag == 0x8800], count) if self._profile.lag else []
        admin = decode_admin([value for tag, value in tlvs if tag == 0x9400], count) \
            if self._profile.port_admin else None
        raw = Raw(count=count, mode=mode, vlans=vlans, pvids=pvids,
                  igmp_used_vid=igmp_vid if igmp_enabled else None, lags=lags, admin=admin,
                  max_vlans=self.limits["max_vlan_count"])
        self._raw = raw
        return config(raw)

    # --- fit / refuse -------------------------------------------------------------------------------------------
    def fit(self, want, notes):
        profile = self._profile
        ports = {}
        for i, port in want.ports.items():
            if not (profile is not None and profile.port_admin) and not port.enabled:
                notes.append(f"port {i}: this switch cannot disable ports over NSDP; left enabled")
                port = port._replace(enabled=True)
            if port.name is not None:
                notes.append(f"port {i}: NSDP has no port description on this model; the name is in UniFi only")
                port = port._replace(name=None)
            ports[i] = port._replace(edge="auto", guard=False, stp=True, lag=None, loop=False)
        return want._replace(priority=None, igmp=None, ports=ports)

    def refused(self, want, live):
        if self._raw is None:
            out = []
            if self._auth_blocked:
                out.append("a previous NSDP authentication failure blocks writes; fix NETGEAR_NSDP_PW and "
                           "restart the agent")
            if self._identified and self._profile is not None and self._auth is None:
                out.append(f"unsupported NSDP password scheme 0x{self._auth_flags:08x} for model "
                           f"{self._model}; writes are disabled")
            return out
        return refusals(want, live, self._raw, self.uplink, self.protect, self._profile,
                        auth=self._auth, auth_blocked=self._auth_blocked, model=self._model,
                        auth_flags=self._auth_flags, up=self._links_up)

    # --- write --------------------------------------------------------------------------------------------------
    def _encode_op(self, op, count):
        kind = op[0]
        if kind == "vlan":
            _, vid, untagged, tagged = op
            tagged = set(tagged)
            member = set(untagged) | tagged
            value = (struct.pack(">H", vid) + ports_to_bitmap(member, count)
                     + ports_to_bitmap(tagged, count))
            return 0x2800, value
        if kind == "pvid":
            _, port, vid = op
            return 0x3000, struct.pack(">BH", port, vid)
        if kind == "vlan_delete":
            _, vid = op
            return 0x2c00, struct.pack(">H", vid)
        if kind == "port_admin":
            _, port, speed, flow = op
            return 0x9400, bytes((port, speed, flow))
        raise ValueError(f"unknown NSDP planner operation {kind!r}")

    def _log_op(self, op):
        kind = op[0]
        if kind == "vlan":
            _, vid, untagged, tagged = op
            log.info("translator:   TLV 0x2800 vid=%d member=%s tagged=%s",
                     vid, sorted(set(untagged) | set(tagged)), sorted(set(tagged)))
        elif kind == "pvid":
            _, port, vid = op
            log.info("translator:   TLV 0x3000 port=%d pvid=%d", port, vid)
        elif kind == "vlan_delete":
            _, vid = op
            log.info("translator:   TLV 0x2c00 delete vid=%d", vid)
        elif kind == "port_admin":
            _, port, speed, flow = op
            log.info("translator:   TLV 0x9400 port=%d speed=%d flow=%d", port, speed, flow)

    def _send_op(self, op, count):
        tag, value = self._encode_op(op, count)
        if tag == 0x9400:
            if self._profile is None or not self._profile.port_admin:
                raise ValueError("port admin TLV 0x9400 is not supported on this model")
        elif tag not in (0x2800, 0x2c00, 0x3000):
            raise ValueError(f"refusing to send unhandled NSDP TLV 0x{tag:04x}")
        self._log_op(op)
        try:
            self.client.write([(tag, value)])
        except PermissionError:
            self._auth_blocked = True
            raise

    def differences(self, want, live):
        """portcfg.diff plus VLANs that exist on the switch but are not in the wanted target, so VLAN deletion is
        compared and confirmed exactly (portcfg.diff only reports missing VLANs)."""
        out = portcfg.diff(want, live)
        if want.vlans is not None and live.vlans is not None:
            expected = set(target(want))
            if 1 in live.vlans:
                expected.add(1)
            extra = set(live.vlans) - expected
            if extra:
                out.append(("switch", f"VLANs to remove: {portcfg.ranges(extra)}", False))
        return out

    def _differs_cfg(self, want):
        end = time.monotonic() + CONFIRM
        left = "never read back"
        while time.monotonic() < end:
            try:
                left = "; ".join(f"{where}: {words}" for where, words, _ in self.differences(want, self.read_config()))
                if not left:
                    return ""
            except polled.ERRORS as exc:
                left = str(exc)
            time.sleep(2)
        return left

    def _differs(self, want):
        return self._differs_cfg(want)

    def push(self, want, live):
        self._identify()
        if self._profile is None:
            raise ValueError(f"no NSDP profile for model {self._model!r} (supported: GS108PEv2, GS116Ev2, JGS516PE); "
                             f"read-only")
        try:
            self._links_up = self._read_links_up()
        except polled.ERRORS as exc:
            log.info("translator: cannot read the link state of %s (%s); nothing sent", self.host, exc)
            return None
        if self._raw is None:
            self.read_config()
        no = self.refused(want, live)
        if no:
            log.info("translator: NOT SENT to %s: %s", self.host, "; ".join(no))
            return False
        before = self._raw
        ops = operations(want, before, self._profile)
        log.info("translator: %d writes for %s", len(ops), self.host)
        sent = 0
        for op in ops:
            try:
                self._send_op(op, len(self.ports))
                sent += 1
            except PermissionError:
                self._auth_blocked = True
                log.info("translator: NSDP authentication failed on %s; writes are blocked until restart", self.host)
                return None if sent else False
            except polled.ERRORS as exc:
                log.info("translator: write to %s failed (%s); reading back", self.host, exc)
                break
        left = self._differs_cfg(want)
        if not left:
            return True
        log.info("translator: NOT CONFIRMED on %s (%s); writing the old settings back", self.host, left)
        try:
            self.read_config()
            now = self._raw
        except polled.ERRORS as exc:
            log.info("translator: cannot read %s to roll back (%s)", self.host, exc)
            return None
        rollback = restore(now, before, self._profile)
        log.info("translator: %d rollback writes for %s", len(rollback), self.host)
        for op in rollback:
            try:
                self._send_op(op, len(self.ports))
            except PermissionError:
                self._auth_blocked = True
                log.info("translator: NSDP authentication failed on %s during rollback; writes are blocked until "
                         "restart", self.host)
                return None
            except polled.ERRORS as exc:
                log.info("translator: rollback write to %s failed (%s); reading back", self.host, exc)
                break
        left = self._differs_cfg(config(before))
        if (self._profile is not None and self._profile.port_admin
                and before.admin is not None and self._raw is not None and self._raw.admin is not None):
            admin_left = []
            for p in range(1, before.count + 1):
                old, got = before.admin.get(p), self._raw.admin.get(p)
                if old != got:
                    got_s = "(speed=%s, flow=%s)" % got if got is not None else "(missing)"
                    old_s = "(speed=%s, flow=%s)" % old if old is not None else "(missing)"
                    admin_left.append(f"port {p} admin {got_s}, expected {old_s}")
            if admin_left:
                left = "; ".join(filter(None, [left, *admin_left]))
        if left:
            log.info("WARNING: the old settings of %s are not confirmed (%s); the switch may be in a mixed state",
                     self.host, left)
            return None
        log.info("translator: %s runs its settings from before the change again", self.host)
        return False
