"""The read-only SNMP backend (agent/snmp.py, docs/snmp.md), against a small SNMP agent that serves tables as the
standard MIBs define them. No switch's answers are copied: the VLAN and LLDP tables were not on a switch we had."""
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import dragoman
import polled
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
    """Answers GetBulk over UDP from {OID: int, bytes, or an OID as str}, except for requests below an OID in `silent`; `vlans` is {VLAN: such tables}, answered
    under "community@VLAN" as classic IOS does. Any other community gets no answer."""

    def __init__(self, mib, community="public", spoil=None, vlans=None, silent=()):
        super().__init__(daemon=True)
        views = {community: mib, **{f"{community}@{v}": m for v, m in (vlans or {}).items()}}
        self.views = {c: sorted((key(k), k, v) for k, v in m.items()) for c, m in views.items()}
        self.spoil, self.asked, self.silent, self.oids = spoil, [], silent, []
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
            self.asked.append(community[1].decode())
            if self.asked[-1] not in self.views:
                continue
            number, _, bulk, binds = snmp.items(pdu[1])
            _, bind = next(snmp.items(binds[1]))
            self.oids.append(snmp.text_oid(next(snmp.items(bind))[1]))
            if any(self.oids[-1].startswith(o) for o in self.silent):
                continue
            after = key(self.oids[-1])
            found = [(o, v) for k, o, v in self.views[self.asked[-1]] if k > after][:snmp.value(*bulk)]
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


def fdb(port, i, *macs):
    """BRIDGE-MIB's forwarding table with MACs 02:00:00:00:00:NN on bridge port `port`, which is interface `i`."""
    m = {f"{D1D}.1.4.1.2.{port}": i}
    for n in macs:
        m |= {f"{D1D}.4.3.1.2.2.0.0.0.0.{n}": port, f"{D1D}.4.3.1.3.2.0.0.0.0.{n}": 3}
    return m


def classic(*vlans):
    """A Catalyst with classic IOS (issue #146): no Q-BRIDGE-MIB, VLAN 1's clients in the plain table, and the VLANs in
    CISCO-VTP-MIB, with one that is not Ethernet."""
    m = {k: v for k, v in mib().items() if not k.startswith(f"{D1D}.7.")} | (fdb(1, 101, 16) if vlans else {})
    for v in vlans:
        m |= {f"{snmp.VTP_VLANS}.2.1.{v}": 1, f"{snmp.VTP_VLANS}.3.1.{v}": 2 if v == 1002 else 1}
    return m


