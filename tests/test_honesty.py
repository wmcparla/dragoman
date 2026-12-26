"""Capability claims, port alerts, satisfaction and live aggregation fields (docs/protocol.md, docs/cisco.md)."""
import json
import os
import tempfile
import unittest
from unittest import mock

from tests.util import fixture
import capabilities as caps
import cisco
import cisco_lagmirror as lm
import cisco_portstate as ps
import dragoman

# Captured on a 3850-12XS (IOS-XE 16.12.07), prompts removed.
ERRDISABLED = """
Port         Name         Status       Reason               Err-disabled Vlans

Te2/0/1                   err-disabled storm-control
"""
STORM = """Key: U - Unicast, B - Broadcast, M - Multicast, UU - Unknown Unicast
Interface    Filter State   Upper        Lower        Current         Action     Type
---------    -------------  -----------  -----------  -------------   ---------  ----
Te2/0/9      Link Down           2k pps       2k pps             0 pps        None     B
Te2/0/9      Link Down           10.00%       10.00%          0.00%        None     M
"""
PORT_SECURITY = """Secure Port  MaxSecureAddr  CurrentAddr  SecurityViolation  Security Action
                (Count)       (Count)          (Count)
---------------------------------------------------------------------------
    Te2/0/9              2            0                  0         Restrict
---------------------------------------------------------------------------
Total Addresses in System (excluding one mac per port)     : 0
Max Addresses limit in System (excluding one mac per port) : 4096
"""
ETHERCHANNEL = """Number of channel-groups in use: 1
Number of aggregators:           1

Group  Port-channel  Protocol    Ports
------+-------------+-----------+-----------------------------------------------
7      Po7(SD)         LACP        Te2/0/10(D)     Te2/0/11(D)
"""
# Not captured (no LACP partner in the lab): the layout of Cisco's documented `show lacp neighbor`, one bundled
# member, a documentation-range partner id.
LACP_NEIGHBORS = """Flags:  S - Device is requesting Slow LACPDUs
        F - Device is requesting Fast LACPDUs
        A - Device is in Active mode       P - Device is in Passive mode

Channel group 7 neighbors

Partner's information:

                  LACP port                        Admin  Oper   Port    Port
Port      Flags   Priority  Dev ID          Age    key    Key    Number  State
Te2/0/10  SA      32768     0200.5e00.5301  12s    0x0    0x7    0x20B   0x3D
"""
PORTS_12 = cisco.expand_ports("Te2/0/1-12")


class CapabilitiesTest(unittest.TestCase):
    def test_bits_follow_features(self):
        f = caps.inform_fields({"stp", "stp-bpdu-guard", "lacp", "vlan-access", "vlan-tagging"},
                               max_aggregate_sessions=6, max_mirror_sessions=1)
        sw = f["switch_caps"]
        self.assertEqual(sw["feature_caps"], caps.SW_STP | caps.SW_LACP)
        self.assertEqual((sw["stp_caps"], sw["vlan_caps"], sw["storm_control_caps"]), (1, 6, 0))
        self.assertEqual((sw["max_aggregate_sessions"], sw["max_mirror_sessions"]), (6, 1))
        self.assertNotIn("max_vlan_count", sw)
        self.assertEqual((f["fw_caps"], f["hw_caps"], f["fw2_caps"], f["fw3_caps"]), (0, 0, 0, 0))

    def test_no_aggregation_limit_without_lacp(self):
        self.assertNotIn("max_aggregate_sessions", caps.inform_fields({"stp"}, max_aggregate_sessions=6)["switch_caps"])

    def test_unknown_feature_is_refused(self):
        with self.assertRaises(ValueError):
            caps.bits({"cable-test"})

    def test_never_the_debug_terminal_or_firmware_updates(self):
        everything = caps.inform_fields(set(caps.FEATURES))
        self.assertFalse(everything["fw_caps"] & (caps.FW_UTERM | caps.FW_FWUPDATE | caps.FW_HTTPS_UPGRADE))
        self.assertEqual(everything["hw_caps"], 0)

    def test_catalyst_claims(self):
        env = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
               "CISCO_UPLINK": "12"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(d)
        f = dragoman.caps_fields(b)
        # What the lab controller stored for a scratch agent on the 12XS (docs/protocol.md, "Capabilities"), with
        # the later claims added: advanced IGMP snooping, LLDP-MED, egress rate limit, loop protection, 802.1X, L3
        # routing (max_l3_intf, max_static_routes) and IPv4 ACL rules (max_custom_ip_acls), as the lab controller
        # stored them for scratch agents claiming them; no max_custom_mac_acls: MAC rules are not honoured.
        self.assertEqual(f["fw_caps"], 1025)
        self.assertEqual(f["sys_error_caps"], 2)
        self.assertEqual(f["switch_caps"], {"feature_caps": 68690943, "feature_caps2": 0, "stp_caps": 3,
                                            "storm_control_caps": 1, "vlan_caps": 6, "igmp_snoop_caps": 0,
                                            "max_aggregate_sessions": 6, "max_mirror_sessions": 1,
                                            "max_vlan_count": 1000, "max_l3_intf": 64, "max_static_routes": 256,
                                            "max_custom_ip_acls": 64})
        self.assertNotIn("udapi_version", f)

    def test_simulated_switch_claims_what_the_catalyst_does_without_sensors(self):
        sim = dragoman.caps_fields(dragoman.Ports())
        self.assertEqual(sim["switch_caps"]["feature_caps"], 68690943)
        self.assertEqual(sim["sys_error_caps"], 0)
        self.assertEqual((sim["switch_caps"]["max_custom_ip_acls"], sim["switch_caps"]["max_l3_intf"]), (64, 64))
        self.assertNotIn("max_custom_mac_acls", sim["switch_caps"])
        self.assertNotIn("max_qos_profiles", sim["switch_caps"])
        self.assertEqual(sorted(n for n, (f, v) in caps.FEATURES.items() if f == "stp_caps" and sim["switch_caps"]["stp_caps"] & v == v), ["stp-auto-edge", "stp-bpdu-guard"])


