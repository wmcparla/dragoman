"""Catalyst clients on VLAN-scoped bridges and Port-channels, over loopback."""

import unittest
from unittest import mock

from tests import test_cisco_snmp as reader
from tests.test_snmp import classic, fdb, key
import snmp


def vtp(*vids):
    return {k: v for k, v in classic(*vids).items() if k.startswith(snmp.VTP_VLANS)}


def channel(i, name=b"Po12", descr=b"Port-channel12"):
    return {f"{snmp.IF}.3.{i}": 161, f"{snmp.IF}.2.{i}": descr, f"{snmp.IFX}.1.{i}": name}


class CiscoMacsTest(unittest.TestCase):
    setUp = reader.CiscoSnmpTest.setUp
    serve = reader.CiscoSnmpTest.serve

    def vlan(self, vid, mib):
        self.agent.views[f"public@{vid}"] = sorted((key(oid), oid, v) for oid, v in mib.items())

    def clients(self):
        rows = self.b.table()
        self.assertFalse(self.b.table_stale)
        return sorted((r["port_idx"], m["vlan"], m["mac"][-2:]) for r in rows for m in r["mac_table"])

    def test_vlan_views_have_their_own_bridge_port_numbers(self):
        self.serve(reader.tables() | vtp(1, 20, 30, 40, 1002) | {f"{snmp.VTP_VLANS}.2.1.40": 2})
        self.vlan(20, fdb(63, 57, 32, 33) | {f"{snmp.D1D}.4.3.1.3.2.0.0.0.0.33": 5})  # static
        self.vlan(30, fdb(63, 731, 48))
        self.assertEqual(self.clients(), [(1, 1, "aa"), (1, 30, "30"), (4, 20, "20")])
        self.assertEqual(set(self.agent.asked), {"public", "public@20", "public@30"})
        self.serve(reader.tables() | vtp(1, 30))
        self.assertEqual(self.clients(), [(1, 1, "aa"), (1, 30, "30")])

    def test_qbridge_does_not_query_vtp_or_community_views(self):
        self.serve(reader.tables() | vtp(1, 20) | {f"{snmp.D1D}.7.1.2.2.1.2.7.2.0.0.0.0.32": 63,
                                                  f"{snmp.D1Q}.2.1.3.0.20": 7})
        self.assertEqual(self.clients(), [(1, 20, "20")])
        self.assertEqual(set(self.agent.asked), {"public"})
        self.assertFalse(any(oid.startswith(snmp.VTP_VLANS) for oid in self.agent.oids))

    def test_missing_view_backs_off_without_hiding_vlan_one_or_later_views(self):
        self.serve(reader.tables() | vtp(1, 20, 30))
        self.vlan(30, fdb(63, 57, 48))
        self.assertEqual(self.clients(), [(1, 1, "aa"), (4, 30, "30")])
        self.assertIn("public@20", self.agent.asked)
        self.agent.asked.clear()
        self.assertEqual(self.clients(), [(1, 1, "aa"), (4, 30, "30")])
        self.assertNotIn("public@20", self.agent.asked)

    def test_missing_vtp_view_leaves_vlan_one_visible(self):
        self.agent.silent = (snmp.VTP_VLANS,)
        self.assertEqual(self.clients(), [(1, 1, "aa")])
        self.agent.oids.clear()
        self.assertEqual(self.clients(), [(1, 1, "aa")])
        self.assertFalse(any(oid.startswith(snmp.VTP_VLANS) for oid in self.agent.oids))

    def test_deferred_vlan_does_not_follow_a_reassigned_ifindex(self):
        self.serve(reader.tables() | vtp(20))
        self.vlan(20, fdb(63, 731, 32))
        self.assertEqual(self.clients(), [(1, 1, "aa"), (1, 20, "20")])
        with mock.patch.object(snmp, "VLAN_BUDGET", -1):
            self.assertEqual(self.clients(), [(1, 1, "aa"), (1, 20, "20")])
            moved = {k: v for k, v in reader.tables(89).items() if not k.endswith(".57")}
            self.serve(moved | vtp(20) | reader.interface(731, "Te2/1/3"))
            self.assertEqual(self.clients(), [(1, 1, "aa")])

    def test_known_channel_clients_join_the_first_members_clients(self):
        self.b._lags = {12: [2, 1]}
        self.vlan(20, fdb(63, 999, 32))
        for name in (b"Po12", b"Port-channel12"):
            self.serve(reader.tables() | channel(999, name) | fdb(53, 999, 16) | vtp(20))
            self.assertEqual(self.clients(), [(1, 1, "10"), (1, 1, "aa"), (1, 20, "20")])
        self.b._lags = {}
        self.assertEqual(self.clients(), [(1, 1, "aa")])

    def test_live_channels_precede_the_record_and_share_the_existing_cli_poll(self):
        self.serve(reader.tables() | channel(999) | fdb(53, 999, 16))
        summary = "12 Po12(SU) LACP Gi2/0/2(P) Gi2/0/1(P)"
        self.b._show.side_effect = lambda cmds: [summary if c == "show etherchannel summary" else "" for c in cmds]
        self.assertEqual(self.b._lags, {})
        for _ in range(2):
            self.assertEqual(self.clients(), [(1, 1, "10"), (1, 1, "aa")])
        self.b._show.assert_awaited_once()
        self.b._lags = {12: [3, 4]}
        self.b._stp_t, summary = 0, "% Invalid input"   # keep the last successful reading
        self.assertEqual(self.clients(), [(1, 1, "10"), (1, 1, "aa")])
        self.b._stp_t, summary = 0, ""   # channel gone, do not fall back to an old record
        self.assertEqual(self.clients(), [(1, 1, "aa")])

    def test_conflicting_or_duplicate_channel_ids_are_not_guessed(self):
        self.b._lags = {12: [1, 2]}
        for channels in (channel(999, b"Po11"), channel(999) | channel(998)):
            self.serve(reader.tables() | channels | fdb(53, 999, 16))
            self.assertEqual(self.clients(), [(1, 1, "aa")])