class SnmpTest(unittest.TestCase):
    def clients(self, b):
        """{UniFi port: [(MAC's last byte, VLAN)]} after a read."""
        b._read_t = 0
        with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=2):
            b.tick()
        return {r["port_idx"]: [(int(m["mac"][-2:], 16), m["vlan"]) for m in r["mac_table"]]
                for r in b.table() if r["mac_table"]}

    def backend(self, tables, env=None, **agent):
        a = Agent(tables, **agent)
        self.addCleanup(a.sock.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.dict(os.environ, {"SNMP_HOST": "127.0.0.1", "SNMP_PORT": str(a.port),
                                             "SNMP_COMMUNITY": "public", **(env or {})})
        patch.start()
        self.addCleanup(patch.stop)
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

    def test_cpu_and_memory_of_a_catalyst(self):
        """CISCO-PROCESS-MIB and CISCO-MEMORY-POOL-MIB populate the controller's system statistics."""
        tables = mib() | {f"{snmp.OBJECT}.0": "1.3.6.1.4.1.9.1.1208",
                          f"{snmp.CISCO_CPU}.8.1": 63,
                          f"{snmp.CISCO_MEM}.2.1": b"Processor", f"{snmp.CISCO_MEM}.5.1": 27322816,
                          f"{snmp.CISCO_MEM}.6.1": 40136708,
                          f"{snmp.CISCO_MEM}.2.2": b"I/O", f"{snmp.CISCO_MEM}.5.2": 3621096,
                          f"{snmp.CISCO_MEM}.6.2": 4767512}
        b = self.backend(tables)
        b.tick()
        self.assertEqual(b.system(), {"uptime": 123, "cpu": "63", "mem_total": 67459524, "mem_used": 27322816})
        other = {k: v for k, v in tables.items() if k != f"{snmp.OBJECT}.0"} | {f"{snmp.OBJECT}.0": "1.3.6.1.4.1.11863.5.1"}
        b = self.backend(other)
        b.tick()
        self.assertEqual(b.system(), {"uptime": 123})       # non-Cisco: Cisco's tables are not read

    def test_a_neighbour_that_gives_its_mac_as_text(self):
        """As a Netgear GS348T reports a UniFi gateway: chassis subtype 7, "02:00:..."."""
        b = self.backend(mib() | {f"{LLDP}.4.1.1.4.0.55.1": 7, f"{LLDP}.4.1.1.5.0.55.1": b"02:00:00:00:00:cc",
                                  f"{LLDP}.4.1.1.8.0.55.1": b"eth3"})
        b.tick()
        self.assertEqual([(n["chassis_id"], n["port_descr"]) for n in b.lldp()], [("02:00:00:00:00:CC", "eth3")])
        for kind, raw in ((7, b"core-switch"), (5, bytes.fromhex("010a000001")), (7, bytes.fromhex("0200000000cc"))):
            self.assertIsNone(snmp.chassis_mac(kind, raw))

    def test_the_port_the_uplink_neighbour_advertises(self):
        """The port id the neighbour on the uplink sends ("Port 7", "7") becomes if_table.uplink_remote_port."""
        base = {k: v for k, v in mib().items() if not k.startswith(f"{LLDP}.4.1.1.7")}
        for port_id, want in ((b"Port 5", 5), (b"7", 7), (b"1/0/5", None), (b"Port 5x", None),
                              (b"Port 1025", None), (b"", None)):
            tables = base | {f"{LLDP}.4.1.1.7.0.55.1": port_id}
            with self.subTest(port_id=port_id):
                b = self.backend(tables, env={"SNMP_UPLINK": "1"})
                b.tick()
                self.assertEqual(b.uplink_remote_port, want)
        b = self.backend(mib(), env={"SNMP_UPLINK": "1"})
        b.tick()
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        with mock.patch.object(dragoman, "MAC", "02:00:00:00:00:01"):
            self.assertEqual(dragoman.payload(state, b, "192.0.2.2")["if_table"][0]["uplink_remote_port"], 5)
        b = self.backend(mib(), env={"SNMP_UPLINK": "0"})
        b.tick()
        self.assertIsNone(b.uplink_remote_port)

    def test_no_parent_port_when_the_uplink_has_two_neighbours(self):
        """Two LLDP neighbours on the uplink port leave uplink_remote_port unset, whatever their port ids."""
        second = {f"{LLDP}.4.1.1.4.0.55.2": 4, f"{LLDP}.4.1.1.5.0.55.2": bytes.fromhex("0200000000ce")}
        for port_id, want in ((b"eth0", None), (b"Port 6", None)):
            tables = mib() | second | {f"{LLDP}.4.1.1.7.0.55.2": port_id}
            with self.subTest(port_id=port_id):
                b = self.backend(tables, env={"SNMP_UPLINK": "1"})
                b.tick()
                self.assertEqual(b.uplink_remote_port, want)
                self.assertEqual(sorted(n["port_id"] for n in b.lldp()), sorted(["Port 5", port_id.decode()]))
                state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
                with mock.patch.object(dragoman, "MAC", "02:00:00:00:00:01"):
                    self.assertNotIn("uplink_remote_port", dragoman.payload(state, b, "192.0.2.2")["if_table"][0])

    def test_only_the_uplink_neighbours_port_is_taken(self):
        """A neighbour on another port does not give the parent's port, and no LLDP leaves the field out."""
        both = mib() | {f"{LLDP}.3.7.1.3.56": b"1/0/2", f"{LLDP}.4.1.1.4.0.56.1": 4,
                        f"{LLDP}.4.1.1.5.0.56.1": bytes.fromhex("0200000000dd"), f"{LLDP}.4.1.1.7.0.56.1": b"Port 9"}
        for uplink, want in (("1", 5), ("2", 9)):
            with self.subTest(uplink=uplink):
                b = self.backend(both, env={"SNMP_UPLINK": uplink})
                b.tick()
                self.assertEqual(b.uplink_remote_port, want)
        no_lldp = {k: v for k, v in mib().items() if not k.startswith(LLDP)}
        b = self.backend(no_lldp, env={"SNMP_UPLINK": "1"})
        b.tick()
        self.assertIsNone(b.uplink_remote_port)
        for text, want in (("Port 7", 7), ("7", 7), ("Port 0", None), ("Port 1024", 1024), ("Port 1025", None),
                           ("GigabitEthernet0/7", None), ("Port 7 ", None), ("port 7", None)):
            with self.subTest(text=text):
                self.assertEqual(snmp.remote_port(text), want)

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
        b = self.backend(classic())
        b.tick()
        self.assertEqual(len(b.table()), 3)
        self.assertIs(b.apply(cfg()), True)
        self.assertIsNone(b.problem())

    def test_clients_of_every_vlan_on_classic_ios(self):
        """Bridge port 1 is another interface in VLAN 4, and an address on a port-channel (5001) is on no mapped port."""
        with mock.patch.object(snmp, "Client", side_effect=snmp.Client) as made:
            b = self.backend(classic(1, 3, 4, 1002), vlans={3: {f"{D1D}.1.4.1.2.1": 101}, 4: fdb(1, 102, 32, 33) | fdb(9, 5001, 34)})
            self.assertEqual(self.clients(b), {1: [(16, 1)], 2: [(32, 4), (33, 4)]})
        self.assertEqual([c.args[2] for c in made.call_args_list], ["public", "public@3", "public@4"])

    def test_the_mac_the_neighbours_know(self):
        """The switch's LLDP chassis ID goes out as service_mac; without LLDP, or when it is DEVICE_MAC, the agent's own stays."""
        own = {f"{LLDP}.3.1.0": 4, f"{LLDP}.3.2.0": bytes.fromhex("0200000000EE")}
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        for tables, mac, want in ((own, "02:00:00:00:00:01", "02:00:00:00:00:ee"), ({}, "02:00:00:00:00:01", "02:00:00:00:00:02"),
                                  (own, "02:00:00:00:00:ee", "02:00:00:00:00:ef")):
            b = self.backend(mib() | tables)
            b.tick()
            with mock.patch.object(dragoman, "MAC", mac):
                self.assertEqual(dragoman.payload(state, b, "192.0.2.2")["service_mac"], want)

    def cisco_vlans(self):
        """Port 1 a trunk with all VLANs, 2 in VLAN 4 with voice VLAN 3, 3 a trunk without a link for VLANs 1, 3 and 2000."""
        def allow(*vlans):
            raw = bytearray(128)
            for v in vlans:
                raw[v // 8] |= 0x80 >> v % 8
            return bytes(raw)
        t, every = snmp.TRUNK, b"\x7f" + b"\xff" * 127
        m = {k: v for k, v in classic(1, 3, 4, 1002, 2000).items() if not k.startswith(D1Q)}
        for i, mode, now, native, low, high in ((101, 5, 1, 1, every, b"\xff" * 128), (102, 2, 2, 1, every, b"\xff" * 128),
                                                (103, 1, 2, 3, allow(1, 3, 99), allow(2000 - 1024))):
            m |= {f"{t}.13.{i}": mode, f"{t}.14.{i}": now, f"{t}.5.{i}": native, f"{t}.4.{i}": low, f"{t}.17.{i}": high}
        return m | {f"{snmp.ACCESS_VLAN}.102": 4, f"{snmp.VOICE_VLAN}.101": 4096, f"{snmp.VOICE_VLAN}.102": 3}

    def test_port_vlans_of_classic_ios(self):
        m = self.cisco_vlans()
        c = self.backend(m).read_config()
        self.assertEqual(c.vlans, frozenset({1, 3, 4, 2000}))
        self.assertEqual(c.ports, {1: portcfg.Port(tagged=portcfg.ALL), 2: portcfg.Port(name="NAS", native=4, tagged=frozenset({3})),
                                   3: portcfg.Port(enabled=False, native=3, tagged=frozenset({1, 2000}))})
        c = self.backend(m | {f"{snmp.VOICE_VLAN}.102": 4096, f"{snmp.TRUNK}.5.103": 4}).read_config()
        self.assertEqual((c.ports[2].native, c.ports[2].tagged), (4, frozenset()))
        self.assertEqual((c.ports[3].native, c.ports[3].tagged), (None, frozenset({1, 3, 2000})))   # native VLAN not allowed
        c = self.backend({k: v for k, v in m.items() if k != f"{snmp.ACCESS_VLAN}.102"}).read_config()
        self.assertIn("link aggregation", c.ports[2].odd)

    def test_port_vlans_of_classic_ios_are_seeded(self):
        b = self.backend(self.cisco_vlans())
        b.seeder = mock.Mock()
        b.seeder.seed.return_value = ([], [])
        with self.assertLogs("dragoman.switch"):
            self.assertIs(b.apply(cfg()), True)
        seeded = b.seeder.seed.call_args[0][0]
        self.assertEqual((seeded[2]["native"], seeded[2]["tagged"]), (4, frozenset({3})))

    def channel(self, *up, lacp=True, **more):
        """Ports 1 and 2 in port-channel 5001, which has its own bridge port (49), clients and spanning tree; `up` have a link."""
        m = {k: v for k, v in classic(1, 4).items() if not k.startswith(D1Q)} | fdb(49, 5001, 40, 41)
        m |= {f"{IF}.8.{100 + n}": 1 if n in up else 2 for n in (1, 2, 3)} | {f"{IF}.3.5001": 53, f"{IFX}.1.5001": b"Po1", f"{IF}.8.5001": 1}
        m |= {f"{snmp.GROUP}.101": 5001, f"{snmp.GROUP}.102": 5001, f"{snmp.GROUP}.103": 103, f"{D1D}.2.15.1.3.49": 5, f"{D1D}.2.15.1.5.49": 3,
              f"{D1D}.2.7.0": 49}
        m = {k: v for k, v in m.items() if k not in (f"{D1D}.1.4.1.2.1", f"{D1D}.1.4.1.2.2")}      # its members have none
        if lacp:
            m |= {f"{snmp.LAG_OF}.101": 5001, f"{snmp.LAG_OF}.102": 5001, f"{snmp.LAG_OF}.103": 0, f"{snmp.PARTNER}.5001": bytes([2, 0, 0, 0, 0, 238])}
            m |= {f"{snmp.LACP_STATE}.{100 + n}": bytes([0xBC if n in up else 0xA0]) for n in (1, 2)}
        return self.backend(m | more, vlans={4: fdb(49, 5001, 42)})

    def test_a_port_channel_is_shown(self):
        b = self.channel(1, 2)
        self.assertEqual(self.clients(b), {1: [(40, 1), (41, 1), (42, 4)]})
        one, two, three = b.table()
        self.assertEqual((one["aggregate_num_ports"], one["lag_idx"], two["aggregated_by"], two["lag_idx"], "lag_idx" in three), (2, 1, 1, 1, False))
        self.assertEqual([(s["member_port"], s["active"]) for s in one["lacp_state"]], [(1, True), (2, True)])
        self.assertEqual(one["partner_system_id"], "02:00:00:00:00:ee")
        self.assertEqual((one["stp_role"], two["stp_role"], one["stp_state"]), ("root", "root", "forwarding"))
        b = self.channel(1, 2, lacp=False)
        self.clients(b)
        self.assertEqual(("lacp_state" in b.table()[0], b.table()[1]["aggregated_by"]), (False, 1))

    def test_a_port_channel_with_a_link_down(self):
        """Its clients and the uplink go to the port that has a link, also when the setting names the other one."""
        b = self.channel(2)
        b.uplink = 1
        self.assertEqual(self.clients(b), {2: [(40, 1), (41, 1), (42, 4)]})
        self.assertEqual([(r["port_idx"], r["up"]) for r in b.table() if r["is_uplink"]], [(2, True)])
        self.assertEqual([s["active"] for s in b.table()[0]["lacp_state"]], [False, True])
        b.uplink = 3        # in no channel
        self.clients(b)
        self.assertEqual([r["port_idx"] for r in b.table() if r["is_uplink"]], [3])

    def test_an_aggregation_of_one_port_is_none(self):
        """Switches that attach every port to an aggregator of its own, and a channel with one port left: its clients are still shown."""
        b = self.channel(1, 2, **{f"{snmp.GROUP}.102": 102, f"{snmp.LAG_OF}.102": 0})
        self.assertEqual(self.clients(b), {1: [(40, 1), (41, 1), (42, 4)]})
        self.assertFalse(any("lag_idx" in r for r in b.table()))
        b = self.backend(mib() | {f"{snmp.LAG_OF}.{100 + n}": 600 + n for n in (1, 2, 3)})
        b.tick()
        self.assertFalse(any("lag_idx" in r for r in b.table()))

    def test_the_uplink_it_finds(self):
        """Issue #160: port 1 has an access point with its clients, port 2 the router alone."""
        busy = {k: v for k, v in classic(1).items() if not k.startswith(LLDP)} | {f"{IF}.8.102": 1} | fdb(1, 101, 16, 17, 18) | fdb(2, 102, 32)
        def says(port, bits):
            return {f"{LLDP}.3.7.1.3.{port}": f"1/0/{port}".encode(), f"{LLDP}.4.1.1.4.0.{port}.1": 4, f"{LLDP}.4.1.1.12.0.{port}.1": bytes([bits, 0]),
                    f"{LLDP}.4.1.1.5.0.{port}.1": bytes([2, 0, 0, 0, 0, port]), f"{LLDP}.4.1.1.7.0.{port}.1": b"eth0"}
        route = {f"{snmp.ROUTE_HOP}.0.0.0.0": bytes([192, 0, 2, 1]), f"{snmp.ARP}.900.192.0.2.1": bytes([2, 0, 0, 0, 0, 32]),
                 f"{snmp.ARP}.900.1.192.0.2.1": b"", f"{snmp.ARP}.900.192.0.2.11": bytes([2, 0, 0, 0, 0, 16])}
        for tables, port, why in (({}, 1, "most MACs"), (route, 2, "router's MAC"), (says(1, 0x38), 2, "most MACs"), (says(2, 0x08), 2, "is a router"),
                                  (says(1, 0x28), 1, "most MACs"), (says(1, 0x08) | says(2, 0x08), 1, "most MACs")):
            with self.subTest(why, port=port), self.assertLogs("dragoman.switch") as logs:
                b = self.backend({k: v for k, v in busy.items() if k != f"{D1D}.2.7.0"} | tables)
                self.clients(b)
                self.clients(b)
                self.assertEqual([r["port_idx"] for r in b.table() if r["is_uplink"]], [port])
                self.assertEqual(len([m for m in logs.output if "uplink: taken" in m]), 1)
                self.assertIn(why, "".join(logs.output))

    def test_a_vlan_that_does_not_answer_is_left_for_later(self):
        b = self.backend(classic(1, 3, 4), vlans={4: fdb(1, 102, 32)})
        with self.assertLogs("dragoman.snmp") as logs:
            self.assertEqual(self.clients(b), {1: [(16, 1)], 2: [(32, 4)]})
            self.assertEqual(self.clients(b), {1: [(16, 1)], 2: [(32, 4)]})
        said = [m for m in logs.output if "VLAN 3" in m]
        self.assertEqual(len(said), 1)
        self.assertNotIn("public", said[0])
        self.assertIsNone(b.problem())

    def test_vlans_that_do_not_fit_in_one_read_take_turns(self):
        b = self.backend(classic(1, 3, 4), vlans={3: fdb(1, 101, 48), 4: fdb(1, 102, 32)})
        with mock.patch.object(snmp, "VLAN_BUDGET", 0.005):
            b._vlan_table = mock.Mock(side_effect=lambda v: time.sleep(0.01) or {})
            for _ in range(3):
                self.clients(b)
        self.assertLessEqual(len(b._vlan_table.call_args_list), 3)
        self.assertEqual({c.args[0] for c in b._vlan_table.call_args_list}, {3, 4})

    def test_a_vlan_that_is_removed_takes_its_clients_along(self):
        b = self.backend(classic(1, 4), vlans={4: fdb(1, 102, 32)})
        self.assertIn(2, self.clients(b))
        walk = b.client.walk
        b.client.walk = lambda oid, **kw: {} if oid.startswith(snmp.VTP_VLANS) else walk(oid, **kw)
        self.assertEqual(self.clients(b), {1: [(16, 1)]})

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
        ifs = {"type": {"1": 6, "2": 53, "10": 6, "9": 117, "14002": 6}, "name": {"1": b"Fa0/1", "14002": b"Fa0"}}
        self.assertEqual(snmp.pick(ifs, "auto"), ["1", "9", "10"])
        self.assertEqual(snmp.pick(ifs, "9-10,1"), ["9", "10", "1"])
        self.assertEqual(snmp.pick(ifs, "1,14002"), ["1", "14002"])

    def test_wrong_community_and_nonsense(self):
        for kw, error in (({"community": "other"}, ConnectionError), ({"spoil": lambda a: [b"\x30\x05ab"]}, ConnectionError),
                          ({"spoil": lambda a: [a[:-9]]}, ConnectionError)):
            b = self.backend(mib(), **kw)
            with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=2), self.assertRaises(error):
                b.client.walk(snmp.UPTIME)

    def test_an_answer_to_another_request_is_skipped(self):
        other = snmp.tlv(0x30, snmp.ber_int(1) + snmp.tlv(4, b"") + snmp.tlv(
            0xA2, snmp.ber_int(0) + snmp.ber_int(0) + snmp.ber_int(0) + snmp.tlv(0x30, b"")))
        self.assertEqual(self.backend(mib(), spoil=lambda a: [other, a]).client.walk(snmp.UPTIME), {"0": 12345})

    def test_junk_before_the_answer_is_skipped(self):
        """Anybody can send it with the switch's address as its source, without seeing the traffic."""
        for junk in (b"", b"\x30\x05", b"\x30\x00", b"\xff" * 40, snmp.tlv(0x30, b"\x02\x01"), snmp.tlv(4, b"x" * 30)):
            with self.subTest(junk):
                self.assertEqual(self.backend(mib(), spoil=lambda a: [junk, a]).client.walk(snmp.UPTIME), {"0": 12345})

    def test_a_walk_that_goes_round_in_circles_ends(self):
        b = self.backend(mib())
        with mock.patch.object(b.client, "_ask", return_value=[(f"{snmp.UPTIME}.0", 1)]):
            self.assertEqual(b.client.walk(snmp.UPTIME), {"0": 1})
        with mock.patch.multiple(snmp, MAX_ROWS=10), self.assertRaises(snmp.SnmpError):
            n = iter(range(1, 99))
            with mock.patch.object(b.client, "_ask", side_effect=lambda *_: [(f"{IF}.2.{next(n)}", 1)]):
                b.client.walk(f"{IF}.2")

    def test_a_mac_table_over_the_limit_is_cut(self):
        """A device that makes up addresses fills it. The ports, VLANs and neighbours are still read, and other tables keep the limit."""
        flood = {f"{D1D}.7.1.2.2.1.{column}.7.2.0.0.0.1.{n}": v for column, v in ((2, 1), (3, 3)) for n in range(200)}
        b = self.backend(mib() | flood)
        with mock.patch.object(snmp, "MAX_ROWS", 100), self.assertLogs("dragoman.snmp") as logs:
            for _ in range(2):
                self.clients(b)
                self.assertIsNone(b.problem())
                self.assertEqual([r["name"] for r in b.table()], ["1/0/1", "1/0/2", "1/0/3"])
                self.assertIn(b.table()[0]["mac_table_count"], range(99, 100 + snmp.BULK))      # one of them is not learned
                self.assertEqual(len(b.lldp()), 1)
            self.assertEqual(b.read_config().vlans, {1, 20, 30})
        self.assertEqual(len([m for m in logs.output if "more than 100 entries" in m]), 1)
        b = self.backend(mib() | {f"{D1D}.2.15.1.5.{n}": 1 for n in range(200)})
        with mock.patch.object(snmp, "MAX_ROWS", 100), self.assertRaises(snmp.SnmpError):
            b.read_state()

    def test_a_mac_table_over_the_limit_in_one_vlan(self):
        """Classic IOS: the plain table and that of VLAN 4 are cut, each logged once, and VLAN 3's is whole."""
        b = self.backend(classic(1, 3, 4) | fdb(1, 101, *range(100)), vlans={3: fdb(1, 102, 200), 4: fdb(1, 103, *range(100))})
        with mock.patch.object(snmp, "MAX_ROWS", 50), self.assertLogs("dragoman.snmp") as logs:
            for _ in range(2):
                found = self.clients(b)
                self.assertEqual(found[2], [(200, 3)])
                for port in (1, 3):
                    self.assertIn(len(found[port]), range(51, 51 + snmp.BULK))
        said = [m for m in logs.output if "more than 50 entries" in m]
        self.assertEqual((len(said), len([m for m in said if "VLAN 4" in m])), (2, 1))

    def slow(self, tables, seconds, **agent):
        """A switch that takes so long for every packet."""
        return self.backend(tables, spoil=lambda a: time.sleep(seconds) or [a], **agent)

    def test_a_read_ends_in_time(self):
        """A row at a time, each well inside TIMEOUT: one table without an end, or many that take too long together."""
        endless = self.backend(mib())
        rows = iter(range(1, 1 << 30))
        endless.client._ask = lambda *_: time.sleep(0.01) or [(f"{IF}.2.{next(rows)}", b"x")]
        for b in (endless, self.slow(mib(), 0.03)):
            for read in (b.read_state, b.read_config):
                with mock.patch.object(snmp, "READ_TIME", 0.2):
                    start = time.monotonic()
                    with self.assertRaisesRegex(TimeoutError, "longer than 0.2 s"):
                        read()
                    self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(len(b.read_state()[0]), 3)         # the next read has its own time

    def test_a_mac_table_that_takes_too_long_is_cut(self):
        """Somebody fills the table of a slow switch: the ports, VLANs and neighbours are still read."""
        flood = {f"{D1D}.7.1.2.2.1.{column}.7.2.0.0.0.1.{n}": v for column, v in ((2, 1), (3, 3)) for n in range(5000)}
        b = self.slow(mib() | flood, 0.01)
        with mock.patch.object(snmp, "READ_TIME", 3), self.assertLogs("dragoman.snmp") as logs:
            for _ in range(2):
                b._read_t = 0
                b.tick()
                self.assertFalse(b.table_stale)
                self.assertEqual(len(b.table()), 3)
                self.assertTrue(0 < b.table()[0]["mac_table_count"] < 5000)
                self.assertEqual(len(b.lldp()), 1)
        self.assertEqual(len([m for m in logs.output if "not read in time" in m]), 1)

    def test_a_large_slow_switch_has_time_enough(self):
        """52 ports with PoE and a neighbour each, 500 VLANs and 2000 clients, and half a second for every packet."""
        m = {k: v for k, v in mib().items() if k.startswith((snmp.UPTIME, f"{D1D}.2.7"))} | {f"{snmp.MAIN_PSE}.2.1": 370}
        columns = [*snmp.PORT_COLUMNS.values(), *(c for both in snmp.COUNTERS.values() for c in both), f"{D1D}.1.4.1.2", f"{D1D}.2.15.1.3",
                   f"{D1D}.2.15.1.5", f"{D1Q}.5.1.1", snmp.LAG_OF]
        for n in range(1, 53):
            m |= {f"{c}.{n}": n for c in columns} | {f"{IF}.3.{n}": 6, f"{IFX}.1.{n}": b"%d" % n, f"{LLDP}.3.7.1.3.{n}": b"%d" % n}
            m |= {f"{snmp.PSE}.{c}.1.{n}": 1 for c in (3, 6, 10)}
            m |= {f"{LLDP}.4.1.1.{c}.0.{n}.1": v for c, v in ((4, 4), (5, bytes(6)), (7, b"x"), (8, b"x"), (12, b"\0"))}
        for v in range(1, 501):
            m |= {f"{D1Q}.{c}.{v}": bytes(8) for c in ("3.1.2", "3.1.4")}
        for n in range(2000):
            m |= {f"{D1D}.7.1.2.2.1.{c}.1.2.0.0.0.{n >> 8}.{n & 255}": v for c, v in ((2, 1), (3, 3))}
        with mock.patch.dict(os.environ, {"SNMP_POE": "1"}), tempfile.TemporaryDirectory() as tmp:
            a = Agent(m)
            self.addCleanup(a.sock.close)
            os.environ.update(SNMP_HOST="127.0.0.1", SNMP_PORT=str(a.port), SNMP_COMMUNITY="public")
            b = snmp.SnmpBackend(tmp)
        clock, ask = [0], b.client._ask

        def half_a_second(*args):
            clock[0] += 0.5
            return ask(*args)
        b.client._ask = half_a_second
        with mock.patch.object(snmp.time, "monotonic", lambda: clock[0]):
            rows, _, neighbours, _ = b.read_state()
            self.assertEqual((len(rows), sum(r["mac_table_count"] for r in rows), len(neighbours), len(b.poe_ports())), (52, 2000, 52, 52))
            self.assertEqual(len(b.read_config().vlans), 500)

    def test_a_switch_that_ignores_requests_for_tables_it_does_not_have(self):
        """Issue #195, a TP-Link: with only a plain MAC table, Cisco's tables were asked for, and no answer failed the whole read."""
        plain = {k: v for k, v in mib().items() if not k.startswith(f"{D1D}.7.")} | fdb(1, 101, 16)
        for maker, why in (({f"{snmp.OBJECT}.0": "1.3.6.1.4.1.11863.5.1"}, "does not report its VLANs"), ({}, "no SNMP answer")):
            with self.subTest(maker=maker):     # it says who made it, or not
                b = self.backend(plain | maker, silent=("1.3.6.1.4.1.", "1.2.840."))
                self.assertEqual(self.clients(b), {1: [(16, 1)]})
                self.assertEqual((len(b.table()), b.offline()), (3, False))
                with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=2), self.assertRaisesRegex(polled.ERRORS, why):
                    b.read_config()

    def test_a_vlan_interface_is_no_port(self):
        """Issue #195: a TP-Link T1500G-8T reports "Vlan-interface1" as Ethernet, before its ports."""
        ifs = {"type": {"1": 6, "2": 6, "49153": 6, "49154": 6}, "descr": {"2": b"VLAN 20"},
               "name": {"1": b"Vlan-interface1", "49153": b"gigabitEthernet 1/0/1", "49154": b"Fa0/1"}}
        self.assertEqual(snmp.pick(ifs, "auto"), ["49153", "49154"])
        self.assertEqual(snmp.pick(ifs, "1,49153"), ["1", "49153"])      # named, so wanted

    def test_no_vlan_table_is_a_note_and_not_an_error(self):
        b = self.backend({k: v for k, v in mib().items() if not k.startswith(f"{D1D}.7.")} | {f"{snmp.OBJECT}.0": "1.3.6.1.4.1.11863.5.1"})
        with self.assertLogs("dragoman") as logs:
            b.apply(cfg())
            b._reconcile()
        said = [x for x in logs.output if "does not report its VLANs" in x]
        self.assertEqual(len(said), 1)
        self.assertIn("note about", said[0])

    def test_only_a_cisco_is_asked_for_ciscos_tables(self):
        for oid, asked in (("1.3.6.1.4.1.11863.5.1", False), ("1.3.6.1.4.1.9.1.1208", True)):
            with self.subTest(oid=oid):
                a = Agent(classic() | {f"{snmp.OBJECT}.0": oid})
                self.addCleanup(a.sock.close)
                b = self.backend(mib())
                b.client.address, b.poe = ("127.0.0.1", a.port), True
                b.tick()
                self.assertEqual(len(b.table()), 3)
                self.assertEqual(any(o.startswith(snmp.CISCO) for o in a.oids), asked)

    def test_a_table_that_stops_answering_is_a_failed_read(self):
        """Else a lost packet would take an aggregation apart in the controller."""
        b = self.backend(mib())
        with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=1):
            b._extra(snmp.LAG_OF)
            with mock.patch.object(b.client, "walk", side_effect=ConnectionError("no SNMP answer")) as walk:
                self.assertRaises(ConnectionError, b._extra, snmp.LAG_OF)
                self.assertEqual((b._extra(snmp.GROUP), b._extra(snmp.GROUP), walk.call_count), ({}, {}, 2))    # asked once

    def test_one_socket_that_is_not_connected(self):
        """Every read leaves from the same port. A connected socket would take an ICMP error from any sender, at any time between two reads."""
        b = self.backend(mib())
        b.read_state()
        sock = b.client._sock
        port = sock.getsockname()[1]
        b.read_state()
        self.assertEqual((b.client._sock, sock.getsockname()[1]), (sock, port))
        self.assertRaises(OSError, sock.getpeername)

    def test_a_port_where_nothing_listens_is_no_answer(self):
        """The kernel's "port unreachable" is not heard, so it is the same as a switch that is off: tried again, then no answer."""
        b = self.backend(mib())
        closed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        closed.bind(("127.0.0.1", 0))
        b.client.address = closed.getsockname()
        closed.close()
        with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=2), mock.patch.object(snmp.socket, "socket", wraps=socket.socket) as made:
            with self.assertRaisesRegex(ConnectionError, "no SNMP answer"):
                b.client.walk(snmp.UPTIME)
        self.assertEqual(made.call_count, 2)        # a new socket after each try without an answer

    def test_an_answer_from_another_address_is_not_taken(self):
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(other.close)

        def elsewhere(answer):
            other.sendto(answer, ("127.0.0.1", b.client._sock.getsockname()[1]))
            return []
        b = self.backend(mib(), spoil=elsewhere)
        with mock.patch.multiple(snmp, TIMEOUT=0.05, TRIES=2), self.assertRaises(ConnectionError):
            b.client.walk(snmp.UPTIME)

    def test_wide_port_lists_do_not_hold_the_read(self):
        """The switch says how long a VLAN's port list is. Only the mapped ports' bits are read, and the time of the read counts here too."""
        wide = {str(v): bits(1, 3) + b"\xff" * 60000 for v in range(1, 9)}
        tables = {"egress": wide, "untagged": {**wide, "2": bits(3)}}
        start = time.monotonic()
        member, plain, vlans = snmp.vlans_of(tables, [1, 2, 3, 40000, 600000])
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual((member[1], member[2], member[40000], member[600000]), (set(range(1, 9)), set(), set(range(1, 9)), set()))
        self.assertEqual((plain[1], plain[3], vlans), (set(range(1, 9)) - {2}, set(range(1, 9)), set(range(1, 9))))
        with self.assertRaisesRegex(TimeoutError, "longer than"):
            snmp.vlans_of(tables, [1], time.monotonic() - 1)
        b = self.backend(mib())
        real = snmp.vlans_of
        with mock.patch.object(snmp, "vlans_of", side_effect=lambda *args: time.sleep(0.3) or real(*args)), \
                mock.patch.object(snmp, "READ_TIME", 0.2), self.assertRaises(TimeoutError):
            b.read_config()

    def test_a_trunk_column_is_1024_vlans(self):
        self.assertEqual(snmp.allowed_on([b"\xff" * 128 + b"\xff" * 60000, None, b"\x80" + bytes(300)]), set(range(1, 1024)) | {2048})

    def test_a_number_longer_than_snmp_has(self):
        """A switch can send an integer of any length. One of thousands of digits could not be put in an inform."""
        self.assertEqual(snmp.value(0x46, b"\0" + b"\xff" * 8), (1 << 64) - 1)
        for tag in (2, 0x41, 0x42, 0x43, 0x46):
            self.assertRaisesRegex(snmp.SnmpError, "a number of 10 bytes", snmp.value, tag, bytes(10))
        b = self.backend({**mib(), f"{snmp.UPTIME}.0": 10 ** 5000})
        self.assertRaises(snmp.SnmpError, b.client.walk, snmp.UPTIME)
        b.tick()
        self.assertIn("a number of", str(b.failing))
        # as a request's number it is just not the answer
        other = snmp.tlv(0x30, snmp.ber_int(1) + snmp.tlv(4, b"") + snmp.tlv(
            0xA2, snmp.tlv(2, bytes(2000)) + snmp.ber_int(0) + snmp.ber_int(0) + snmp.tlv(0x30, b"")))
        self.assertIsNone(snmp.response(other, 5))
        self.assertEqual(self.backend(mib(), spoil=lambda a: [other, a]).client.walk(snmp.UPTIME), {"0": 12345})

    def test_an_empty_answer_ends_the_walk(self):
        b = self.backend(mib())
        with mock.patch.object(b.client, "_ask", return_value=[]), self.assertRaises(snmp.SnmpError):
            b.client.walk(snmp.UPTIME)

    def test_oid_and_numbers(self):
        for oid in ("1.3.6.1.2.1.17.7.1.4", "1.0.8802.1.1.2.1", "1.3.6.1.4.1.4294967295"):
            self.assertEqual(snmp.text_oid(snmp.read_tlv(snmp.ber_oid(oid), 0)[1]), oid)
        for n in (0, 127, 128, 255, 1 << 30):
            self.assertEqual(snmp.value(*snmp.read_tlv(snmp.ber_int(n), 0)[:2]), n)

    def test_device_vlans_off_on_read_only_snmp(self):
        m = mib()
        # Port 2: native 20, tagged {4094}; Port 3: native 4094
        m[f"{D1Q}.5.1.1.3"] = 4094
        m[f"{D1Q}.3.1.2.4094"] = bits(2, 3)
        m[f"{D1Q}.3.1.4.4094"] = bits(3)
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "hold", "DEVICE_VLANS_OFF": "4094"}):
            b = self.backend(m)
            b.seeder = mock.Mock()
            b.seeder.seed.return_value = (["ports 2"], [])
            b.adopted()
            text = cfg({2: {"name": "NAS", "pvid": 20, "@1": "exclude", "@2": "untagged", "@3": "exclude"},
                        3: {"@2": "exclude", "@3": "exclude"}})
            self.assertIs(b.apply(text), True)
            b.seeder.seed.assert_called_once_with({}, None)
            # Test seeding when port 2 also has tagged 30, and UniFi only has access 20:
            m[f"{D1Q}.3.1.2.30"] = bits(1, 2, 3)
            b2 = self.backend(m)
            b2.seeder = mock.Mock()
            b2.seeder.seed.return_value = (["ports 2"], [])
            b2.adopted()
            self.assertIs(b2.apply(text), True)
            seeded, _ = b2.seeder.seed.call_args[0]
            self.assertEqual(list(seeded), [2])
            self.assertEqual(seeded[2]["tagged"], frozenset({30}))


if __name__ == "__main__":
    unittest.main()