class SatisfactionTest(unittest.TestCase):
    def test_score(self):
        # As a USW-Pro-24-PoE reports its ports, up or down.
        self.assertEqual(dragoman.satisfaction({"up": False}), (100, 0))
        self.assertEqual(dragoman.satisfaction({"up": False, "tx_dropped": 3}), (90, 1))
        self.assertEqual(dragoman.satisfaction({"up": True, "rx_dropped": 1, "rx_errors": 2}), (75, 3))
        self.assertEqual(dragoman.satisfaction({"up": True, "tx_errors": 1}), (85, 2))

    def test_payload_scores_every_port(self):
        state = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://192.0.2.1/inform"}
        rows = dragoman.payload(state, dragoman.Ports(), "192.0.2.10")["port_table"]
        self.assertTrue(all(r["satisfaction"] == 100 and r["satisfaction_reason"] == 0 for r in rows))
        self.assertTrue(all(r["anomalies"] == 0 and "error_disabled" not in r for r in rows))


class SystemFiguresTest(unittest.TestCase):
    STATE = {"authkey": "0" * 32, "cfgversion": "?", "adopted": True, "inform_url": "http://192.0.2.1/inform"}

    def message(self, system):
        ports = dragoman.Ports()
        with mock.patch.object(ports, "system", return_value=system):
            return dragoman.payload(self.STATE, ports, "192.0.2.10")

    def test_what_the_switch_does_not_report_is_not_made_up(self):
        msg = self.message({"uptime": 5})
        self.assertNotIn("sys_stats", msg)
        self.assertEqual(msg["system-stats"], {"uptime": "5"})

    def test_what_it_reports_is_sent(self):
        msg = self.message({"uptime": 5, "cpu": "7", "mem_total": 1000, "mem_used": 600})
        self.assertEqual(msg["sys_stats"], {"mem_total": 1000, "mem_used": 600, "mem_buffer": 0})
        self.assertEqual(msg["system-stats"], {"cpu": "7", "mem": "60.0", "uptime": "5"})

    def test_the_simulated_switch_keeps_its_figures(self):
        msg = dragoman.payload(self.STATE, dragoman.Ports(), "192.0.2.10")
        self.assertEqual(msg["system-stats"]["mem"], "39.1")
        self.assertEqual(msg["sys_stats"]["loadavg_1"], "0.30")


