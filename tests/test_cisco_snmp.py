"""Cisco's SNMP read path, with a virtual Catalyst on loopback and no RESTCONF."""

import os
import tempfile
import unittest
from unittest import mock

from tests.test_snmp import Agent, IF, IFX, LLDP, fdb, key
import cisco
import settings
import snmp


ENGINE_TIME = "1.3.6.1.6.3.10.2.1.3"
PORTS = "Gi2/0/1-2,Gi2/1/1,Te2/1/3"
ENV = dict(DEVICE_BACKEND="cisco", DEVICE_MAC="74:83:c2:00:00:31", CISCO_HOST="127.0.0.1",
           CISCO_USER="lab", CISCO_PW="ssh-test-value", CISCO_PORTS=PORTS, CISCO_UPLINK="4",
           CISCO_READ="snmp", CISCO_SNMP_COMMUNITY="public")


class CiscoReadSettings(unittest.TestCase):
    def test_snmp_requires_ssh_credentials_separate_community_and_panel_map(self):
        self.assertEqual(settings.validate(ENV), ([], []))
        self.assertTrue(settings.BY_NAME["CISCO_SNMP_COMMUNITY"].secret)
        for field, value in (("CISCO_USER", None), ("CISCO_PW", None), ("CISCO_SNMP_COMMUNITY", None),
                             ("CISCO_SNMP_COMMUNITY", ENV["CISCO_PW"]), ("CISCO_PORTS", None),
                             ("CISCO_PORTS", "Gi2/0/1-3,Gi2/0/2"), ("CISCO_READ", "invalid"),
                             ("CISCO_SNMP_PORT", "0"), ("CISCO_SNMP_PORT", "65536")):
            with self.subTest(field=field, value=value):
                env = dict(ENV)
                if value is None:
                    del env[field]
                else:
                    env[field] = value
                errors, _ = settings.validate(env)
                self.assertIn(field, str(errors))
                self.assertNotIn(ENV["CISCO_PW"], str(errors))


def interface(i, short, oper=1, rx=0):
    long = {"Gi": "GigabitEthernet", "Te": "TenGigabitEthernet"}[short[:2]] + short[2:]
    return {f"{IF}.2.{i}": long.encode(), f"{IFX}.1.{i}": short.encode(), f"{IF}.3.{i}": 6,
            f"{IF}.7.{i}": 1, f"{IF}.8.{i}": oper, f"{IF}.9.{i}": 345, f"{IF}.4.{i}": 1500,
            f"{IFX}.15.{i}": 10000 if short.startswith("Te") else 1000,
            f"{IFX}.6.{i}": rx, f"{IF}.16.{i}": 77}


def tables(copper=731):
    # Interface, bridge, LLDP and UniFi port numbers are four different sets.
    return (interface(1, "Gi0/0") | interface(copper, "Gi2/0/1", rx=5_000_000_000)
            | interface(103, "Gi2/0/2", oper=2) | interface(919, "Gi2/1/1", oper=6)
            | interface(57, "Te2/1/3", rx=321) | fdb(63, copper, 170) | fdb(6, 1, 171)
            | {f"{IF}.7.103": 2, f"{IFX}.1.103": b"GigabitEthernet2/0/2",
               f"{LLDP}.3.7.1.3.55": b"Te2/1/3", f"{LLDP}.4.1.1.4.0.55.1": 4,
               f"{LLDP}.4.1.1.5.0.55.1": bytes.fromhex("0200000000cc"), f"{LLDP}.4.1.1.7.0.55.1": b"Port 5",
               f"{snmp.OBJECT}.0": "1.3.6.1.4.1.9.1.1208", f"{snmp.CISCO_CPU}.8.1": 35,
               f"{snmp.CISCO_MEM}.2.1": b"Processor", f"{snmp.CISCO_MEM}.5.1": 2100, f"{snmp.CISCO_MEM}.6.1": 1900,
               f"{ENGINE_TIME}.0": 5_000_000, f"{snmp.UPTIME}.0": 4_294_967_000})


