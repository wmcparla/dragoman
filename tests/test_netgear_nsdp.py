"""The generic Netgear NSDP backend (agent/netgear_nsdp.py): pure codec tests, sanitized live fixtures and a
loopback fake NSDP responder for both GS108PEv2 and GS116Ev2."""

import copy
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import lifecycle
import netgear_nsdp as nsdp
import portcfg
import settings
from tests.test_portcfg import cfg

MODEL_108 = "GS108PEv2"
MODEL_116 = "GS116Ev2"
MODEL_JGS = "JGS516PE"
MAC_108 = bytes.fromhex("021122334455")
MAC_116 = bytes.fromhex("02aabbccddee")
SERIAL = b"TESTSERIAL001"


def fixture(name):
    with open(os.path.join(tests.util.FIXTURES, "netgear_nsdp", name)) as fh:
        return json.load(fh)


FIX_108 = fixture("GS108PEv2.json")
FIX_116 = fixture("GS116Ev2.json")


def fixture_body(data, tag):
    entry = data["bodies"][f"0x{tag:04x}"]
    if entry is None:
        return None
    return entry["result"], entry["body"]


def body_bytes(data, tag):
    entry = fixture_body(data, tag)
    return bytes.fromhex(entry[1])


def fdb_page(next_start, records):
    out = struct.pack(">HH", next_start, len(records))
    for iftype, ifid, vid, mac in records:
        out += struct.pack(">BBH6s", iftype, ifid, vid, bytes(mac))
    return out


# --- the fake NSDP switch ------------------------------------------------------------------------------------------