class PortStateParseTest(unittest.TestCase):
    def test_errdisabled(self):
        self.assertEqual(ps.parse_errdisabled(ERRDISABLED), {"TenGigabitEthernet2/0/1": "storm-control"})
        self.assertEqual(ps.parse_errdisabled("Gi1/0/3      Office AP    err-disabled bpduguard\n"),
                         {"GigabitEthernet1/0/3": "bpduguard"})

    def test_storm(self):
        self.assertEqual(ps.parse_storm(STORM), {"TenGigabitEthernet2/0/9": {"B": "Link Down", "M": "Link Down"}})
        row = "Gi1/0/5      Blocking            20.00%       20.00%         35.10%        None     B\n"
        self.assertEqual(ps.parse_storm(row), {"GigabitEthernet1/0/5": {"B": "Blocking"}})

    def test_port_security(self):
        self.assertEqual(ps.parse_port_security(PORT_SECURITY), {"TenGigabitEthernet2/0/9": 0})

    def test_etherchannel_and_wrapped_members(self):
        self.assertEqual(ps.parse_etherchannel(ETHERCHANNEL),
                         {7: {"TenGigabitEthernet2/0/10": "D", "TenGigabitEthernet2/0/11": "D"}})
        wrapped = ("1      Po1(SU)         LACP        Gi1/0/1(P)      Gi1/0/2(P)      Gi1/0/3(P)\n"
                   "                                   Gi1/0/4(s)\n")
        self.assertEqual(ps.parse_etherchannel(wrapped)[1]["GigabitEthernet1/0/4"], "s")
        self.assertEqual(ps.parse_etherchannel("Group  Port-channel  Protocol    Ports\n"), {})

    def test_lacp_neighbors(self):
        self.assertEqual(ps.parse_lacp_neighbors(LACP_NEIGHBORS), {"TenGigabitEthernet2/0/10": "02:00:5e:00:53:01"})
        self.assertEqual(ps.parse_lacp_neighbors(""), {})


class PortStateTest(unittest.TestCase):
    def outputs(self, **over):
        out = {ps.ERRDISABLED: ERRDISABLED, ps.STORM: STORM, ps.PORT_SECURITY: PORT_SECURITY,
               ps.ETHERCHANNEL: ETHERCHANNEL, ps.LACP_NEIGHBORS: ""}
        out.update(over)
        return out

    def test_only_causes_unifi_knows_are_reported(self):
        st = ps.PortState()
        with self.assertLogs("dragoman.cisco", "INFO") as logs:
            st.update(self.outputs())
        # storm-control: the controller would call it loop protection, so nothing is sent.
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/1"), {"anomalies": 0})
        self.assertIn("storm-control", "\n".join(logs.output))
        st.update(self.outputs(**{ps.ERRDISABLED: "Te2/0/1  err-disabled bpduguard\nTe2/0/2  err-disabled loopback\n"}))
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/1"),
                         {"anomalies": 0, "error_disabled": True, "error_disabled_reason": 2})
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/2")["error_disabled_reason"], 1)

    def test_storm_bits_only_while_ios_filters(self):
        st = ps.PortState()
        st.update(self.outputs())
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/9")["anomalies"], 0)   # link down: no storm
        st.update(self.outputs(**{ps.STORM: STORM.replace("Link Down  ", "Blocking   ", 1)}))
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/9")["anomalies"], ps.ANOMALY_BROADCAST_STORM)

    def test_mac_locking_on_violation_growth_only(self):
        st = ps.PortState()
        three = PORT_SECURITY.replace("0                  0", "0                  3")
        st.update(self.outputs(**{ps.PORT_SECURITY: three}))
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/9")["anomalies"], 0)   # first read: a baseline
        st.update(self.outputs(**{ps.PORT_SECURITY: three.replace("  3  ", "  5  ")}))
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/9")["anomalies"], ps.ANOMALY_MAC_LOCKING)
        st.update(self.outputs(**{ps.PORT_SECURITY: PORT_SECURITY}))   # cleared: a new baseline
        self.assertEqual(st.port_fields("TenGigabitEthernet2/0/9")["anomalies"], 0)

    def test_refused_command_keeps_the_last_reading(self):
        st = ps.PortState()
        st.update(self.outputs(**{ps.ERRDISABLED: "Te2/0/1  err-disabled bpduguard\n"}))
        st.update({ps.ERRDISABLED: "% Invalid input detected at '^' marker."})
        self.assertTrue(st.port_fields("TenGigabitEthernet2/0/1")["error_disabled"])

    def test_lag_groups(self):
        st = ps.PortState()
        self.assertIsNone(st.lag_groups(PORTS_12))
        st.update(self.outputs())
        self.assertEqual(st.lag_groups(PORTS_12), {7: {"members": [10, 11], "bundled": set(), "partner": None}})
        st.update(self.outputs(**{ps.ETHERCHANNEL: ETHERCHANNEL.replace("10(D)", "10(P)"),
                                  ps.LACP_NEIGHBORS: LACP_NEIGHBORS}))
        self.assertEqual(st.lag_groups(PORTS_12), {7: {"members": [10, 11], "bundled": {10},
                                                       "partner": "02:00:5e:00:53:01"}})