class CiscoSnmpTest(unittest.TestCase):
    def setUp(self):
        self.agent = Agent(tables())
        self.addCleanup(self.agent.sock.close)
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        env = dict(ENV, CISCO_SNMP_PORT=str(self.agent.port))
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))
        self.enterContext(mock.patch.multiple(snmp, TIMEOUT=0.1, TRIES=2))
        http = self.enterContext(mock.patch.object(cisco.Restconf, "get", side_effect=AssertionError))
        self.addCleanup(http.assert_not_called)
        self.b = cisco.CiscoBackend(self.state)
        self.addCleanup(self.b.tel.client._reset_socket)
        self.b._show = mock.AsyncMock(return_value=[])

    def serve(self, mib):
        self.agent.views["public"] = sorted((key(oid), oid, v) for oid, v in mib.items())

    def test_panel_order_counters_and_clients_survive_ifindex_changes(self):
        for i in (731, 89):
            self.serve(tables(i) | {f"{IFX}.6.{i}": 5_000_000_000 + i})
            rows = self.b.table()
            self.assertFalse(self.b.table_stale)
            self.assertEqual([r["name"] for r in rows], cisco.expand_ports(PORTS))
            self.assertEqual([(r["media"], r["enable"], r["up"], r["speed"]) for r in rows],
                             [("GE", True, True, 1000), ("GE", False, False, 0),
                              ("SFP", True, False, 0), ("SFP+", True, True, 10000)])
            self.assertEqual((rows[0]["rx_bytes"], rows[0]["tx_bytes"], rows[3]["rx_bytes"]),
                             (5_000_000_000 + i, 77, 321))
            self.assertEqual([(r["port_idx"], m["mac"]) for r in rows for m in r["mac_table"]],
                             [(1, "02:00:00:00:00:aa")])
        self.assertEqual([(n["local_port_idx"], n["port_id"]) for n in self.b.lldp()], [(4, "Port 5")])
        sys = self.b.system()
        self.assertEqual((sys["cpu"], sys["mem_used"], sys["mem_total"]), ("35", 2100, 4000))
        self.assertFalse(self.b.environment()["has_temperature"])

    def test_invalid_identity_or_link_state_keeps_last_table(self):
        rows = self.b.table()
        self.assertTrue(rows[3]["up"])
        for mib in (tables(0), tables(2**31), tables() | interface(900, "Te2/1/3")):
            self.serve(mib)
            self.assertEqual(self.b.table(), rows)
            self.assertTrue(self.b.table_stale)
        for oid, value in ((f"{IFX}.1.57", None), (f"{IF}.2.57", b"TenGigabitEthernet2/1/4"),
                           (f"{IFX}.1.1", b"Te2/1/3"), (f"{IF}.2.1", b"TenGigabitEthernet2/1/3"),
                           (f"{IF}.3.57", 53), (f"{IF}.7.57", None),
                           (f"{IF}.8.57", 99), (f"{IFX}.15.57", None)):
            with self.subTest(oid=oid, value=value):
                mib = tables()
                if value is None:
                    del mib[oid]
                else:
                    mib[oid] = value
                self.serve(mib)
                self.assertEqual(self.b.table(), rows)
                self.assertTrue(self.b.table_stale)
                self.assertIsNone(self.b.cut_off())
                self.serve(tables())
                self.assertEqual(self.b.table(), rows)
                self.assertFalse(self.b.table_stale)

    def test_testing_and_dormant_are_not_up(self):
        for status in (3, 5):
            self.serve(tables() | {f"{IF}.8.731": status, f"{IF}.7.731": 3 if status == 3 else 1})
            rows = self.b.table()
            self.assertFalse(rows[0]["up"] or self.b.table_stale)
            self.assertEqual(rows[0]["speed"], 0)
            self.assertTrue(rows[3]["up"])

    def test_unknown_or_missing_oper_keeps_only_that_port_by_name(self):
        old = self.b.table()
        for status in (4, None):
            mib = tables(89) | {f"{IFX}.6.89": 0, f"{IFX}.6.57": 777 if status else 888}
            if status:
                mib[f"{IF}.8.89"] = status
            else:
                del mib[f"{IF}.8.89"]
            self.serve(mib)
            rows = self.b.table()
            self.assertEqual(rows[0], old[0])
            self.assertEqual(rows[3]["rx_bytes"], mib[f"{IFX}.6.57"])
            self.assertFalse(self.b.table_stale or self.b.offline())
        self.serve(tables(89) | {f"{IF}.8.89": 2})
        self.assertFalse(self.b.table()[0]["up"])

    def test_first_unknown_and_bad_polls_never_seed_partial_rows(self):
        self.serve(tables() | {f"{IF}.8.57": 4})
        self.assertEqual(self.b.table(), [])
        self.assertTrue(self.b.table_stale)
        self.serve(tables() | {f"{IF}.8.731": 4})
        self.assertEqual(self.b.table(), [])
        self.serve(tables())
        old = self.b.table()
        self.serve(tables() | {f"{IFX}.6.731": 12, f"{IF}.8.57": 99})
        self.assertEqual(self.b.table(), old)
        self.assertTrue(self.b.table_stale)
        self.serve(tables() | {f"{IF}.8.731": 4})
        self.assertEqual(self.b.table()[0], old[0])
        self.assertFalse(self.b.table_stale)

    def test_only_unmapped_ports_reporting_oper_is_a_failed_poll(self):
        rows = self.b.table()
        self.serve({k: v for k, v in tables().items() if not k.startswith(f"{IF}.8.") or k == f"{IF}.8.1"})
        self.assertEqual(self.b.table(), rows)
        self.assertTrue(self.b.table_stale)
        self.b._stale_since -= cisco.STALE_MAX + 1
        self.assertTrue(self.b.offline())
        self.serve(tables())
        self.assertEqual(self.b.table(), rows)
        self.assertFalse(self.b.offline() or self.b.table_stale)

    def test_outage_and_actual_link_down_are_distinct(self):
        rows = self.b.table()
        self.agent.silent = (f"{IF}.8",)
        self.assertEqual(self.b.table(), rows)
        self.assertTrue(self.b.table_stale)
        self.assertFalse(self.b.offline())
        self.b._stale_since -= cisco.STALE_MAX + 1
        self.assertTrue(self.b.offline())
        self.agent.silent = ()
        self.serve(tables() | {f"{IF}.8.57": 2})
        self.assertFalse(self.b.table()[3]["up"])
        self.assertFalse(self.b.offline() or self.b.table_stale)
        self.assertTrue(self.b.cut_off())

    def test_only_engine_time_scalar_is_uptime(self):
        self.b.table()
        self.assertEqual(self.b.system()["uptime"], 5_000_000)
        boot = self.b.boot.boot
        mib = tables()
        del mib[f"{ENGINE_TIME}.0"]
        mib[f"{snmp.UPTIME}.0"] = 10   # 32-bit TimeTicks wrapped, no reboot.
        for other in ({}, {f"{ENGINE_TIME}.1": 7}, {f"{ENGINE_TIME}.0": 2**31}):
            self.serve(mib | other)
            self.b._sys_t = 0
            self.assertNotIn("uptime", self.b.system())
            self.assertEqual(self.b.boot.boot, boot)
            self.assertFalse(self.b._reapply)
        self.serve(mib | {f"{ENGINE_TIME}.0": 5_000_001})
        self.b._sys_t = 0
        self.assertEqual(self.b.system()["uptime"], 5_000_001)
        self.assertFalse(self.b._reapply)
        self.serve(mib | {f"{ENGINE_TIME}.0": 30})   # Genuine engine restart.
        self.b._sys_t = 0
        self.assertEqual(self.b.system()["uptime"], 30)
        self.assertTrue(self.b._reapply)

    def test_reader_switch_cannot_mix_boot_clocks(self):
        self.b.system()
        self.assertIsNotNone(self.b.boot.boot)
        with mock.patch.dict(os.environ, CISCO_READ="restconf"):
            rest = cisco.CiscoBackend(self.state)
            self.assertIsNone(rest.boot.boot)
            self.assertFalse(rest.boot.observe(60))
        self.assertEqual(cisco.CiscoBackend(self.state).boot.boot, int(self.b.boot.boot))