class FakeNsdp:
    """A tiny loopback UDP NSDP responder that mimics both model profiles and records every request."""

    def __init__(self, model=MODEL_108, password="password", mode=4, ports=None, max_vlans=None,
                 vlans=None, pvids=None, admin=None, lags=None, links=None, plus_utility=True,
                 auth_flags=None, igmp_vid=1, igmp_enabled=1, drop_reads=0, fdb=None, active_image=1):
        self.model = model
        self.password = password
        self.active_image = active_image
        self.ports = ports if ports is not None else (16 if model in (MODEL_116, MODEL_JGS) else 8)
        self.fdb = list(fdb) if fdb is not None else None  # None: TLV 0x0015 unsupported (stock)
        self.max_vlans = max_vlans if max_vlans is not None else (100 if model in (MODEL_116, MODEL_JGS) else 32)
        self.mac = MAC_116 if model in (MODEL_116, MODEL_JGS) else MAC_108
        self.mode = mode
        self.plus_utility = plus_utility
        self.auth_flags = auth_flags if auth_flags is not None else (0x11 if model in (MODEL_116, MODEL_JGS) else 0x01)
        if vlans is None:
            vlans = {1: (set(range(1, self.ports + 1)), set())}
        self.vlans = {vid: (set(u), set(t)) for vid, (u, t) in vlans.items()}
        self.pvids = dict(pvids) if pvids is not None else {p: 1 for p in range(1, self.ports + 1)}
        if admin is None and model in (MODEL_116, MODEL_JGS):
            admin = {p: (1, 0) for p in range(1, self.ports + 1)}
        self.admin = dict(admin) if admin is not None else None
        if lags is None:
            lags = [(i, 0, frozenset()) for i in range(1, 9)] if model in (MODEL_116, MODEL_JGS) else []
        self.lags = list(lags)
        self.links = dict(links) if links is not None else (
            {1: 5, 4: 4, 5: 4, 6: 5, 16: 5} if model in (MODEL_116, MODEL_JGS) else {8: 5})
        self.igmp_enabled, self.igmp_vid = igmp_enabled, igmp_vid
        self.seen_seqs = set()
        self.requests = []          # dicts: op, seq, tags, tlvs
        self.op3 = []               # each: parsed TLVs of one write request
        self.salts = []
        self.expected_token = None
        self.wrong_tokens = 0
        self.total_writes = 0
        self.break_on_write = None
        self.ignore_from_write = None
        self.auth_fail_on_write = None
        self.drop_reads = drop_reads
        self._salt_n = 0
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self):
        self._stop.set()
        self.thread.join(timeout=1)
        self.sock.close()

    # --- reads ---------------------------------------------------------------------------------------------------
    def _encode(self, tag, value):
        if self.model == MODEL_108 and value == b"" and tag in nsdp.TYPE_ONLY_EMPTY_TAGS:
            return struct.pack(">H", tag)
        return nsdp.build_tlv(tag, value)

    def _fdb_page(self, start):
        """Encode one TLV 0x0015 page from self.fdb records [(iftype, ifid, vid, mac6)]."""
        total = len(self.fdb)
        if start >= total:
            return struct.pack(">HH", 0xffff, 0)
        page = self.fdb[start:start + nsdp.FDB_MAX_RECORDS]
        end = start + len(page)
        next_start = end if end < total else 0xffff
        out = struct.pack(">HH", next_start, len(page))
        for iftype, ifid, vid, mac in page:
            out += struct.pack(">BBH6s", iftype, ifid, vid, bytes(mac))
        return out

    def _tag_value(self, tag, req_value=b""):
        """Return (result, value) or 'silent' for a normal read tag."""
        if self.model in (MODEL_116, MODEL_JGS) and not self.plus_utility and tag not in (0x0001, 0x0002, 0x0003, 0x0004,
                                                                            0x0005, 0x0006, 0x0007, 0x0008,
                                                                            0x000b, 0x000c, 0x000d, 0x000e,
                                                                            0x000f, 0x7400, 0x7800):
            return nsdp.RESULT_DISABLED, b""
        if tag == 0x0001:
            return 0, self.model.encode("ascii")
        if tag == 0x0002:
            return 0, b""
        if tag == 0x0003:
            return 0, b"sanitized-switch-001" if self.model in (MODEL_116, MODEL_JGS) else b""
        if tag == 0x0004:
            return 0, self.mac
        if tag == 0x0005:
            return 0, b""
        if tag in (0x0006, 0x0007, 0x0008):
            return 0, bytes.fromhex({0x0006: "c0000203", 0x0007: "ffffff00", 0x0008: "c0000201"}[tag])
        if tag == 0x000b:
            return 0, b"\x00"
        if tag == 0x000c:
            return 0, b"\x01"
        if tag == 0x000d:
            return 0, b"2.6.0.50" if self.model in (MODEL_116, MODEL_JGS) else b"1.00.12"
        if tag == 0x000e:
            return 0, b"2.6.0.43" if self.model in (MODEL_116, MODEL_JGS) else b""
        if tag == 0x000f:
            return 0, bytes((self.active_image,))
        if tag == 0x0014:
            return 0, struct.pack(">I", self.auth_flags)
        if tag == 0x0015:
            if self.model not in (MODEL_116, MODEL_JGS) or self.fdb is None:
                return nsdp.RESULT_TLV, b""
            if len(req_value) != 10:
                return nsdp.RESULT_COMMAND, b""
            token = req_value[2:10]
            if self.expected_token is None or token != self.expected_token:
                self.wrong_tokens += 1
                if self.wrong_tokens >= 3:
                    return nsdp.RESULT_LOCKOUT, b""
                return nsdp.RESULT_TOKEN, b""
            self.wrong_tokens = 0
            return 0, self._fdb_page(struct.unpack(">H", req_value[:2])[0])
        if tag == 0x0017:
            if self.model not in (MODEL_116, MODEL_JGS):
                return nsdp.RESULT_TLV, b""
            self._salt_n += 1
            salt = struct.pack(">I", 0x11223344 + self._salt_n)
            self.salts.append(salt)
            self.expected_token = nsdp.auth_v2_token(self.password, self.mac, salt)
            return 0, salt
        if tag == 0x001a:
            return nsdp.RESULT_TLV, b""
        if tag == 0x2000:
            return 0, bytes((self.mode,))
        if tag == 0x2400:
            if self.mode == 4:
                return nsdp.RESULT_COMMAND, b""
            return 0, b""
        if tag == 0x2800:
            if self.mode not in (3, 4):
                return "silent"
            out = b""
            for vid in sorted(self.vlans):
                u, t = self.vlans[vid]
                out += nsdp.build_tlv(0x2800, struct.pack(">H", vid)
                                      + nsdp.ports_to_bitmap(u | t, self.ports)
                                      + nsdp.ports_to_bitmap(t, self.ports))
            return 0, out  # marker: already-encoded concatenated TLVs handled below
        if tag == 0x3000:
            return 0, "records" if False else b"".join(
                nsdp.build_tlv(0x3000, struct.pack(">BH", p, self.pvids[p]))
                for p in range(1, self.ports + 1))
        if tag == 0x6000:
            return 0, bytes((self.ports,))
        if tag == 0x6400:
            return 0, struct.pack(">H", self.max_vlans)
        if tag == 0x6800:
            return 0, struct.pack(">HH", self.igmp_enabled, self.igmp_vid)
        if tag == 0x7400:
            return 0, bytes.fromhex("2000021fffff7ffd" if self.model in (MODEL_116, MODEL_JGS) else "000000087ffcffff")
        if tag == 0x7800:
            return 0, b"\x01" + SERIAL + (b"\x00" * 7 if self.model in (MODEL_116, MODEL_JGS) else bytes.fromhex("00001c201000a2"))
        if tag == 0x8800:
            if self.model not in (MODEL_116, MODEL_JGS):
                return 0, b""
            return 0, b"".join(nsdp.build_tlv(0x8800, bytes((i, en)) + nsdp.ports_to_bitmap(m, self.ports))
                               for i, en, m in self.lags)
        if tag == 0x9400:
            if self.model not in (MODEL_116, MODEL_JGS):
                return nsdp.RESULT_TLV, b""
            return 0, b"".join(nsdp.build_tlv(0x9400, bytes((p, *self.admin[p])))
                               for p in range(1, self.ports + 1))
        if tag == 0x0c00:
            return 0, b"".join(nsdp.build_tlv(0x0c00, bytes((p, self.links.get(p, 0), 0)))
                               for p in range(1, self.ports + 1))
        if tag == 0x1000:
            out = b""
            for p in range(1, self.ports + 1):
                vals = [1000 * p, 2000 * p, 3000 * p, 4000 * p, 5000 * p, 6000 * p]
                out += nsdp.build_tlv(0x1000, bytes((p,)) + struct.pack(">6Q", *vals))
            return 0, out
        if tag == 0xf800:
            if self.model not in (MODEL_116, MODEL_JGS):
                return nsdp.RESULT_TLV, b""
            return 0, b"\x00" if self.plus_utility else b"\x01"
        if self.model == MODEL_108 and tag in nsdp.TYPE_ONLY_EMPTY_TAGS:
            return 0, b""
        return nsdp.RESULT_TLV, b""

    def _handle_read(self, addr, seq, body):
        tlvs = nsdp.parse_tlvs(body)
        tags = [tag for tag, _ in tlvs]
        self.requests.append({"op": 1, "seq": seq, "tags": tags, "tlvs": tlvs})
        if self.drop_reads > 0:
            self.drop_reads -= 1
            return
        if self.model in (MODEL_116, MODEL_JGS) and not self.plus_utility and any(
                t not in (0x0001, 0x0002, 0x0003, 0x0004, 0x0005, 0x0006, 0x0007, 0x0008,
                          0x000b, 0x000c, 0x000d, 0x000e, 0x000f, 0x7400, 0x7800) for t in tags):
            return self._reply(addr, 2, seq, nsdp.RESULT_DISABLED, nsdp.END_MARKER)
        pieces = []
        for tag, req_value in tlvs:
            result, value = self._tag_value(tag, req_value)
            if result == "silent":
                return
            if result != 0:
                return self._reply(addr, 2, seq, result, nsdp.END_MARKER, blamed=tag)
            if tag in (0x2800,) or tag in (0x3000, 0x8800, 0x9400, 0x0c00, 0x1000):
                pieces.append(value)
            else:
                pieces.append(self._encode(tag, value))
        self._reply(addr, 2, seq, 0, b"".join(pieces) + nsdp.END_MARKER)

    # --- writes --------------------------------------------------------------------------------------------------
    def _auth_error(self, tlvs):
        if self.model == MODEL_108:
            cred = [(t, v) for t, v in tlvs if t == 0x000a]
            if not cred or cred[0][1] != nsdp.xor_password(self.password):
                return nsdp.RESULT_PASSWORD
            return None
        first_tag, first_val = tlvs[0] if tlvs else (None, None)
        if first_tag == 0x000a:
            return nsdp.RESULT_COMMAND
        if first_tag != 0x001a:
            return nsdp.RESULT_AUTH_REQUIRED
        if self.expected_token is not None and first_val == self.expected_token:
            self.wrong_tokens = 0
            return None
        self.wrong_tokens += 1
        if self.wrong_tokens >= 3:
            return nsdp.RESULT_LOCKOUT
        return nsdp.RESULT_TOKEN

    def _apply(self, tlvs):
        config = [(t, v) for t, v in tlvs if t not in (0x000a, 0x001a)]
        for tag, value in config:
            if tag == 0x2800:
                width = (self.ports + 7) // 8
                if len(value) != 2 + 2 * width:
                    return nsdp.RESULT_LENGTH
                vid = struct.unpack(">H", value[:2])[0]
                member = nsdp.bitmap_to_ports(value[2:2 + width])
                tagged = nsdp.bitmap_to_ports(value[2 + width:])
                if not tagged <= member:
                    return nsdp.RESULT_VALUE
                self.vlans[vid] = (member - tagged, tagged)
            elif tag == 0x2c00:
                vid = struct.unpack(">H", value[:2])[0]
                if vid == 1:
                    return nsdp.RESULT_VALUE
                self.vlans.pop(vid, None)
            elif tag == 0x3000:
                port, vid = struct.unpack(">BH", value)
                self.pvids[port] = vid
            elif tag == 0x9400:
                port, speed, flow = value
                if self.admin is not None:
                    self.admin[port] = (speed, flow)
        return 0

    def _handle_write(self, addr, seq, body):
        tlvs = nsdp.parse_tlvs(body)
        self.requests.append({"op": 3, "seq": seq, "tags": [t for t, _ in tlvs], "tlvs": tlvs})
        self.op3.append(tlvs)
        self.total_writes += 1
        n = self.total_writes
        if self.auth_fail_on_write == n:
            return self._reply(addr, 4, seq, nsdp.RESULT_PASSWORD, nsdp.END_MARKER)
        if self.break_on_write == n:
            return
        err = self._auth_error(tlvs)
        if err is not None:
            return self._reply(addr, 4, seq, err, nsdp.END_MARKER)
        if self.ignore_from_write is not None and n >= self.ignore_from_write:
            return self._reply(addr, 4, seq, 0, nsdp.END_MARKER)
        err = self._apply(tlvs)
        self._reply(addr, 4, seq, err, nsdp.END_MARKER)

    def _reply(self, addr, op, seq, result, body, blamed=0):
        header = bytearray(nsdp.pack_header(op, seq, nsdp.HOST_MAC, self.mac))
        struct.pack_into(">HH", header, 2, result, blamed)
        self.sock.sendto(bytes(header) + body, addr)

    def _serve(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 32 or data[24:28] != b"NSDP":
                continue
            header = nsdp.parse_reply(data)
            if header["signature"] != b"NSDP" or header["op"] not in (1, 3):
                continue
            if header["seq"] in self.seen_seqs:
                continue
            self.seen_seqs.add(header["seq"])
            if header["op"] == 1:
                self._handle_read(addr, header["seq"], data[32:])
            else:
                self._handle_write(addr, header["seq"], data[32:])


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# --- pure codec/parser tests ---------------------------------------------------------------------------------------

class CodecTest(unittest.TestCase):
    def test_header_round_trip(self):
        pkt = nsdp.pack_header(1, 0x1234)
        self.assertEqual(len(pkt), 32)
        self.assertEqual(pkt[0], 1)
        self.assertEqual(pkt[24:28], b"NSDP")
        h = nsdp.parse_reply(pkt)
        self.assertEqual((h["version"], h["op"], h["seq"]), (1, 1, 0x1234))
        self.assertEqual(h["host_mac"], nsdp.HOST_MAC)
        self.assertEqual(h["switch_mac"], b"\x00" * 6)
        self.assertEqual(h["signature"], b"NSDP")
        with self.assertRaises(ValueError):
            nsdp.parse_reply(b"\x01" * 10)

    def test_tlv_build_and_parse(self):
        self.assertEqual(nsdp.build_tlv(0x0001, b"abc"), bytes.fromhex("00010003616263"))
        body = nsdp.build_tlv(1, b"a") + nsdp.build_tlv(2, b"") + nsdp.build_tlv(1, b"b") + nsdp.END_MARKER
        self.assertEqual(nsdp.parse_tlvs(body), [(1, b"a"), (2, b""), (1, b"b")])

    def test_gs108_type_only_bodies(self):
        b1 = bytes.fromhex("0009000a001000110012000e0000ffff0000")
        self.assertEqual(nsdp.parse_tlvs(b1, nsdp.TYPE_ONLY_EMPTY_TAGS),
                         [(t, b"") for t in (0x0009, 0x000a, 0x0010, 0x0011, 0x0012, 0x000e)])
        b2 = bytes.fromhex("000e0000000a000b000101ffff0000")
        self.assertEqual(nsdp.parse_tlvs(b2, nsdp.TYPE_ONLY_EMPTY_TAGS),
                         [(0x000e, b""), (0x000a, b""), (0x000b, b"\x01")])
        b3 = bytes.fromhex("00010009475331303850457632000a000d0007312e30302e3132ffff0000")
        self.assertEqual(nsdp.parse_tlvs(b3, nsdp.TYPE_ONLY_EMPTY_TAGS),
                         [(0x0001, b"GS108PEv2"), (0x000a, b""), (0x000d, b"1.00.12")])

    def test_truncated_and_missing_terminator(self):
        for body in (b"", bytes.fromhex("000100"), bytes.fromhex("0001000947"),
                     bytes.fromhex("00010000"), bytes.fromhex("00010000ff")):
            with self.assertRaises(ValueError):
                nsdp.parse_tlvs(body)
        with self.assertRaisesRegex(ValueError, "truncated"):
            nsdp.parse_tlvs(bytes.fromhex("0001000947"))
        with self.assertRaisesRegex(ValueError, "truncated"):
            nsdp.parse_tlvs(bytes.fromhex("00010000ff"))
        with self.assertRaisesRegex(ValueError, "end marker"):
            nsdp.parse_tlvs(bytes.fromhex("00010000"))

    def test_password_vectors(self):
        self.assertEqual(nsdp.xor_password("password").hex(), "3e15140124021316")
        self.assertEqual(nsdp.xor_password("admin").hex(), "2f100a1b3d")
        self.assertEqual(nsdp.xor_password(""), b"")
        self.assertEqual(nsdp.xor_password("a" * 19), bytes(c ^ nsdp.XOR_KEY[i % 19]
                                                           for i, c in enumerate(b"a" * 19)))
        with self.assertRaises(ValueError):
            nsdp.xor_password("a" * 20)
        with self.assertRaises(ValueError):
            nsdp.xor_password("päss")

    def test_auth_v2_vectors(self):
        self.assertEqual(nsdp.auth_v2_token("password", bytes.fromhex("001122334455"),
                                            bytes.fromhex("01020304")).hex(), "212905124342636f")
        self.assertEqual(nsdp.auth_v2_token("password", bytes.fromhex("021122334455"),
                                            bytes.fromhex("11223344")).hex(), "514b25223320435f")
        self.assertEqual(nsdp.auth_v2_token("password", bytes.fromhex("02aabbccddee"),
                                            bytes.fromhex("11223344")).hex(), "51d2430033b9257d")
        with self.assertRaises(ValueError):
            nsdp.auth_v2_token("a" * 20, bytes(6), bytes(4))
        with self.assertRaises(ValueError):
            nsdp.auth_v2_token("päss", bytes(6), bytes(4))

    def test_bitmaps(self):
        self.assertEqual(nsdp.ports_to_bitmap({1, 8}, 8), b"\x81")
        self.assertEqual(nsdp.ports_to_bitmap({9, 16}, 16), b"\x00\x81")
        self.assertEqual(nsdp.bitmap_to_ports(b"\x81"), {1, 8})
        self.assertEqual(nsdp.bitmap_to_ports(b"\x00\x81"), {9, 16})
        for ports in (8, 16):
            want = set(range(1, ports + 1))
            self.assertEqual(nsdp.bitmap_to_ports(nsdp.ports_to_bitmap(want, ports)), want)
        with self.assertRaises(ValueError):
            nsdp.ports_to_bitmap({9}, 8)

    def test_decoders_from_fixtures(self):
        links = nsdp.decode_link([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_108, 0x0c00), nsdp.TYPE_ONLY_EMPTY_TAGS) if t == 0x0c00], 8)
        self.assertEqual([r["port"] for r in links], list(range(1, 9)))
        self.assertFalse(links[0]["up"])
        self.assertTrue(links[7]["up"])
        self.assertEqual(links[7]["speed"], 1000)
        self.assertTrue(links[7]["full_duplex"])

        links116 = nsdp.decode_link([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_116, 0x0c00)) if t == 0x0c00], 16)
        self.assertEqual({p: links116[p - 1]["speed"] for p in (1, 4, 5, 6, 16)},
                         {1: 1000, 4: 100, 5: 100, 6: 1000, 16: 1000})
        with self.assertRaises(ValueError):
            nsdp.decode_link([bytes((1, 99, 0))], 1)

        stats = nsdp.decode_stats([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_116, 0x1000)) if t == 0x1000], 16)
        self.assertEqual(len(stats), 16)
        self.assertEqual(stats[0]["port"], 1)

        vlans = nsdp.decode_vlans([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_116, 0x2800)) if t == 0x2800], 16)
        self.assertEqual(set(vlans), {1, 2, 3, 4, 5, 10})
        self.assertEqual(vlans[2], (frozenset({2}), frozenset({1, 3, 4})))
        with self.assertRaises(ValueError):
            nsdp.decode_vlans([struct.pack(">H", 2) + b"\x00\x80"], 8)  # tagged not member
        with self.assertRaises(ValueError):
            nsdp.decode_vlans([struct.pack(">H", 2) + b"\x80\x00"], 8)  # missing VLAN 1
        with self.assertRaises(ValueError):
            nsdp.decode_vlans([struct.pack(">H", 1) + b"\x80\x00"], 16)  # wrong width

        pvids = nsdp.decode_pvids([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_116, 0x3000)) if t == 0x3000], 16)
        self.assertEqual(pvids[10], 10)
        self.assertEqual({p: pvids[p] for p in (14, 15, 16)}, {14: 4, 15: 4, 16: 1})
        self.assertEqual(pvids[1], 1)

        lags = nsdp.decode_lag([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_116, 0x8800)) if t == 0x8800], 16)
        self.assertEqual(len(lags), 8)
        self.assertTrue(all(en == 0 and not members for _i, en, members in lags))

        admin = nsdp.decode_admin([v for t, v in nsdp.parse_tlvs(
            body_bytes(FIX_116, 0x9400)) if t == 0x9400], 16)
        self.assertEqual(admin[1], (1, 0))
        self.assertEqual(len(admin), 16)

        def value_of(data, tag):
            kind = nsdp.PROFILES[MODEL_108].type_only_empty_tags if data is FIX_108 else frozenset()
            tlvs = nsdp.parse_tlvs(body_bytes(data, tag), kind)
            return next(v for t, v in tlvs if t == tag)

        self.assertEqual(nsdp.decode_tlv_bitmap(value_of(FIX_108, 0x7400)),
                         set(range(1, 17)) | set(range(19, 32)) | {36})
        bits116 = nsdp.decode_tlv_bitmap(value_of(FIX_116, 0x7400))
        self.assertIn(37, bits116)
        self.assertIn(42, bits116)
        self.assertIn(62, bits116)
        self.assertNotIn(16, bits116)

    def test_fdb_page_decode_and_limits(self):
        macs = [bytes.fromhex(f"02000000{i:04x}") for i in range(1, 8)]
        records = [(1, 3, 120, macs[0]), (2, 1, 1, macs[1])]
        next_start, decoded = nsdp.decode_fdb_page(fdb_page(6, records))
        self.assertEqual(next_start, 6)
        self.assertEqual(decoded, [
            {"iftype": 1, "ifid": 3, "vlan": 120, "mac": "02:00:00:00:00:01"},
            {"iftype": 2, "ifid": 1, "vlan": 1, "mac": "02:00:00:00:00:02"},
        ])
        # The exact 6-record page is the 64-byte maximum.
        six = [(1, p, p, macs[p - 1]) for p in range(1, 7)]
        value = fdb_page(0xffff, six)
        self.assertEqual(len(value), 64)
        self.assertEqual(nsdp.decode_fdb_page(value), (0xffff, [
            {"iftype": 1, "ifid": p, "vlan": p, "mac": f"02:00:00:00:00:{p:02x}"}
            for p in range(1, 7)]))
        # Empty/out-of-range page is exactly 4 bytes.
        self.assertEqual(nsdp.decode_fdb_page(struct.pack(">HH", 0xffff, 0)), (0xffff, []))
        for bad in (b"", b"\x00\x00\x00", struct.pack(">HH", 0xffff, 1) + b"\x00" * 9,
                    fdb_page(0xffff, records[:1]) + b"\x00"):
            with self.assertRaises(ValueError):
                nsdp.decode_fdb_page(bad)
        with self.assertRaisesRegex(ValueError, "longer than 64"):
            nsdp.decode_fdb_page(struct.pack(">HH", 0xffff, 0) + b"\x00" * 61)
        with self.assertRaisesRegex(ValueError, "at most 6"):
            nsdp.decode_fdb_page(struct.pack(">HH", 0xffff, 7) + b"\x00" * 60)
        with self.assertRaisesRegex(ValueError, "need 24 bytes"):
            nsdp.decode_fdb_page(struct.pack(">HH", 0xffff, 2) + b"\x00" * 10)

    def test_fdb_paging_cursors_and_guards(self):
        mac = lambda n: bytes((0x02, 0, 0, 0, n >> 8, n & 0xff))
        raw = [(1, (n % 16) + 1, 1, mac(n)) for n in range(14)]
        cursors = []

        def read_page(cursor):
            cursors.append(cursor)
            page = raw[cursor:cursor + 6]
            next_start = cursor + len(page) if cursor + len(page) < len(raw) else 0xffff
            return fdb_page(next_start, page)

        records = nsdp.read_fdb_pages(read_page)
        self.assertEqual(cursors, [0, 6, 12])
        self.assertEqual([r["mac"] for r in records], [f"02:00:00:00:{n >> 8:02x}:{n & 0xff:02x}"
                                                       for n in range(14)])
        self.assertEqual(len(nsdp.read_fdb_pages(lambda start: fdb_page(0xffff, raw[:6]))), 6)
        self.assertEqual(len(nsdp.read_fdb_pages(lambda start: fdb_page(0xffff, []))), 0)

        # Non-advancing, skipped and cyclic cursors are rejected.
        for page in (fdb_page(0, raw[:1]), fdb_page(2, raw[:1])):
            with self.assertRaisesRegex(ValueError, "next_start"):
                nsdp.read_fdb_pages(lambda start, p=page: p)
        with self.assertRaisesRegex(ValueError, "next_start"):
            nsdp.read_fdb_pages(lambda start: fdb_page(1, raw[:1]))
        with self.assertRaisesRegex(ValueError, "exceeds 6 entries"):
            nsdp.read_fdb_pages(read_page, max_entries=6)

    def test_fdb_paging_ends_after_its_time(self):
        clock, cursors = [1000.0], []

        def slow_page(cursor):    # one record a page, one second each, without end
            cursors.append(cursor)
            clock[0] += 1
            return fdb_page(cursor + 1, [(1, 1, 1, bytes((2, 0, 0, 0, cursor >> 8, cursor & 0xff)))])

        with mock.patch.object(nsdp.time, "monotonic", lambda: clock[0]):
            with self.assertRaisesRegex(TimeoutError, "not read within 30 s"):
                nsdp.read_fdb_pages(slow_page)
        self.assertEqual(len(cursors), 31)

    def test_fdb_group_records_to_ports(self):
        records = [
            {"iftype": 1, "ifid": 0, "vlan": 1, "mac": "02:00:00:00:00:06"},
            {"iftype": 1, "ifid": 1, "vlan": 1, "mac": "02:00:00:00:00:01"},
            {"iftype": 1, "ifid": 16, "vlan": 140, "mac": "02:00:00:00:00:02"},
            {"iftype": 2, "ifid": 1, "vlan": 1, "mac": "02:00:00:00:00:03"},
            {"iftype": 9, "ifid": 2, "vlan": 1, "mac": "02:00:00:00:00:04"},
            {"iftype": 1, "ifid": 17, "vlan": 1, "mac": "02:00:00:00:00:05"},
        ]
        tables = nsdp.fdb_port_tables(records, 16)
        self.assertEqual(set(tables), set(range(1, 17)))
        self.assertEqual(tables[1], [{"mac": "02:00:00:00:00:01", "vlan": 1, "static": False, "age": 0}])
        self.assertEqual(tables[16], [{"mac": "02:00:00:00:00:02", "vlan": 140, "static": False, "age": 0}])
        self.assertEqual(sum(len(v) for v in tables.values()), 2)
        self.assertEqual([rec["mac"] for table in tables.values() for rec in table],
                         ["02:00:00:00:00:01", "02:00:00:00:00:02"])
        with self.assertRaises(ValueError):
            nsdp.fdb_port_tables([], 0)

    def test_active_firmware_version(self):
        self.assertEqual(nsdp.active_firmware_version({0x000d: b"2.6.0.50", 0x000e: b"2.6.0.43", 0x000f: b"\x01"}),
                         "2.6.0.50")
        self.assertEqual(nsdp.active_firmware_version({0x000d: b"2.6.0.50", 0x000e: b"2.6.0.50p1", 0x000f: b"\x02"}),
                         "2.6.0.50p1")
        self.assertEqual(nsdp.active_firmware_version({0x000d: b"2.6.0.50"}), "2.6.0.50")
        self.assertEqual(nsdp.active_firmware_version({0x000d: b"\xff\xfe"}), "fffe")

    def test_profiles(self):
        self.assertEqual(nsdp.PROFILES[MODEL_108].ports, 8)
        self.assertEqual(nsdp.PROFILES[MODEL_108].max_vlans, 32)
        self.assertEqual(nsdp.PROFILES[MODEL_108].auth, "xor-v1")
        self.assertFalse(nsdp.PROFILES[MODEL_108].port_admin)
        self.assertEqual(nsdp.PROFILES[MODEL_108].type_only_empty_tags, nsdp.TYPE_ONLY_EMPTY_TAGS)
        self.assertEqual(nsdp.PROFILES[MODEL_116].ports, 16)
        self.assertEqual(nsdp.PROFILES[MODEL_116].max_vlans, 100)
        self.assertEqual(nsdp.PROFILES[MODEL_116].auth, "auth-v2")
        self.assertTrue(nsdp.PROFILES[MODEL_116].plus_utility_gate)
        self.assertTrue(nsdp.PROFILES[MODEL_116].port_admin)
        self.assertTrue(nsdp.PROFILES[MODEL_116].lag)
        self.assertTrue(nsdp.PROFILES[MODEL_116].fdb)
        self.assertFalse(nsdp.PROFILES[MODEL_108].fdb)
        self.assertEqual(nsdp.PROFILES[MODEL_116].type_only_empty_tags, frozenset())
        jgs = nsdp.PROFILES[MODEL_JGS]
        self.assertEqual((jgs.ports, jgs.max_vlans, jgs.auth, jgs.plus_utility_gate,
                          jgs.port_admin, jgs.lag, jgs.fdb),
                         (16, 100, "auth-v2", True, True, True, True))

    def test_fixtures_are_sanitized(self):
        raw = open(os.path.join(tests.util.FIXTURES, "netgear_nsdp", "GS108PEv2.json")).read().lower()
        raw += open(os.path.join(tests.util.FIXTURES, "netgear_nsdp", "GS116Ev2.json")).read().lower()
        # Fixtures hold the documented placeholder identifiers, never live lab values.
        for placeholder in ("021122334455", "02aabbccddee",
                            "5445535453455249414c303031",
                            "73616e6974697a65642d7377697463682d303031"):
            self.assertIn(placeholder, raw)
        self.assertNotRegex(raw, r"10\.0\.0\.\d+")