class LagFieldsTest(unittest.TestCase):
    def rows(self):
        return [{"port_idx": i, "speed": 10000 if i == 10 else 0} for i in range(1, 13)]

    def test_live_fields_on_the_lowest_member(self):
        rows = {r["port_idx"]: r for r in lm.annotate(self.rows(), {7: [11, 10]},
                                                       {7: {"bundled": {10}, "partner": "02:00:5e:00:53:01"}})}
        self.assertEqual(rows[10]["aggregate_num_ports"], 2)
        self.assertEqual(rows[10]["lacp_state"], [{"active": True, "member_port": 10, "speed": 10000},
                                                  {"active": False, "member_port": 11, "speed": 0}])
        self.assertEqual(rows[10]["partner_system_id"], "02:00:5e:00:53:01")
        self.assertEqual((rows[11]["aggregated_by"], rows[11]["lag_member"], rows[10]["lag_member"]), (10, True, True))
        self.assertNotIn("lacp_state", rows[11])
        self.assertNotIn("lag_member", rows[9])

    def test_without_live_state_no_lacp_fields(self):
        rows = {r["port_idx"]: r for r in lm.annotate(self.rows(), {1: [3, 4]})}
        self.assertNotIn("lacp_state", rows[3])
        self.assertNotIn("partner_system_id", rows[3])


class CiscoTableTest(unittest.TestCase):
    def test_minute_read_fills_alerts_and_channels(self):
        env = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te2/0/1-12",
               "CISCO_UPLINK": "12"}
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(state)
            ifs = {"Cisco-IOS-XE-interfaces-oper:interface": [
                {"name": n, "oper-status": "if-oper-state-lower-layer-down", "admin-status": "if-state-up"}
                for n in b.ports]}

            def get(path):
                if path.startswith("Cisco-IOS-XE-spanning-tree-oper"):
                    raise json.JSONDecodeError("Expecting value", "", 0)
                return ifs if path.startswith("Cisco-IOS-XE-interfaces-oper") else {}

            sent = []

            async def session(cmds):
                sent.append(cmds)
                texts = {"show spanning-tree": fixture("show_spanning_tree_pvst.txt"),
                         ps.ERRDISABLED: "Te2/0/3  err-disabled bpduguard\n", ps.STORM: STORM,
                         ps.PORT_SECURITY: PORT_SECURITY, ps.ETHERCHANNEL: ETHERCHANNEL, ps.LACP_NEIGHBORS: "",
                         "show authentication sessions": "No sessions currently exist\n"}
                return [texts[c] for c in cmds]

            with mock.patch.object(b.rc, "get", side_effect=get), mock.patch.object(b, "_show", session):
                rows = {r["port_idx"]: r for r in b.table()}
                b.table()
        self.assertEqual(len(sent), 1)   # one SSH session a minute for all of it
        self.assertEqual(sent[0], ["show spanning-tree"] + ps.SHOWS + ["show authentication sessions"])
        self.assertEqual((rows[3]["error_disabled"], rows[3]["error_disabled_reason"]), (True, 2))
        self.assertNotIn("error_disabled", rows[1])
        self.assertEqual((rows[10]["aggregate_num_ports"], rows[11]["aggregated_by"]), (2, 10))
        self.assertEqual([s["active"] for s in rows[10]["lacp_state"]], [False, False])


class ConsoleDefaultTest(unittest.TestCase):
    def test_console_is_off_unless_asked_for(self):
        backend = mock.Mock()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEVICE_CONSOLE", None)
            self.assertIsNone(dragoman.console(backend))
        with mock.patch.dict(os.environ, {"DEVICE_CONSOLE": "1"}):
            self.assertIs(dragoman.console(backend), backend.shell)


if __name__ == "__main__":
    unittest.main()
