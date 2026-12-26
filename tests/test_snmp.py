"""The read-only SNMP backend (agent/snmp.py, docs/snmp.md), against a small SNMP agent that serves tables as the
standard MIBs define them. No switch's answers are copied: the VLAN and LLDP tables were not on a switch we had."""
import os
import socket
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import portcfg
import snmp
from snmp import D1D, D1Q, IF, IFX, LLDP
from tests.test_portcfg import cfg


def bits(*ports):
    raw = bytearray(4)
    for p in ports:
        raw[(p - 1) // 8] |= 0x80 >> (p - 1) % 8
    return bytes(raw)


def key(oid):
    return tuple(map(int, oid.split(".")))


class Agent(threading.Thread):
    """Answers GetBulk over UDP from {OID: int, bytes, or an OID as str}."""

    def __init__(self, mib, community="public", spoil=None):
        super().__init__(daemon=True)
        self.mib, self.community, self.spoil = sorted((key(k), k, v) for k, v in mib.items()), community, spoil
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                data, peer = self.sock.recvfrom(65535)
            except OSError:
                return
            _, body, _ = snmp.read_tlv(data, 0)
            _, community, pdu = snmp.items(body)
            if community[1].decode() != self.community:
                continue
            number, _, bulk, binds = snmp.items(pdu[1])
            _, bind = next(snmp.items(binds[1]))
            after = key(snmp.text_oid(next(snmp.items(bind))[1]))
            found = [(o, v) for k, o, v in self.mib if k > after][:snmp.value(*bulk)]
            out = b"".join(snmp.tlv(0x30, snmp.ber_oid(o) + (
                snmp.tlv(4, v) if isinstance(v, bytes) else snmp.ber_oid(v) if isinstance(v, str) else
                snmp.tlv(0x46, v.to_bytes(v.bit_length() // 8 + 1)))) for o, v in found)
            if len(found) < snmp.value(*bulk):
                out += snmp.tlv(0x30, snmp.ber_oid("1.3.9") + snmp.tlv(0x82, b""))
            answer = snmp.tlv(0x30, snmp.ber_int(1) + snmp.tlv(4, community[1]) + snmp.tlv(
                0xA2, snmp.tlv(2, number[1]) + snmp.ber_int(0) + snmp.ber_int(0) + snmp.tlv(0x30, out)))
            for part in self.spoil(answer) if self.spoil else [answer]:
                self.sock.sendto(part, peer)


def mib():
    """Three ports as interfaces 101-103 and bridge ports 1-3, a VLAN interface, VLANs 1, 20 and 30."""
    m = {f"{snmp.UPTIME}.0": 12345}
    for n in (1, 2, 3):
        i = 100 + n
        m |= {f"{IF}.2.{i}": f"port {n}".encode(), f"{IF}.3.{i}": 6, f"{IF}.7.{i}": 2 if n == 3 else 1,
              f"{IF}.8.{i}": 1 if n == 1 else 2, f"{IFX}.1.{i}": f"1/0/{n}".encode(), f"{IFX}.15.{i}": 1000,
              f"{IFX}.18.{i}": b"NAS" if n == 2 else b"", f"{IFX}.6.{i}": 5_000_000_000 * n, f"{IF}.16.{i}": 7,
              f"{IFX}.7.{i}": 10, f"{IFX}.8.{i}": 2, f"{IFX}.9.{i}": 3, f"{D1D}.1.4.1.2.{n}": i,
              f"{D1D}.2.15.1.3.{n}": 5, f"{D1D}.2.15.1.5.{n}": 20000}
    m |= {f"{IF}.3.900": 53, f"{D1D}.2.7.0": 1, f"{D1Q}.5.1.1.1": 1, f"{D1Q}.5.1.1.2": 20, f"{D1Q}.5.1.1.3": 1,
          f"{D1Q}.3.1.2.1": bits(1), f"{D1Q}.3.1.4.1": bits(1), f"{D1Q}.3.1.2.20": bits(1, 2), f"{D1Q}.3.1.4.20": bits(2),
          f"{D1Q}.3.1.2.30": bits(1, 3), f"{D1Q}.3.1.4.30": bits(), f"{D1Q}.2.1.3.0.20": 7,
          f"{D1D}.7.1.2.2.1.2.7.2.0.0.0.0.170": 1, f"{D1D}.7.1.2.2.1.3.7.2.0.0.0.0.170": 3,
          f"{D1D}.7.1.2.2.1.2.7.2.0.0.0.0.171": 1, f"{D1D}.7.1.2.2.1.3.7.2.0.0.0.0.171": 4,
          f"{LLDP}.3.7.1.3.55": b"1/0/1", f"{LLDP}.4.1.1.4.0.55.1": 4,
          f"{LLDP}.4.1.1.5.0.55.1": bytes.fromhex("0200000000cc"), f"{LLDP}.4.1.1.7.0.55.1": b"Port 5"}
    return m


def cisco_poe(entity=True):
    """PoE on ports 1 and 2 as a Catalyst 3560V2 numbers its rows (issue #139: from 1.3, not from 1), port 3 without."""
    m = {}
    for n, row, enable, drawn in ((1, 3, 1, 12900), (2, 4, 4, 0)):
        m |= {f"{snmp.CISCO_PSE}.1.1.{row}": enable, f"{snmp.CISCO_PSE}.6.1.{row}": 15400,
              f"{snmp.CISCO_PSE}.9.1.{row}": drawn, f"{snmp.CISCO_PSE}.11.1.{row}": 1000 + n if entity else 0,
              f"{snmp.ALIAS}.{1000 + n}.0": f"{IF}.1.{100 + n}"}
    return m | {f"{snmp.CISCO_MAIN}.4.1": 74500, f"{snmp.CISCO_MAIN}.5.1": 295500}


def standard_poe(*rows):
    """pethPsePortTable rows (number, admin, detection, class) and a 370 W supply."""
    m = {f"{snmp.MAIN_PSE}.2.1": 370}
    for n, admin, detect, kind in rows:
        m |= {f"{snmp.PSE}.3.1.{n}": admin, f"{snmp.PSE}.6.1.{n}": detect, f"{snmp.PSE}.10.1.{n}": kind}
    return m


class SnmpTest(unittest.TestCase):
    def backend(self, tables, **agent):
        a = Agent(tables, **agent)
        self.addCleanup(a.sock.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(a.port), "SNMP_COMMUNITY": "public"})
        env.start()
        self.addCleanup(env.stop)
        return snmp.SnmpBackend(tmp.name)

    def test_read(self):
        b = self.backend(mib())
        b.tick()
        rows = b.table()
        self.assertEqual([(r["name"], r["up"], r["enable"]) for r in rows],
                         [("1/0/1", True, True), ("1/0/2", False, True), ("1/0/3", False, False)])
        r = rows[0]
        self.assertEqual((r["speed"], r["rx_bytes"], r["tx_bytes"], r["rx_packets"], r["stp_role"], r["is_uplink"]),
                         (1000, 5_000_000_000, 7, 15, "root", True))
        self.assertEqual([(m["mac"], m["vlan"]) for m in r["mac_table"]], [("02:00:00:00:00:aa", 20)])   # learned only
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in b.lldp()],
                         [("02:00:00:00:00:CC", 1, "Port 5")])
        self.assertEqual(b.system(), {"uptime": 123})

    def test_a_neighbour_that_gives_its_mac_as_text(self):
        """As a Netgear GS348T reports a UniFi gateway: chassis subtype 7, "02:00:..."."""
        b = self.backend(mib() | {f"{LLDP}.4.1.1.4.0.55.1": 7, f"{LLDP}.4.1.1.5.0.55.1": b"02:00:00:00:00:cc",
                                  f"{LLDP}.4.1.1.8.0.55.1": b"eth3"})
        b.tick()
        self.assertEqual([(n["chassis_id"], n["port_descr"]) for n in b.lldp()], [("02:00:00:00:00:CC", "eth3")])
        for kind, raw in ((7, b"core-switch"), (5, bytes.fromhex("010a000001")), (7, bytes.fromhex("0200000000cc"))):
            self.assertIsNone(snmp.chassis_mac(kind, raw))

    def test_vlans(self):
        c = self.backend(mib()).read_config()
        self.assertEqual(c.vlans, frozenset({1, 20, 30}))
        self.assertEqual(c.ports, {1: portcfg.Port(tagged=frozenset({20, 30})), 2: portcfg.Port(name="NAS", native=20),
                                   3: portcfg.Port(enabled=False, native=None, tagged=frozenset({30}))})

    def test_the_current_table_when_there_is_no_static_one(self):
        m = {k.replace(f"{D1Q}.3.1.2.", f"{D1Q}.2.1.4.0.").replace(f"{D1Q}.3.1.4.", f"{D1Q}.2.1.5.0."): v
             for k, v in mib().items()}
        self.assertEqual(self.backend(m).read_config(), self.backend(mib()).read_config())

    def test_a_config_is_compared_and_seeded_never_sent(self):
        b = self.backend(mib())
        b.seeder = mock.Mock()
        b.seeder.seed.return_value = ([], [])
        b.push = mock.Mock(side_effect=AssertionError)
        with self.assertLogs("dragoman.switch") as logs:
            self.assertIs(b.apply(cfg()), True)
        self.assertIn("NOT SENDING (read-only)", "\n".join(logs.output))
        self.assertEqual(b.seeder.seed.call_args[0][0][2]["name"], "NAS")
        self.assertTrue(b.first.held)

    def test_a_switch_without_vlan_tables_is_still_shown(self):
        b = self.backend({k: v for k, v in mib().items() if not k.startswith(D1Q)})
        b.tick()
        self.assertEqual(len(b.table()), 3)
        self.assertIs(b.apply(cfg()), True)
        self.assertIsNone(b.problem())

    def poe(self, tables, **env):
        patch = mock.patch.dict(os.environ, {"SNMP_POE": "1"} | env)
        patch.start()
        self.addCleanup(patch.stop)
        b = self.backend(mib() | tables)
        b.tick()
        self.assertIsNone(b.problem())
        return b

    def test_poe_of_a_catalyst(self):
        b = self.poe(cisco_poe())
        self.assertEqual((b.poe_ports(), b.poe_budget()), ({1: 1, 2: 1}, 370))
        self.assertEqual([(s["poe_mode"], s["poe_good"], s["poe_power"]) for _, s in sorted(b.poe_status().items())],
                         [("auto", True, "12.90"), ("off", False, "0.00")])

    def test_poe_of_a_catalyst_with_both_tables(self):
        """As the 3560V2 of issue #139 answers: status, class and budget in the standard tables, no watts in Cisco's main one."""
        tables = cisco_poe() | {f"{snmp.MAIN_PSE}.2.1": 370, f"{snmp.PSE}.3.1.3": 1, f"{snmp.PSE}.6.1.3": 3, f"{snmp.PSE}.10.1.3": 5,
                                f"{snmp.PSE}.3.1.4": 1, f"{snmp.PSE}.6.1.4": 2, f"{snmp.PSE}.10.1.4": 1}
        b = self.poe({k: v for k, v in tables.items() if not k.startswith(snmp.CISCO_MAIN)})
        self.assertEqual(b.poe_budget(), 370)
        self.assertEqual([(s["poe_good"], s["poe_class"], s["poe_power"]) for _, s in sorted(b.poe_status().items())],
                         [(True, "Class 4", "12.90"), (False, "Unknown", "0.00")])

    def test_poe_follows_the_port_map(self):
        self.assertEqual(sorted(self.poe(cisco_poe(), SNMP_PORTS="103,102,101").poe_ports()), [2, 3])
        self.assertEqual(sorted(self.poe(cisco_poe(), SNMP_PORTS="103,101").poe_ports()), [2])

    def test_poe_rows_that_name_no_port_are_not_guessed(self):
        with self.assertLogs("dragoman.snmp") as logs:
            b = self.poe(cisco_poe(entity=False))
        self.assertEqual((b.poe_ports(), b.poe_budget()), ({}, 0))
        self.assertIn("PoE: 0 of the switch's 2 PoE ports matched", "\n".join(logs.output))

    def test_poe_of_the_standard_table(self):
        rows = ((1, 3, 5), (1, 4, 1), (2, 1, 1))      # delivering to class 4; a fault; off
        for first in (1, 101):     # numbered as bridge ports, and as interfaces
            b = self.poe(standard_poe(*((first + n, *r) for n, r in enumerate(rows))))
            self.assertEqual(b.poe_budget(), 370)
            self.assertEqual([(s["poe_mode"], s["poe_good"], s["poe_class"]) for _, s in sorted(b.poe_status().items())],
                             [("auto", True, "Class 4"), ("auto", False, "Unknown"), ("off", False, "Unknown")])

    def test_a_refused_device_is_not_powered(self):
        """Detected and compliant, but given nothing: as an access point in a restart loop between two tries."""
        b = self.poe(cisco_poe() | {f"{snmp.CISCO_PSE}.9.1.3": 0, f"{snmp.CISCO_PSE}.3.1.3": 1, f"{snmp.CISCO_PSE}.4.1.3": 1})
        self.assertFalse(b.poe_status()[1]["poe_good"])

    def test_poe_plus_only_when_the_switch_gives_more(self):
        self.assertEqual(self.poe(cisco_poe() | {f"{snmp.CISCO_PSE}.6.1.3": 30000}).poe_ports(), {1: 3, 2: 3})

    def test_no_poe_without_the_setting_or_the_tables(self):
        b = self.backend(mib() | cisco_poe())
        b.tick()
        self.assertEqual(b.poe_ports(), {})
        self.assertEqual((self.poe({}).poe_ports(), self.poe({}).poe_budget()), ({}, 0))

    def test_port_choice(self):
        ifs = {"type": {"1": 6, "2": 53, "10": 6, "9": 117}}
        self.assertEqual(snmp.pick(ifs, "auto"), ["1", "9", "10"])
        self.assertEqual(snmp.pick(ifs, "9-10,1"), ["9", "10", "1"])

    def test_wrong_community_and_nonsense(self):
        for kw, error in (({"community": "other"}, ConnectionError), ({"spoil": lambda a: [b"\x30\x05ab"]}, snmp.SnmpError),
                          ({"spoil": lambda a: [a[:-9]]}, snmp.SnmpError)):
            b = self.backend(mib(), **kw)
            with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=2), self.assertRaises(error):
                b.client.walk(snmp.UPTIME)

    def test_an_answer_to_another_request_is_skipped(self):
        other = snmp.tlv(0x30, snmp.ber_int(1) + snmp.tlv(4, b"") + snmp.tlv(
            0xA2, snmp.ber_int(0) + snmp.ber_int(0) + snmp.ber_int(0) + snmp.tlv(0x30, b"")))
        self.assertEqual(self.backend(mib(), spoil=lambda a: [other, a]).client.walk(snmp.UPTIME), {"0": 12345})

    def test_a_walk_that_goes_round_in_circles_ends(self):
        b = self.backend(mib())
        with mock.patch.object(b.client, "_ask", return_value=[(f"{snmp.UPTIME}.0", 1)]):
            self.assertEqual(b.client.walk(snmp.UPTIME), {"0": 1})
        with mock.patch.multiple(snmp, MAX_ROWS=10), self.assertRaises(snmp.SnmpError):
            n = iter(range(1, 99))
            with mock.patch.object(b.client, "_ask", side_effect=lambda *_: [(f"{IF}.2.{next(n)}", 1)]):
                b.client.walk(f"{IF}.2")

    def test_an_empty_answer_ends_the_walk(self):
        b = self.backend(mib())
        with mock.patch.object(b.client, "_ask", return_value=[]), self.assertRaises(snmp.SnmpError):
            b.client.walk(snmp.UPTIME)

    def test_oid_and_numbers(self):
        for oid in ("1.3.6.1.2.1.17.7.1.4", "1.0.8802.1.1.2.1", "1.3.6.1.4.1.4294967295"):
            self.assertEqual(snmp.text_oid(snmp.read_tlv(snmp.ber_oid(oid), 0)[1]), oid)
        for n in (0, 127, 128, 255, 1 << 30):
            self.assertEqual(snmp.value(*snmp.read_tlv(snmp.ber_int(n), 0)[:2]), n)


if __name__ == "__main__":
    unittest.main()