class ClientTest(unittest.TestCase):
    def client(self, fake, **kw):
        p = free_udp_port()
        kw.setdefault("timeout", 0.2)
        c = nsdp.NsdpClient("127.0.0.1", fake.port, p, **kw)
        return c

    def fake(self, **kw):
        f = FakeNsdp(**kw)
        self.addCleanup(f.close)
        return f

    def test_read_batches_and_type_only(self):
        f = self.fake(model=MODEL_108)
        c = self.client(f, type_only_tags=nsdp.TYPE_ONLY_EMPTY_TAGS)
        got = dict(c.read([0x0001, 0x0004, 0x6000]))
        self.assertEqual(got[0x0001], b"GS108PEv2")
        self.assertEqual(got[0x0004], MAC_108)
        self.assertEqual(got[0x6000], b"\x08")
        self.assertEqual(c.read([0x0009, 0x000a, 0x0010]), [(0x0009, b""), (0x000a, b""), (0x0010, b"")])
        self.assertEqual(c.switch_mac, b"\x00" * 6)    # the backend sets it, from its identity read
        self.assertTrue(all(req["seq"] in f.seen_seqs for req in f.requests))

    def test_an_authentication_failure_as_answer_to_a_read_blocks_nothing(self):
        f = self.fake(model=MODEL_116)
        c = self.client(f, password="password", auth="auth-v2")
        c.switch_mac = MAC_116
        answer = f._tag_value
        for result in (nsdp.RESULT_PASSWORD, nsdp.RESULT_TOKEN, nsdp.RESULT_LOCKOUT):
            f._tag_value = lambda tag, req_value=b"", result=result: (result, b"")
            for read in (lambda: c.read([0x0c00]), lambda: c.read_single(0x0c00), c.read_salt,
                         lambda: c.read_with_value(0x0015, b"\x00\x00"), lambda: c.write([(0x3000, b"\x02\x00\x01")])):
                with self.assertRaisesRegex(ValueError, "without a credential"):
                    read()
            self.assertFalse(c.auth_blocked)
        f._tag_value = answer
        c.write([(0x3000, struct.pack(">BH", 2, 1))])
        self.assertEqual((len(f.op3), f.wrong_tokens), (1, 0))

    def test_unique_sequence_skips_zero_and_fake_drops_duplicates(self):
        c = nsdp.NsdpClient("127.0.0.1", 1, 63321)
        c._seq = 0xfffe
        self.assertEqual(c._next_seq(), 0xffff)
        self.assertEqual(c._next_seq(), 1)
        f = self.fake(model=MODEL_108, drop_reads=1)
        c = self.client(f)
        got = c.read([0x0001])
        self.assertEqual(got[0][1], b"GS108PEv2")
        reads = [r for r in f.requests if r["op"] == 1]
        self.assertEqual(len(reads), 2)
        self.assertNotEqual(reads[0]["seq"], reads[1]["seq"])

    def test_error_results(self):
        f108 = self.fake(model=MODEL_108)
        c108 = self.client(f108, type_only_tags=nsdp.TYPE_ONLY_EMPTY_TAGS)
        with self.assertRaisesRegex(ValueError, "TLV 0x0015 not supported"):
            c108.read([0x0015])
        f116 = self.fake(model=MODEL_116)
        c116 = self.client(f116)
        with self.assertRaisesRegex(ValueError, "not supported in current state"):
            c116.read([0x2400])
        f116.plus_utility = False
        with self.assertRaisesRegex(ValueError, "Plus Utility"):
            c116.read([0x0c00])

    def test_read_with_value_and_fdb_retry(self):
        f = self.fake(model=MODEL_116, fdb=[(1, 3, 120, bytes.fromhex("020000000001"))])
        c = self.client(f, password="password", auth="auth-v2")
        salt = c.read_salt()
        value = struct.pack(">H", 0) + nsdp.auth_v2_token("password", MAC_116, salt)
        f.drop_reads = 1  # drop the first FDB request, then retry with the same request value
        got = c.read_with_value(0x0015, value)
        self.assertEqual(len(got), 1)
        tag, page = got[0]
        self.assertEqual(tag, 0x0015)
        self.assertEqual(nsdp.decode_fdb_page(page), (0xffff, [
            {"iftype": 1, "ifid": 3, "vlan": 120, "mac": "02:00:00:00:00:01"}]))
        reads = [r for r in f.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(reads), 2)  # dropped then retried with a fresh sequence
        self.assertTrue(all(req["tlvs"] == [(0x0015, value)] for req in reads))
        self.assertEqual(len(value), 10)
        self.assertNotEqual(reads[0]["seq"], reads[1]["seq"])
        f_stock = self.fake(model=MODEL_116)
        with self.assertRaisesRegex(ValueError, "TLV 0x0015 not supported"):
            self.client(f_stock).read_with_value(0x0015, struct.pack(">H", 0) + b"\x00" * 8)
        f_empty = self.fake(model=MODEL_116, fdb=[])
        c_empty = self.client(f_empty, password="password", auth="auth-v2")
        salt = c_empty.read_salt()
        tag, page = c_empty.read_with_value(
            0x0015, struct.pack(">H", 99) + nsdp.auth_v2_token("password", MAC_116, salt))[0]
        self.assertEqual(tag, 0x0015)
        self.assertEqual(nsdp.decode_fdb_page(page), (0xffff, []))

    def test_fdb_requires_10_byte_request_and_token_lockout(self):
        f = self.fake(model=MODEL_116, fdb=[(1, 1, 1, bytes.fromhex("020000000001"))])
        c = self.client(f, password="password", auth="auth-v2")
        c.switch_mac = MAC_116
        c.read_salt()
        with self.assertRaisesRegex(ValueError, "not supported in current state"):
            c.read_with_value(0x0015, struct.pack(">H", 0))  # 2-byte unauthenticated request
        for expected_result, message in ((nsdp.RESULT_TOKEN, "token"),
                                         (nsdp.RESULT_TOKEN, "token"),
                                         (nsdp.RESULT_LOCKOUT, "locked out")):
            salt = c.read_salt()
            token = nsdp.auth_v2_token("wrong", MAC_116, salt)
            with self.assertRaisesRegex(PermissionError, message):
                c.read_with_value(0x0015, struct.pack(">H", 0) + token, credential=True)
            self.assertTrue(c.auth_blocked)
        self.assertEqual(f.wrong_tokens, 3)

    def test_second_bind_fails_without_reuseaddr(self):
        c1 = nsdp.NsdpClient("127.0.0.1", 1, free_udp_port())
        s1 = c1._socket()
        try:
            c2 = nsdp.NsdpClient("127.0.0.1", 1, c1.client_port)
            with self.assertRaisesRegex(OSError, "cannot bind UDP"):
                c2._socket()
        finally:
            s1.close()

    def test_auth_v2_salt_and_writes(self):
        f = self.fake(model=MODEL_116, password="password")
        c = self.client(f, password="password", auth="auth-v2")
        c.switch_mac = MAC_116
        s1, s2 = c.read_salt(), c.read_salt()
        self.assertEqual(len(s1), 4)
        self.assertNotEqual(s1, s2)
        # Salt changed; the cached token belongs to the last salt.
        f.expected_token = nsdp.auth_v2_token("password", MAC_116, s2)
        c.write([(0x3000, struct.pack(">BH", 2, 5))])
        write_req = [r for r in f.requests if r["op"] == 3][0]
        self.assertEqual(write_req["tags"][0], 0x001a)
        self.assertEqual(f.pvids[2], 5)
        # Every write reads a fresh salt first.
        w0 = len(f.op3)
        c.write([(0x3000, struct.pack(">BH", 2, 6))])
        self.assertEqual(len(f.op3), w0 + 1)
        self.assertTrue(f.salts[-1] != s2)

    def test_wrong_tokens_and_lockout(self):
        f = self.fake(model=MODEL_116, password="right")
        for expected_result in (nsdp.RESULT_TOKEN, nsdp.RESULT_TOKEN, nsdp.RESULT_LOCKOUT):
            c = self.client(f, password="wrong", auth="auth-v2")
            c.switch_mac = MAC_116
            with self.assertRaises(PermissionError) as cm:
                c.write([(0x3000, struct.pack(">BH", 2, 1))])
            self.assertIn("NETGEAR_NSDP_PW", str(cm.exception))
            self.assertNotIn("wrong", str(cm.exception))
            self.assertTrue(c.auth_blocked)
            with self.assertRaises(PermissionError):
                c.write([(0x3000, struct.pack(">BH", 2, 1))])
        self.assertEqual(f.wrong_tokens, 3)

    def test_gs108_xor_write_and_auth_failure(self):
        f = self.fake(model=MODEL_108, password="password")
        c = self.client(f, password="password", auth="xor-v1")
        c.switch_mac = MAC_108
        c.write([(0x3000, struct.pack(">BH", 2, 1))])
        self.assertEqual(f.requests[-1]["tags"][0], 0x000a)
        wrong = self.client(f, password="wrong", auth="xor-v1")
        wrong.switch_mac = MAC_108
        with self.assertRaises(PermissionError) as cm:
            wrong.write([(0x3000, struct.pack(">BH", 2, 1))])
        self.assertIn("NETGEAR_NSDP_PW", str(cm.exception))
        self.assertNotIn("wrong", str(cm.exception))

    def test_writes_are_not_retried(self):
        f = self.fake(model=MODEL_108, password="password")
        f.break_on_write = 1
        c = self.client(f, password="password", auth="xor-v1")
        c.switch_mac = MAC_108
        with self.assertRaises(TimeoutError):
            c.write([(0x3000, struct.pack(">BH", 2, 1))])
        self.assertEqual(len([r for r in f.requests if r["op"] == 3]), 1)


# --- backend tests -------------------------------------------------------------------------------------------------

NETS = [(1, "untagged"), (120, "tagged"), (140, "tagged")]


def access(network):
    return {f"@{n}": "untagged" if n == network else "exclude" for n in (1, 2, 3)} | {"pvid": NETS[network - 1][0]}


class BackendTest(unittest.TestCase):
    def start(self, model=MODEL_108, apply="1", first="apply", protect="", password="password",
              uplink=None, state=None, env_overrides=None, **fakekw):
        self.fake = FakeNsdp(model=model, password=password, **fakekw)
        self.addCleanup(self.fake.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        uplink = uplink if uplink is not None else (16 if model in (MODEL_116, MODEL_JGS) else 8)
        env = {
            "NETGEAR_NSDP_HOST": "127.0.0.1",
            "NETGEAR_NSDP_PORT": str(self.fake.port),
            "NETGEAR_NSDP_CLIENT_PORT": str(free_udp_port()),
            "NETGEAR_NSDP_PW": password,
            "NETGEAR_NSDP_UPLINK": str(uplink),
            "NETGEAR_NSDP_PROTECT": protect,
            "NETGEAR_NSDP_APPLY": apply,
            "FIRST_PUSH": first,
            **(env_overrides or {}),
        }
        real_sleep = time.sleep
        patches = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(nsdp, "CONFIRM", 0.15),
            mock.patch.object(nsdp.time, "sleep", lambda _s: real_sleep(0.005)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.b = nsdp.NetgearNsdpBackend(self.tmp)
        self.b.client.timeout = 0.15
        return self.b

    def nets(self, model=MODEL_116):
        return [(1, "untagged"), (120, "tagged"), (140, "tagged")]

    def want_config(self, ports, nets=None):
        nets = nets or NETS
        return portcfg.parse(cfg(ports, nets=nets), len(ports))

    def apply_ports(self, ports, nets=None):
        nets = nets or NETS
        want, notes = self.want_config(ports, nets)
        return self.b.apply(cfg(ports, nets=nets))

    def same108(self):
        return {i: access(1) for i in range(1, 9)}

    # --- reading ------------------------------------------------------------------------------------------------
    def test_read_state_and_config_gs108(self):
        b = self.start(model=MODEL_108)
        b.tick()
        rows = b.table()
        self.assertEqual(len(rows), 8)
        self.assertEqual([r["port_idx"] for r in rows], list(range(1, 9)))
        self.assertEqual([r["name"] for r in rows], [f"Port {i}" for i in range(1, 9)])
        self.assertEqual((rows[7]["up"], rows[7]["speed"]), (True, 1000))
        self.assertEqual((rows[0]["up"], rows[0]["speed"]), (False, 0))
        self.assertEqual((rows[0]["rx_bytes"], rows[0]["tx_bytes"], rows[0]["rx_errors"]),
                         (1000, 2000, 6000))
        self.assertEqual([r["port_idx"] for r in rows if r["is_uplink"]], [8])
        self.assertEqual(b.limits["max_vlan_count"], 32)
        self.assertEqual(b._auth, "xor-v1")
        c = b.read_config()
        self.assertEqual(c.vlans, frozenset({1}))
        self.assertEqual(c.ports[1], portcfg.Port(native=1, tagged=frozenset()))

    def test_read_state_and_config_gs116(self):
        b = self.start(model=MODEL_116, admin={**{p: (1, 0) for p in range(1, 17)}, 7: (0, 1)})
        b.tick()
        rows = b.table()
        self.assertEqual(len(rows), 16)
        self.assertTrue(rows[0]["up"])
        self.assertEqual(rows[0]["speed"], 1000)
        self.assertEqual(rows[3]["speed"], 100)
        self.assertFalse(rows[6]["enable"])
        self.assertEqual(rows[6]["rx_bytes"], 7000)
        self.assertTrue(rows[15]["is_uplink"])
        self.assertEqual(b.limits["max_vlan_count"], 100)
        self.assertEqual(b._auth, "auth-v2")
        c = b.read_config()
        self.assertEqual(c.ports[1].native, 1)
        self.assertTrue(c.ports[7].enabled is False)

    def test_identify_logs_active_image_version(self):
        b = self.start(model=MODEL_116, active_image=2)
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            b._identify()
        self.assertTrue(any("firmware 2.6.0.43" in line for line in logs.output), logs.output)

    def test_read_state_gs116_fdb_pages_and_grouping(self):
        mac = lambda n: bytes((0x02, 0, 0, 0, n >> 8, n & 0xff))
        fdb = [
            (1, 3, 120, mac(1)),
            (1, 16, 1, mac(2)),
            (2, 1, 1, mac(3)),  # trunk: skipped, not misattributed
            (9, 2, 1, mac(4)),  # unknown iftype: skipped
            (1, 1, 1, mac(5)),
            (1, 1, 2, mac(6)),
            (1, 2, 1, mac(7)),
            (1, 4, 1, mac(8)),
            (1, 5, 1, mac(9)),
            (1, 6, 1, mac(10)),
            (1, 7, 1, mac(11)),
            (1, 8, 1, mac(12)),
            (1, 9, 1, mac(13)),
            (1, 10, 1, mac(14)),  # 14 entries -> cursors 0, 6, 12
        ]
        b = self.start(model=MODEL_116, fdb=fdb)
        b.tick()
        rows = b.table()
        self.assertEqual(rows[2]["mac_table"], [
            {"mac": "02:00:00:00:00:01", "vlan": 120, "static": False, "age": 0}])
        self.assertEqual(rows[0]["mac_table"], [
            {"mac": "02:00:00:00:00:05", "vlan": 1, "static": False, "age": 0},
            {"mac": "02:00:00:00:00:06", "vlan": 2, "static": False, "age": 0},
        ])
        self.assertEqual(rows[15]["mac_table"], [
            {"mac": "02:00:00:00:00:02", "vlan": 1, "static": False, "age": 0}])
        self.assertEqual(rows[1]["mac_table_count"], 1)
        self.assertTrue(all(r["mac_table_count"] == len(r["mac_table"]) for r in rows))
        macs = [entry["mac"] for row in rows for entry in row["mac_table"]]
        self.assertNotIn("02:00:00:00:00:03", macs)
        self.assertNotIn("02:00:00:00:00:04", macs)
        self.assertEqual(len(macs), 12)
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(self.fake.salts), 3)
        expected = [
            [(0x0015, struct.pack(">H", cursor)
              + nsdp.auth_v2_token("password", MAC_116, salt))]
            for cursor, salt in zip((0, 6, 12), self.fake.salts)
        ]
        self.assertEqual([r["tlvs"] for r in fdb_requests], expected)
        sequence = [r["tags"][0] for r in self.fake.requests
                    if r.get("tags") in ([0x0017], [0x0015])]
        self.assertEqual(sequence, [0x0017, 0x0015] * 3)

    def test_read_state_gs116_fdb_ifid_zero_is_skipped_without_shifting(self):
        mac = lambda n: bytes((0x02, 0, 0, 0, n >> 8, n & 0xff))
        b = self.start(model=MODEL_116, fdb=[(1, 0, 1, mac(1)), (1, 1, 2, mac(2)), (1, 15, 3, mac(3))])
        rows = b.read_state()[0]
        self.assertEqual(rows[0]["mac_table"], [
            {"mac": "02:00:00:00:00:02", "vlan": 2, "static": False, "age": 0}])
        self.assertEqual(rows[14]["mac_table"], [
            {"mac": "02:00:00:00:00:03", "vlan": 3, "static": False, "age": 0}])
        self.assertTrue(all(r["mac_table"] == [] for r in rows[1:14]))
        self.assertEqual(rows[15]["mac_table"], [])
        self.assertEqual(len(self.fake.salts), 1)
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(fdb_requests[0]["tlvs"], [
            (0x0015, struct.pack(">H", 0)
             + nsdp.auth_v2_token("password", MAC_116, self.fake.salts[0]))])

    def test_read_state_gs116_fdb_empty_supported_table(self):
        b = self.start(model=MODEL_116, fdb=[])
        rows = b.read_state()[0]
        self.assertEqual(len(rows), 16)
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows))
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(fdb_requests), 1)
        self.assertEqual(len(self.fake.salts), 1)
        self.assertEqual(fdb_requests[0]["tlvs"], [
            (0x0015, struct.pack(">H", 0)
             + nsdp.auth_v2_token("password", MAC_116, self.fake.salts[0]))])

    def test_read_state_gs116_stock_fdb_unsupported(self):
        b = self.start(model=MODEL_116)  # FakeNsdp fdb=None answers 0x0300 TLV unsupported
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows = b.read_state()[0]
            rows2 = b.read_state()[0]
        self.assertEqual(len(rows), 16)
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows))
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows2))
        notes = [line for line in logs.output if "FDB TLV 0x0015" in line]
        self.assertEqual(len(notes), 1)
        self.assertIn("not supported", notes[0])
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(fdb_requests), 1)
        self.assertTrue(all(len(r["tlvs"][0][1]) == 10 for r in fdb_requests))
        sequence = [r["tags"][0] for r in self.fake.requests
                    if r.get("tags") in ([0x0017], [0x0015])]
        self.assertEqual(sequence, [0x0017, 0x0015])

    def test_read_state_gs116_malformed_fdb_keeps_last_good_table(self):
        good = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, fdb=good)
        rows = b.read_state()[0]
        self.assertEqual(rows[1]["mac_table_count"], 1)
        self.assertTrue(all(len(r["tlvs"][0][1]) == 10 for r in self.fake.requests
                            if 0x0015 in r.get("tags", [])))
        orig = self.fake._tag_value

        def bad(tag, req_value=b""):
            if tag == 0x0015:
                return 0, struct.pack(">HH", 0xffff, 2)  # claims 2 records without their 20 bytes
            return orig(tag, req_value)

        self.fake._tag_value = bad
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows2 = b.read_state()[0]
        self.assertEqual(rows2[1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("cannot read FDB TLV 0x0015", "\n".join(logs.output))
        self.assertIn("need 24 bytes", "\n".join(logs.output))
        self.fake._tag_value = orig
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs2:
            rows3 = b.read_state()[0]
        self.assertEqual(rows3[1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("FDB TLV 0x0015 reads work again", "\n".join(logs2.output))

    def test_read_state_gs116_fdb_failures_keep_table_then_clear_after_stale_after(self):
        good = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, fdb=good)
        rows = b.read_state()[0]
        self.assertEqual(rows[1]["mac_table_count"], 1)
        orig = self.fake._tag_value

        def bad(tag, req_value=b""):
            if tag == 0x0015:
                return 0, struct.pack(">HH", 0xffff, 2)  # malformed: claims two records without their bytes
            return orig(tag, req_value)

        self.fake._tag_value = bad
        with mock.patch.object(nsdp, "FDB_STALE_AFTER", 1000):
            with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
                rows2 = b.read_state()[0]
        self.assertEqual(rows2[1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("keeping the last MAC table", "\n".join(logs.output))
        with mock.patch.object(nsdp, "FDB_STALE_AFTER", 0):
            with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs2:
                rows3 = b.read_state()[0]
                rows4 = b.read_state()[0]
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows3))
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows4))
        cleared = [line for line in logs2.output if "last MAC table cleared" in line]
        self.assertEqual(len(cleared), 1, logs2.output)
        self.assertNotIn("cannot read FDB TLV 0x0015", "\n".join(logs2.output))  # failure message already logged once

    def test_read_state_gs116_fdb_auth_failure_clears_after_stale_after_while_blocked(self):
        fdb = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, fdb=fdb)
        rows = b.read_state()[0]
        self.assertEqual(rows[1]["mac_table_count"], 1)
        b.client.password = "wrong"
        with self.assertLogs("dragoman.netgear_nsdp", "INFO"):
            rows2 = b.read_state()[0]
        self.assertTrue(b.client.auth_blocked)
        self.assertEqual(rows2[1]["mac_table"], rows[1]["mac_table"])
        fdb_before = len([r for r in self.fake.requests if 0x0015 in r.get("tags", [])])
        salt_before = len(self.fake.salts)
        with mock.patch.object(nsdp, "FDB_STALE_AFTER", 0):
            with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
                rows3 = b.read_state()[0]
                rows4 = b.read_state()[0]
        self.assertTrue(b.client.auth_blocked)
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows3))
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows4))
        cleared = [line for line in logs.output if "last MAC table cleared" in line]
        self.assertEqual(len(cleared), 1, logs.output)
        self.assertEqual(len([r for r in self.fake.requests if 0x0015 in r.get("tags", [])]), fdb_before)
        self.assertEqual(len(self.fake.salts), salt_before)
        self.assertEqual(self.fake.wrong_tokens, 1)

    def test_read_state_gs116_fdb_clears_after_a_refused_write(self):
        b = self.start(model=MODEL_116, fdb=[(1, 2, 10, bytes.fromhex("020000000001"))])
        rows = b.read_state()[0]
        b.client.password = "wrong"
        with self.assertRaises(PermissionError):
            b.client.write([(0x3000, struct.pack(">BH", 7, 1))])
        self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])   # the grace period starts here
        with mock.patch.object(nsdp, "FDB_STALE_AFTER", 0):
            self.assertEqual(b.read_state()[0][1]["mac_table"], [])

    def test_read_state_gs116_fdb_passing_command_error_is_asked_again(self):
        b = self.start(model=MODEL_116, fdb=[(1, 2, 10, bytes.fromhex("020000000001"))])
        rows = b.read_state()[0]
        orig = self.fake._tag_value
        self.fake._tag_value = lambda tag, value=b"": (nsdp.RESULT_COMMAND, b"") if tag == 0x0015 else orig(tag, value)
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
            self.fake._tag_value = orig
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("FDB TLV 0x0015 reads work again", "\n".join(logs.output))

    def test_read_state_gs116_fdb_cycle_cursor_keeps_last_good_table(self):
        good = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, fdb=good)
        rows = b.read_state()[0]
        orig = self.fake._tag_value

        def cyclic(tag, req_value=b""):
            if tag == 0x0015:
                return 0, fdb_page(0, [(1, 2, 10, bytes.fromhex("020000000002"))])
            return orig(tag, req_value)

        self.fake._tag_value = cyclic
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows2 = b.read_state()[0]
        self.assertEqual(rows2[1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("next_start", "\n".join(logs.output))
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(fdb_requests), 2)  # good page, then one cyclic page, no hang

    def test_read_state_gs116_fdb_auth_failure_empty_and_no_retry(self):
        fdb = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, password="right", fdb=fdb)
        b.client.password = "wrong"
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows = b.read_state()[0]
            rows2 = b.read_state()[0]
        self.assertTrue(b.client.auth_blocked)
        self.assertEqual(len(rows), 16)
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows))
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows2))
        notes = [line for line in logs.output if "FDB TLV 0x0015 authentication failed" in line]
        self.assertEqual(len(notes), 1, logs.output)
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(fdb_requests), 1)  # no second request after auth failure
        self.assertEqual(len(self.fake.salts), 1)
        self.assertEqual(self.fake.wrong_tokens, 1)  # one failure, never driven to lockout

    def test_read_state_gs116_fdb_auth_failure_keeps_last_good_table(self):
        fdb = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, fdb=fdb)
        rows = b.read_state()[0]
        self.assertEqual(rows[1]["mac_table_count"], 1)
        b.client.password = "wrong"
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows2 = b.read_state()[0]
            rows3 = b.read_state()[0]
        self.assertTrue(b.client.auth_blocked)
        self.assertEqual(rows2[1]["mac_table"], rows[1]["mac_table"])
        self.assertEqual(rows3[1]["mac_table"], rows[1]["mac_table"])
        notes = [line for line in logs.output if "FDB TLV 0x0015 authentication failed" in line]
        self.assertEqual(len(notes), 1, logs.output)
        fdb_requests = [r for r in self.fake.requests if 0x0015 in r.get("tags", [])]
        self.assertEqual(len(fdb_requests), 2)  # good page, then one failed page; none while blocked
        self.assertEqual(self.fake.wrong_tokens, 1)

    def test_gs116_fdb_requires_auth_v2(self):
        fdb = [(1, 2, 10, bytes.fromhex("020000000001"))]
        b = self.start(model=MODEL_116, auth_flags=0x08, fdb=fdb)
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows = b.read_state()[0]
            rows2 = b.read_state()[0]
        self.assertIsNone(b.client.auth)
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows))
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows2))
        notes = [line for line in logs.output if "requires NSDP auth-v2" in line]
        self.assertEqual(len(notes), 1, logs.output)
        self.assertFalse(any(0x0015 in r.get("tags", []) or 0x0017 in r.get("tags", [])
                             for r in self.fake.requests))

    def test_gs108_never_queries_fdb_tlv(self):
        b = self.start(model=MODEL_108, fdb=[(1, 1, 1, bytes.fromhex("020000000001"))])
        b.tick()
        rows = b.table()
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r["mac_table"] == [] and r["mac_table_count"] == 0 for r in rows))
        self.assertFalse(any(0x0015 in r.get("tags", []) for r in self.fake.requests))

    def test_first_read_timeout_when_switch_is_off_does_not_fall_back_per_tag(self):
        b = self.start(model=MODEL_116, drop_reads=100, uplink=16)
        b.client.read_retries = 0
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            b.read_state()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual([r["tags"] for r in self.fake.requests], [list(nsdp.IDENTITY_TAGS)])

    def test_first_read_oserror_propagates_without_fallback(self):
        b = self.start(model=MODEL_116)
        calls = []

        def fail(tags, type_only_tags=None):
            calls.append(list(tags))
            raise OSError("network is down")

        b.client.read = fail
        with self.assertRaises(OSError):
            b.read_state()
        self.assertEqual(calls, [list(nsdp.IDENTITY_TAGS)])

    def test_synthetic_lldp_neighbour_on_uplink(self):
        overrides = {"NETGEAR_NSDP_UPLINK_CHASSIS_MAC": "74:83:c2:aa:bb:cc",
                      "NETGEAR_NSDP_UPLINK_PORT_ID": "Port 2"}
        b = self.start(model=MODEL_116, uplink=1, env_overrides=overrides)
        rows, _sys, lldp, _env = b.read_state()
        self.assertEqual(len(rows), 16)
        self.assertEqual(lldp, [{
            "chassis_id": "74:83:C2:AA:BB:CC",
            "is_wired": True,
            "local_port_idx": 1,
            "local_port_name": "Port 1",
            "port_id": "Port 2",
            "port_descr": "Port 2",
        }])

    def test_synthetic_lldp_is_absent_without_config_or_link(self):
        b = self.start(model=MODEL_116, uplink=1)
        self.assertEqual(b.read_state()[2], [])
        overrides = {"NETGEAR_NSDP_UPLINK_CHASSIS_MAC": "74:83:c2:aa:bb:cc",
                      "NETGEAR_NSDP_UPLINK_PORT_ID": "Port 2"}
        b2 = self.start(model=MODEL_116, uplink=1, links={5: 4}, env_overrides=overrides)
        self.assertEqual(b2.read_state()[2], [])

    def test_synthetic_lldp_requires_port_id(self):
        with self.assertRaisesRegex(ValueError, "NETGEAR_NSDP_UPLINK_PORT_ID"):
            self.start(model=MODEL_116, uplink=1,
                       env_overrides={"NETGEAR_NSDP_UPLINK_CHASSIS_MAC": "74:83:c2:aa:bb:cc"})

    def test_jgs516pe_uses_gs116_profile_and_fdb(self):
        b = self.start(model=MODEL_JGS, fdb=[(1, 1, 1, bytes.fromhex("020000000001"))])
        rows = b.read_state()[0]
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[0]["mac_table"],
                         [{"mac": "02:00:00:00:00:01", "vlan": 1, "static": False, "age": 0}])
        self.assertTrue(b._profile.fdb)

    def test_read_config_refuses_vlan_modes(self):
        for mode, word in ((0, "VLAN is disabled"), (1, "port-based"), (2, "port-based"),
                           (3, "Basic"), (5, "unknown VLAN mode")):
            with self.subTest(mode=mode):
                b = self.start(model=MODEL_108, mode=mode)
                with self.assertRaisesRegex(ValueError, word):
                    b.read_config()
                self.assertFalse(any(0x2800 in r.get("tags", []) for r in self.fake.requests))

    def test_read_config_odd_untagged_membership(self):
        vlans = {1: ({1}, set()), 4: ({15}, set()), 10: ({15}, set())}
        b = self.start(model=MODEL_116, vlans=vlans, pvids={**{p: 1 for p in range(1, 17)}, 15: 4})
        c = b.read_config()
        self.assertEqual(c.ports[15].native, 4)
        self.assertIn("also untagged in VLAN [10]", c.ports[15].odd)

    def test_unknown_model_read_only(self):
        b = self.start(model="GS999Ev9")
        b.tick()
        self.assertEqual(len(b.table()), 8)
        self.assertIsNone(b._profile)
        with self.assertRaisesRegex(ValueError, "no NSDP profile for model 'GS999Ev9'.*read-only"):
            b.read_config()
        self.assertFalse(any(r["op"] == 3 for r in self.fake.requests))

    def test_unsupported_auth_scheme_is_read_only(self):
        b = self.start(model=MODEL_108, auth_flags=0x08)
        b.read_config()
        self.assertIsNone(b._auth)
        no = b.refused(*self._want_live())
        self.assertTrue(any("unsupported NSDP password scheme 0x00000008" in n for n in no))
        self.assertFalse(self.apply_ports(self.same108()))
        self.assertFalse(any(r["op"] == 3 for r in self.fake.requests))

    def _want_live(self):
        want, _notes = self.want_config(self.same108())
        live = self.b.read_config()
        return want, live

    def test_gs116_auth_flags_0x18_is_unsupported(self):
        b = self.start(model=MODEL_116, auth_flags=0x18)
        b.read_config()
        self.assertIsNone(b._auth)

    def test_plus_utility_disabled(self):
        b = self.start(model=MODEL_116, plus_utility=False)
        with self.assertRaisesRegex(ValueError, "Plus Utility|NSDP management is disabled"):
            b.read_config()

    # --- fit and refusals ---------------------------------------------------------------------------------------
    def test_fit(self):
        b = self.start(model=MODEL_108)
        b._identify()
        want = portcfg.Config({1: portcfg.Port(enabled=False, name="x", edge="enabled", guard=True, stp=False,
                                              lag=1, loop=True), 2: portcfg.Port()},
                              vlans=frozenset({1}), priority=4096, igmp=True)
        notes = []
        out = b.fit(want, notes)
        self.assertTrue(out.ports[1].enabled)
        self.assertIsNone(out.ports[1].name)
        self.assertEqual((out.ports[1].edge, out.ports[1].guard, out.ports[1].stp, out.ports[1].lag,
                          out.ports[1].loop), ("auto", False, True, None, False))
        self.assertIsNone(out.priority)
        self.assertIsNone(out.igmp)
        self.assertTrue(any("cannot disable ports" in n for n in notes))
        self.assertTrue(any("no port description" in n for n in notes))

        b116 = self.start(model=MODEL_116)
        b116._identify()
        want2 = portcfg.Config({1: portcfg.Port(enabled=False, name="x")}, vlans=frozenset({1}))
        notes2 = []
        out2 = b116.fit(want2, notes2)
        self.assertFalse(out2.ports[1].enabled)
        self.assertIsNone(out2.ports[1].name)
        self.assertFalse(any("cannot disable" in n for n in notes2))

    def test_refusals(self):
        b = self.start(model=MODEL_116, protect="2")
        b.read_state()
        b.read_config()
        same = {i: access(1) for i in range(1, 17)}

        def check(ports, word):
            want, _ = self.want_config(ports)
            live = b.read_config()
            no = b.refused(want, live)
            self.assertTrue(any(word in n for n in no), (word, no))

        check({**same, 16: access(2)}, "uplink")
        check({**same, 16: {"status": "disabled"}}, "uplink")
        check({**same, 2: access(2)}, "NETGEAR_NSDP_PROTECT")
        check({**same, 2: {"@1": "exclude"}}, "no port without an untagged VLAN")
        check({i: access(2) for i in range(1, 17)}, "VLAN 1 would have no member ports")
        # Peak VLAN count: 101 wanted VLANs is over the 100-VLAN limit.
        want = portcfg.Config({i: portcfg.Port(native=1) for i in range(1, 17)},
                              vlans=frozenset(range(1, 102)))
        live = b.read_config()
        self.assertTrue(any("more than 100 VLANs" in n for n in b.refused(want, live)))

        # IGMP-used VLAN cannot be deleted.
        b2 = self.start(model=MODEL_116, vlans={1: (set(range(1, 17)), set()), 10: ({1}, set())},
                        pvids={**{p: 1 for p in range(1, 17)}, 1: 1}, igmp_vid=10)
        b2.read_config()
        want2, _ = self.want_config({i: access(1) for i in range(1, 17)})
        self.assertTrue(any("VLAN 10 is enabled for IGMP Snooping" in n
                            for n in b2.refused(want2, b2.read_config())))

        # Active LAG refuses all writes on GS116Ev2.
        b3 = self.start(model=MODEL_116, lags=[(1, 1, frozenset())] + [(i, 0, frozenset()) for i in range(2, 9)])
        b3.read_config()
        want3, _ = self.want_config({i: access(1) for i in range(1, 17)})
        self.assertTrue(any("LAG group 1 is enabled" in n for n in b3.refused(want3, b3.read_config())))

        # GS108 peak 32.
        b4 = self.start(model=MODEL_108)
        b4.read_config()
        want4 = portcfg.Config({i: portcfg.Port(native=1) for i in range(1, 9)},
                               vlans=frozenset(range(1, 34)))
        live4 = b4.read_config()
        self.assertTrue(any("more than 32 VLANs" in n for n in b4.refused(want4, live4)))

    def test_uplink_without_link_is_refused(self):
        b = self.start(model=MODEL_116, links={1: 5})  # uplink 16 has no link
        b.read_config()
        want, _ = self.want_config({i: access(1) for i in range(1, 17)})
        # No link state read yet: up is empty, so the safe refusal is present.
        no = b.refused(want, b.read_config())
        self.assertTrue(any("port 16 (NETGEAR_NSDP_UPLINK) has no link" in n for n in no), no)
        b.read_state()  # still down
        no = b.refused(want, b.read_config())
        self.assertTrue(any("port 16 (NETGEAR_NSDP_UPLINK) has no link" in n for n in no), no)
        b2 = self.start(model=MODEL_116)  # default: uplink 16 up
        b2.read_state()
        no = b2.refused(want, b2.read_config())
        self.assertFalse(any("has no link" in n for n in no), no)

    def test_uplink_link_is_refreshed_before_push(self):
        b = self.start(model=MODEL_116)
        b.read_state()
        self.assertIn(16, b._links_up)   # cached poll says uplink 16 is up
        self.fake.links[16] = 0          # link fails after the poll, before the push
        ports = {i: access(1) for i in range(1, 17)}
        ports[2] = access(2)
        n = len(self.fake.op3)
        self.assertIs(self.apply_ports(ports, NETS), False)
        self.assertEqual(len(self.fake.op3), n)   # no writes were sent

    def test_uplink_link_read_failure_refuses_push(self):
        b = self.start(model=MODEL_116)
        b.read_state()
        live = b.read_config()
        ports = {i: access(1) for i in range(1, 17)}
        ports[2] = access(2)
        want, _ = self.want_config(ports, NETS)
        orig_read = b.client.read
        def fail_read(tags, type_only_tags=None):
            if list(tags) == [0x0c00]:
                raise TimeoutError("no link reply")
            return orig_read(tags, type_only_tags=type_only_tags)
        b.client.read = fail_read
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertIsNone(b.push(want, live))
        self.assertEqual(self.fake.op3, [])
        self.assertIn("cannot read the link state", "\n".join(logs.output))

    def test_uplink_losing_tagged_vlan_is_refused(self):
        vlans = {1: (set(range(1, 17)), set()), 120: (set(), {16})}
        b = self.start(model=MODEL_116, vlans=vlans)
        b.read_state()
        live = b.read_config()
        # Dropping VLAN 120 from the uplink.
        want, _ = self.want_config({i: access(1) for i in range(1, 17)}, nets=[(1, "untagged")])
        no = b.refused(want, live)
        self.assertTrue(any("port 16 is the uplink and would lose the tagged VLANs [120], one of which may be the "
                            "management VLAN. If the agent does not need them, take them off that port on the switch "
                            "yourself" in n for n in no), no)
        # Making VLAN 120 untagged on the uplink instead of tagged also loses the tagged VLAN.
        ports2 = {i: {"@1": "exclude", "@2": "exclude", "pvid": 1} for i in range(1, 17)}
        ports2[16] = {"@1": "exclude", "@2": "untagged", "pvid": 120}
        want2, _ = self.want_config(ports2, nets=[(1, "untagged"), (120, "untagged")])
        no2 = b.refused(want2, live)
        self.assertTrue(any("would lose the tagged VLANs [120]" in n for n in no2), no2)
        # Keeping VLAN 120 tagged on the uplink does not trigger the refusal.
        ports3 = {i: {"@1": "untagged", "@2": "exclude", "pvid": 1} for i in range(1, 17)}
        ports3[16] = {"@1": "untagged", "@2": "tagged", "pvid": 1}
        want3, _ = self.want_config(ports3, nets=[(1, "untagged"), (120, "tagged")])
        no3 = b.refused(want3, live)
        self.assertFalse(any("would lose the tagged VLANs" in n for n in no3), no3)

    def test_uplink_in_an_odd_state_is_refused(self):
        others = set(range(1, 16))
        for name, vlans, odd in (
                ("tagged in its PVID VLAN", {1: (others, {16})}, "its PVID 1 is not an untagged VLAN of the port"),
                ("untagged in a second VLAN", {1: (others | {16}, set()), 20: ({16}, set())}, "also untagged in VLAN [20]")):
            with self.subTest(name):
                b = self.start(model=MODEL_116, vlans=vlans)
                b.read_state()
                live = b.read_config()
                want, _ = self.want_config({i: access(1) for i in range(1, 17)}, nets=[(1, "untagged")])
                no = b.refused(want, live)
                self.assertEqual(len(no), 1, no)
                self.assertIn(f"port 16 is the uplink and a push would change what UniFi cannot express there ({odd})", no[0])
                self.assertIs(b.push(want, live), False)
                self.assertEqual(self.fake.op3, [])

    def test_another_port_in_an_odd_state_is_not_refused(self):
        b = self.start(model=MODEL_116, vlans={1: (set(range(1, 17)), set()), 20: ({3}, set())})
        b.read_state()
        live = b.read_config()
        want, _ = self.want_config({i: access(1) for i in range(1, 17)}, nets=[(1, "untagged")])
        self.assertTrue(live.ports[3].odd)
        self.assertEqual(b.refused(want, live), [])

    # --- planner and push ----------------------------------------------------------------------------------------
    def test_move_order_widen_pvid_narrow(self):
        # Port 3 already sits untagged in VLAN 120; port 2 moves from VLAN 1 to VLAN 120.
        nets = [(1, "untagged"), (120, "untagged")]
        vlans = {1: (set(range(1, 9)) - {3}, set()), 120: ({3}, set())}
        pvids = {**{p: 1 for p in range(1, 9)}, 3: 120}
        b = self.start(model=MODEL_108, vlans=vlans, pvids=pvids)
        b.read_state()
        ports = {i: access(1) for i in range(1, 9)}
        ports[2] = access(2)
        ports[3] = access(2)
        self.assertIs(self.apply_ports(ports, nets), True)
        tags = [tlvs[1][0] for tlvs in self.fake.op3]
        self.assertEqual(tags, [0x2800, 0x3000, 0x2800])
        self.assertEqual(self.fake.pvids[2], 120)
        self.assertEqual(self.fake.vlans[120], ({2, 3}, set()))
        self.assertNotIn(2, self.fake.vlans[1][0])
        self.assertEqual(b.read_config().ports[2].native, 120)

    def test_unreferenced_vlan_created_empty_and_deleted(self):
        b = self.start(model=MODEL_108)
        b.read_state()
        nets = NETS + [(150, "untagged")]  # 150 unreferenced by any port
        ports = self.same108()
        want, _ = self.want_config(ports, nets)
        n = len(self.fake.op3)
        self.assertIs(self.apply_ports(ports, nets), True)
        # 0x2800 create with vid 150 and empty bitmaps was sent.
        created = [tlvs for tlvs in self.fake.op3[n:] if tlvs[1][0] == 0x2800
                   and struct.unpack(">H", tlvs[1][1][:2])[0] == 150]
        self.assertTrue(created)
        self.assertEqual(created[0][1][1], struct.pack(">H", 150) + bytes(2))  # 8-port width: two zero bitmap bytes
        self.assertEqual(self.fake.vlans[150], (set(), set()))
        self.assertEqual(b.read_config().vlans, frozenset({1, 120, 140, 150}))
        # Remove it again through the normal apply path: extra VLANs are detected, emptied, then deleted.
        n2 = len(self.fake.op3)
        self.assertIs(self.apply_ports(ports, NETS), True)
        ops = self.fake.op3[n2:]
        self.assertEqual([tlvs[1][0] for tlvs in ops], [0x2800, 0x2c00])
        self.assertEqual(ops[0][1][1], struct.pack(">H", 150) + b"\x00\x00")
        self.assertEqual(ops[1][1][1], struct.pack(">H", 150))
        self.assertNotIn(150, self.fake.vlans)

    def test_apply_removes_only_an_obsolete_empty_vlan(self):
        b = self.start(model=MODEL_108, vlans={
            1: (set(range(1, 9)), set()), 120: (set(), set()), 140: (set(), set()), 150: (set(), set())})
        b.read_state()
        n = len(self.fake.op3)
        self.assertIs(self.apply_ports(self.same108(), NETS), True)
        ops = self.fake.op3[n:]
        self.assertEqual([tlvs[1][0] for tlvs in ops], [0x2800, 0x2c00])
        self.assertNotIn(150, self.fake.vlans)
        self.assertEqual(b.read_config().vlans, frozenset({1, 120, 140}))

    def test_rollback_detects_an_undeleted_vlan(self):
        b = self.start(model=MODEL_108)
        b.read_state()
        ports = self.same108()
        ports[2] = access(2)
        nets = [(1, "untagged"), (120, "untagged")]
        self.fake.break_on_write = 2
        orig_apply = self.fake._apply

        def ignore_delete(tlvs):
            return orig_apply([(tag, value) for tag, value in tlvs if tag != 0x2c00])

        self.fake._apply = ignore_delete
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertIsNone(self.apply_ports(ports, nets))
        self.assertIn(120, self.fake.vlans)
        self.assertIn("VLANs to remove: 120", "\n".join(logs.output))

    def test_vlan1_is_never_emptied_or_deleted(self):
        b = self.start(model=MODEL_108)
        ops = nsdp.moves({1: ({1, 2}, set())}, {1: 1, 2: 1}, {}, {1: 2, 2: 2}, 2)
        self.assertFalse(any(op[0] == "vlan" and op[1] == 1 for op in ops))
        self.assertFalse(any(op[0] == "vlan_delete" and op[1] == 1 for op in ops))

    def test_planner_invariants_access_trunk_and_back(self):
        def simulate(old, old_pv, new, new_pv, count):
            state = {v: (set(u), set(t)) for v, (u, t) in old.items()}
            pv = dict(old_pv)
            for op in nsdp.moves(old, old_pv, new, new_pv, count):
                if op[0] == "vlan":
                    _, vid, u, t = op
                    state[vid] = (set(u), set(t))
                elif op[0] == "pvid":
                    _, port, vid = op
                    pv[port] = vid
                elif op[0] == "vlan_delete":
                    state.pop(op[1], None)
                for port in range(1, count + 1):
                    native = pv[port]
                    self.assertIn(native, state)
                    self.assertIn(port, state[native][0])
            return state, pv

        # Port 2: access VLAN 1 -> trunk native VLAN 20 tagged VLAN 1.
        old = {1: ({1, 2, 3}, set()), 20: ({3}, set())}
        old_pv = {1: 1, 2: 1, 3: 1}
        new = {1: ({1, 3}, {2}), 20: ({2, 3}, set())}
        new_pv = {1: 1, 2: 20, 3: 1}
        state, pv = simulate(old, old_pv, new, new_pv, 3)
        self.assertEqual((state, pv), (new, new_pv))
        # and back: trunk -> access
        state, pv = simulate(new, new_pv, old, old_pv, 3)
        self.assertEqual((state, pv), (old, old_pv))

        # Port 2 moves from VLAN 1 to a brand new VLAN 120; VLAN 1 is narrowed after the PVID move.
        ops = nsdp.moves({1: ({1, 2}, set())}, {1: 1, 2: 1}, {1: ({1}, set()), 120: ({2}, set())},
                         {1: 1, 2: 120}, 2)
        self.assertEqual([op[0] for op in ops], ["vlan", "pvid", "vlan"])
        self.assertEqual((ops[0][1], ops[1][1], ops[2][1]), (120, 2, 1))

    def test_push_success_gs116_and_auth_v2(self):
        vlans = {1: (set(range(1, 17)) - {3}, set()), 120: ({3}, set())}
        pvids = {**{p: 1 for p in range(1, 17)}, 3: 120}
        b = self.start(model=MODEL_116, vlans=vlans, pvids=pvids)
        b.read_state()
        ports = {i: access(1) for i in range(1, 17)}
        ports[2] = access(2)
        ports[3] = access(2)
        n = len(self.fake.op3)
        self.assertIs(self.apply_ports(ports, NETS), True)
        writes = self.fake.op3[n:]
        self.assertTrue(writes)
        self.assertTrue(all(tlvs[0][0] == 0x001a for tlvs in writes))
        self.assertEqual(b.read_config().ports[2].native, 120)

    def _move_2_to_120(self, **fakekw):
        nets = [(1, "untagged"), (120, "untagged")]
        vlans = {1: (set(range(1, 9)) - {3}, set()), 120: ({3}, set())}
        pvids = {**{p: 1 for p in range(1, 9)}, 3: 120}
        b = self.start(model=MODEL_108, vlans=vlans, pvids=pvids, **fakekw)
        ports = {i: access(1) for i in range(1, 9)}
        ports[2] = access(2)
        ports[3] = access(2)
        return b, ports, nets

    def test_confirmation_failure_rolls_back(self):
        b, ports, nets = self._move_2_to_120()
        b.read_state()
        before = copy.deepcopy((self.fake.vlans, self.fake.pvids))
        self.fake.break_on_write = 2  # second write is lost, first applies; rollback writes work
        self.assertIs(self.apply_ports(ports, nets), False)
        self.assertEqual((self.fake.vlans, self.fake.pvids), before)
        self.assertGreater(len(self.fake.op3), 2)

    def test_rollback_failure_returns_none(self):
        b, ports, nets = self._move_2_to_120()
        b.read_state()
        self.fake.ignore_from_write = 2
        self.assertIsNone(self.apply_ports(ports, nets))

    def test_read_state_gs116_fdb_out_of_time_keeps_last_good_table(self):
        b = self.start(model=MODEL_116, fdb=[(1, 2, 10, bytes.fromhex("020000000001"))])
        rows = b.read_state()[0]
        asked = len(self.fake.requests)
        with mock.patch.object(nsdp, "FDB_TIME", -1), self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            rows2 = b.read_state()[0]
        self.assertEqual(rows2[1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("FDB table not read within", "\n".join(logs.output))
        self.assertFalse(any(r.get("tags") in ([0x0017], [0x0015]) for r in self.fake.requests[asked:]))
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("reads work again", "\n".join(logs.output))

    def test_gs116_a_refused_salt_read_stops_one_fdb_read_and_no_write(self):
        b = self.start(model=MODEL_116, fdb=[(1, 2, 10, bytes.fromhex("020000000001"))])
        rows = b.read_state()[0]
        answer = self.fake._tag_value
        self.fake._tag_value = lambda tag, req_value=b"": (
            (nsdp.RESULT_PASSWORD, b"") if tag == 0x0017 else answer(tag, req_value))
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("cannot read FDB TLV 0x0015", "\n".join(logs.output))
        with self.assertRaises(ValueError):
            b._send_op(("pvid", 7, 1), 16)
        self.assertFalse(b.client.auth_blocked or b._auth_blocked)
        self.fake._tag_value = answer
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("reads work again", "\n".join(logs.output))
        b._send_op(("pvid", 7, 1), 16)
        self.assertEqual((len(self.fake.op3), self.fake.wrong_tokens), (1, 0))

    def test_gs116_not_supported_after_a_table_was_read_is_a_failed_read(self):
        b = self.start(model=MODEL_116, fdb=[(1, 2, 10, bytes.fromhex("020000000001"))])
        rows = b.read_state()[0]
        answer = self.fake._tag_value
        self.fake._tag_value = lambda tag, req_value=b"": (
            (nsdp.RESULT_TLV, b"") if tag == 0x0015 else answer(tag, req_value))
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("cannot read FDB TLV 0x0015", "\n".join(logs.output))
        self.fake._tag_value = answer
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertEqual(b.read_state()[0][1]["mac_table"], rows[1]["mac_table"])
        self.assertIn("reads work again", "\n".join(logs.output))

    def test_gs116_a_later_reply_does_not_change_the_switch_mac(self):
        b = self.start(model=MODEL_116, fdb=[(1, 2, 10, bytes.fromhex("020000000001"))])
        b.read_state()
        self.assertEqual(b.client.switch_mac, MAC_116)
        answer = self.fake._tag_value

        def other_mac(tag, req_value=b""):
            result, value = answer(tag, req_value)
            if tag in (0x0c00, 0x3000):    # their records go out as they are: one more TLV rides along
                value += nsdp.build_tlv(0x0004, bytes.fromhex("020000000099"))
            return result, value

        self.fake._tag_value = other_mac
        b.read_state()
        b.read_config()
        self.assertEqual(b.client.switch_mac, MAC_116)
        self.assertEqual(b.read_state()[0][1]["mac_table_count"], 1)    # the token for the FDB page was still right
        self.assertEqual(self.fake.wrong_tokens, 0)

    def test_auth_failure_first_write_blocks_future_writes(self):
        b = self.start(model=MODEL_108, password="right")
        b.read_state()
        # Backend uses the fake's password through the env; make the client send a wrong one.
        b.client.password = "wrong"
        ports = self.same108()
        ports[2] = access(2)
        self.assertIs(self.apply_ports(ports, NETS), False)
        self.assertEqual(len(self.fake.op3), 1)
        self.assertTrue(b._auth_blocked)
        n = len(self.fake.requests)
        self.assertIs(self.apply_ports(ports, NETS), False)
        self.assertEqual(len(self.fake.op3), 1)
        self.assertFalse(any(r["op"] == 3 for r in self.fake.requests[n:]))
        self.assertTrue(any("authentication failure" in n for n in b.refused(*self._want_live())))

    def test_auth_failure_mid_write_no_rollback(self):
        b, ports, nets = self._move_2_to_120()
        b.read_state()
        self.fake.auth_fail_on_write = 2
        self.assertIsNone(self.apply_ports(ports, nets))
        self.assertEqual(len(self.fake.op3), 2)  # one accepted, one failed, no rollback
        self.assertTrue(b._auth_blocked)
        self.fake.auth_fail_on_write = None
        n = len(self.fake.op3)
        self.assertIs(self.apply_ports(ports, nets), False)
        self.assertEqual(len(self.fake.op3), n)

    def test_gs116_port_admin_disable_enable_preserves_flow(self):
        admin = {**{p: (1, 0) for p in range(1, 17)}, 7: (3, 1)}
        b = self.start(model=MODEL_116, admin=admin)
        b.read_state()
        ports = {i: access(1) for i in range(1, 17)}
        changed = {**ports, 7: {**access(1), "status": "disabled"}}
        self.assertIs(self.apply_ports(changed, NETS), True)
        last = self.fake.op3[-1]
        self.assertEqual(last[1], (0x9400, bytes((7, 0, 1))))
        self.assertEqual(self.fake.admin[7], (0, 1))
        self.assertFalse(b.read_config().ports[7].enabled)
        self.assertIs(self.apply_ports(ports, NETS), True)
        last = self.fake.op3[-1]
        self.assertEqual(last[1], (0x9400, bytes((7, 1, 1))))
        self.assertTrue(b.read_config().ports[7].enabled)

    def test_gs116_rollback_restores_forced_speed_and_flow(self):
        admin = {**{p: (1, 0) for p in range(1, 17)}, 7: (3, 0)}
        b = self.start(model=MODEL_116, admin=admin)
        b.read_state()
        ports = {i: access(1) for i in range(1, 17)}
        changed = {**ports,
                   7: {**access(1), "status": "disabled"},
                   8: {**access(1), "status": "disabled"}}
        self.fake.break_on_write = 2  # port 7 disables; port 8 disable is lost -> confirmation fails
        self.assertIs(self.apply_ports(changed, nets=[(1, "untagged")]), False)
        admin_writes = [(tlvs[1][1]) for tlvs in self.fake.op3
                        if len(tlvs) > 1 and tlvs[1][0] == 0x9400]
        self.assertEqual(admin_writes, [bytes((7, 0, 0)), bytes((8, 0, 0)), bytes((7, 3, 0))])
        self.assertEqual(self.fake.admin[7], (3, 0))
        self.assertEqual(self.fake.admin[8], (1, 0))
        last = self.fake.op3[-1]
        self.assertEqual(last[1], (0x9400, bytes((7, 3, 0))))

    def test_gs116_rollback_reports_admin_mismatch_even_when_config_matches(self):
        admin = {**{p: (1, 0) for p in range(1, 17)}, 7: (3, 0)}
        b = self.start(model=MODEL_116, admin=admin)
        b.read_state()
        orig_apply = self.fake._apply

        def distort(tlvs):
            err = orig_apply(tlvs)
            for tag, value in tlvs:
                if tag == 0x9400 and bytes(value) == bytes((7, 3, 0)):
                    self.fake.admin[7] = (1, 0)  # enabled, so config() matches, but speed does not
            return err

        self.fake._apply = distort
        self.fake.break_on_write = 2
        ports = {i: access(1) for i in range(1, 17)}
        changed = {**ports,
                   7: {**access(1), "status": "disabled"},
                   8: {**access(1), "status": "disabled"}}
        with self.assertLogs("dragoman.netgear_nsdp", "INFO") as logs:
            self.assertIsNone(self.apply_ports(changed, nets=[(1, "untagged")]))
        self.assertIn("port 7 admin (speed=1, flow=0), expected (speed=3, flow=0)",
                      "\n".join(logs.output))
        self.assertEqual(self.fake.admin[7], (1, 0))

    def test_gs108_never_sends_port_admin(self):
        b = self.start(model=MODEL_108)
        b.read_config()
        want, _ = self.want_config(self.same108(), NETS)
        # Even if fit is bypassed, the planner only emits port-admin for profile.port_admin.
        want = want._replace(ports={**want.ports, 2: want.ports[2]._replace(enabled=False)})
        ops = nsdp.operations(want, b._raw, nsdp.PROFILES[MODEL_108])
        self.assertFalse(any(op[0] == "port_admin" for op in ops))
        self.assertFalse(any(tag == 0x9400 for r in self.fake.requests for tag in r.get("tags", [])))

    def test_dry_run_sends_nothing_and_reports_refusals(self):
        b = self.start(model=MODEL_108, apply="0", protect="2")
        b.read_state()
        ports = {**self.same108(), 2: access(2)}
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.apply_ports(ports, NETS), True)
        self.assertIn("would be REFUSED", "\n".join(logs.output))
        self.assertFalse(any(r["op"] == 3 for r in self.fake.requests))

    def test_hold_first_push_sends_nothing(self):
        b = self.start(model=MODEL_108, apply="1", first="hold")
        b.read_state()
        ports = {**self.same108(), 2: access(2)}
        self.assertIs(self.apply_ports(ports, NETS), lifecycle.HELD)
        self.assertFalse(any(r["op"] == 3 for r in self.fake.requests))

    def test_settings_example(self):
        env = {"DEVICE_BACKEND": "netgear_nsdp", "DEVICE_MAC": "02:00:00:00:00:01",
               "NETGEAR_NSDP_HOST": "192.0.2.1", "NETGEAR_NSDP_PW": "x", "NETGEAR_NSDP_UPLINK": "8",
               "STATE_DIR": tempfile.gettempdir()}
        self.assertEqual(settings.validate(env), ([], []))
        self.assertIn("NETGEAR_NSDP_UPLINK", settings.validate({**env, "NETGEAR_NSDP_UPLINK": "49"})[0][0])
        self.assertIn("NETGEAR_NSDP_PW", settings.validate({k: v for k, v in env.items()
                                                            if k != "NETGEAR_NSDP_PW"})[0][0])
        self.assertIn("withhold", settings.validate({**env, "DEVICE_FEATURES_OFF": "stp"})[0][0])
        with open(os.path.join(tests.util.ROOT, "examples", "netgear_nsdp.env")) as fh:
            ex = dict(l.strip().split("=", 1) for l in fh if l.strip() and not l.startswith("#"))
        ex["NETGEAR_NSDP_PW"] = "x"
        self.assertEqual(settings.validate(ex)[0], [])


if __name__ == "__main__":
    unittest.main()
