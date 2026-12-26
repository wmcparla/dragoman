"""Spanning tree: UniFi's stp lines to IOS, and IOS's per-port STP state back to the port table (agent/cisco_stp.py).

The show_spanning_tree_* fixtures follow the 3850's output format with generic VLANs and made-up MACs; the PVST one
is modelled on a real 16.12 capture, the MST one on the same table layout (no MST port was up to capture).
"""
import re
import unittest

from tests.util import fixture
import cisco
import cisco_stp

PORTS_24 = cisco.expand_ports("Gi1/0/1-24,Te1/1/3-4")
PORTS_12 = cisco.expand_ports("Te2/0/1-12")


def cfg_with(name, **changes):
    """A fixture system_cfg with some key=value lines replaced or added."""
    text = fixture(name)
    for key, value in changes.items():
        key = key.replace("__", ".")
        line = f"{key}={value}"
        text, n = re.subn(rf"(?m)^{re.escape(key)}=.*$", line, text)
        if not n:
            text += "\n" + line
    return cisco.parse_cfg(text)


def NO_GUARD():
    return cfg_with("system_cfg_us24pro2_udm.txt", switch__port__11__stp__bpdu_guard="disabled")


def stp_lines(lines):
    return [l for l in lines if "spanning-tree" in l]


class EdgeTest(unittest.TestCase):
    def test_auto_on_access_port_is_portfast(self):
        # Port 1 with tagged VLANs blocked: an access port.
        cfg = cfg_with("system_cfg_usaggpro_lab.txt", switch__vlan__2__port__1__mode="exclude")
        desired, _ = cisco.render(cfg, PORTS_12)
        self.assertIn("switchport mode access", desired["TenGigabitEthernet2/0/1"])
        self.assertEqual(stp_lines(desired["TenGigabitEthernet2/0/1"]),
                         ["spanning-tree portfast", "no spanning-tree bpdufilter", "no spanning-tree bpduguard"])

    def test_auto_on_trunk_is_never_portfast(self):
        desired, _ = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), PORTS_24)
        lines = desired["GigabitEthernet1/0/12"]
        self.assertIn("switchport mode trunk", lines)
        self.assertIn("no spanning-tree portfast", lines)
        self.assertFalse(any(l.startswith("spanning-tree portfast") for l in lines))

    def test_enabled_on_trunk_is_portfast_trunk(self):
        # The fixture's server port: a trunk with edge and BPDU guard on.
        desired, _ = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), PORTS_24)
        self.assertEqual(stp_lines(desired["GigabitEthernet1/0/11"]), [
            "spanning-tree portfast trunk", "no spanning-tree bpdufilter", "spanning-tree bpduguard enable"])

    def test_disabled_on_access_port_is_no_portfast(self):
        cfg = cfg_with("system_cfg_usaggpro_lab.txt", switch__vlan__2__port__2__mode="exclude",
                       switch__port__2__stp__edge="disabled")
        desired, _ = cisco.render(cfg, PORTS_12)
        self.assertIn("no spanning-tree portfast", desired["TenGigabitEthernet2/0/2"])

    def test_port_left_as_is_gets_no_auto_portfast(self):
        self.assertEqual(cisco_stp.port_lines({"stp.edge": "auto"}, None)[0], "no spanning-tree portfast")


class GuardAndFilterTest(unittest.TestCase):
    def test_bpdu_guard_and_its_recovery(self):
        cfg = cfg_with("system_cfg_us24pro2_udm.txt", switch__port__6__stp__bpdu_guard="enabled")
        desired, _ = cisco.render(cfg, PORTS_24)
        self.assertIn("spanning-tree bpduguard enable", desired["GigabitEthernet1/0/6"])
        self.assertIn("no spanning-tree bpduguard", desired["GigabitEthernet1/0/5"])
        self.assertIn("errdisable recovery cause bpduguard", desired["@stp"])

    def test_no_guard_anywhere_turns_recovery_off(self):
        desired, _ = cisco.render(NO_GUARD(), PORTS_24)
        self.assertIn("no errdisable recovery cause bpduguard", desired["@stp"])

    def test_stp_off_on_a_port_is_bpdufilter_and_edge(self):
        # What the controller sends for STP off on a port: port_mode=disabled and no edge/bpdu_guard lines.
        text = re.sub(r"(?m)^switch\.port\.11\.stp\.(edge|bpdu_guard)=.*\n", "",
                      fixture("system_cfg_us24pro2_udm.txt")).replace(
            "switch.port.11.stp.port_mode=enabled", "switch.port.11.stp.port_mode=disabled")
        desired, _ = cisco.render(cisco.parse_cfg(text), PORTS_24)
        self.assertEqual(stp_lines(desired["GigabitEthernet1/0/11"]),
                         ["spanning-tree portfast trunk", "spanning-tree bpdufilter enable", "no spanning-tree bpduguard"])

    def test_guard_is_ignored_on_a_port_with_stp_off(self):
        self.assertFalse(cisco_stp.bpdu_guard({"stp.port_mode": "disabled", "stp.bpdu_guard": "enabled"}))


class GlobalTest(unittest.TestCase):
    def test_rapid_pvst_block(self):
        cfg = cfg_with("system_cfg_us24pro2_udm.txt", switch__stp__priority="4096",
                       switch__port__11__stp__bpdu_guard="disabled")
        desired, _ = cisco.render(cfg, PORTS_24)
        self.assertEqual(desired["@stp"], ["spanning-tree mode rapid-pvst", "spanning-tree vlan 1-4094 priority 4096",
                                           "no spanning-tree mst 0 priority", "no errdisable recovery cause bpduguard"])
        self.assertFalse(any("spanning-tree" in l for l in desired["global"]))

    def test_mst_block_puts_every_vlan_in_instance_0(self):
        cfg = cfg_with("system_cfg_us24pro2_udm.txt", switch__stp__priority="8192")
        desired, _ = cisco.render(cfg, PORTS_24, "mst")
        self.assertEqual(desired["@stp"][:6], ["spanning-tree mst configuration", " name unifi", " revision 1", " exit",
                                               "spanning-tree mode mst", "spanning-tree mst 0 priority 8192"])
        self.assertFalse(any(" instance " in l for l in desired["@stp"]))

    def test_priority_ios_cannot_take_is_left_alone(self):
        cfg = cfg_with("system_cfg_us24pro2_udm.txt", switch__stp__priority="5000")
        desired, notes = cisco.render(cfg, PORTS_24)
        self.assertFalse(any("priority" in l for l in desired["@stp"]))
        self.assertTrue(any("5000" in n for n in notes))

    def test_stp_off_in_unifi_leaves_the_catalyst_alone(self):
        cfg = cfg_with("system_cfg_us24pro2_udm.txt", switch__stp__status="disabled")
        desired, notes = cisco.render(cfg, PORTS_24)
        self.assertEqual(desired["@stp"], [])
        self.assertTrue(any("left on" in n for n in notes))

    def test_bad_mode_is_refused(self):
        with self.assertRaises(ValueError):
            cisco_stp.valid_mode("pvst")


class CommandsTest(unittest.TestCase):
    def test_block_is_sent_whole_before_the_interfaces(self):
        old, _ = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), PORTS_24, "mst")
        new, _ = cisco.render(cfg_with("system_cfg_us24pro2_udm.txt", switch__stp__priority="4096",
                                       switch__port__6__stp__edge="enabled"), PORTS_24, "mst")
        cmds = cisco.commands(new, old)
        self.assertEqual(cmds[:4], ["spanning-tree mst configuration", " name unifi", " revision 1", " exit"])
        self.assertLess(cmds.index("spanning-tree mst 0 priority 4096"), cmds.index("interface GigabitEthernet1/0/6"))
        self.assertEqual(cisco.commands(new, new), [])

    def test_record_from_before_the_block_does_not_resend_global_lines(self):
        new, _ = cisco.render(cisco.parse_cfg(fixture("system_cfg_us24pro2_udm.txt")), PORTS_24)
        old = {k: v for k, v in new.items() if k != "@stp"}
        old["global"] = new["global"] + ["spanning-tree mode rapid-pvst", "spanning-tree vlan 1-4094 priority 32768"]
        cmds = cisco.commands(new, old)
        self.assertEqual(cmds, new["@stp"])


class IosOutputTest(unittest.TestCase):
    def test_portfast_notices_are_not_errors(self):
        self.assertFalse(cisco.ios_error("%Warning: portfast should only be enabled on ports connected to a single"))
        self.assertFalse(cisco.ios_error("%Portfast has been configured on TenGigabitEthernet2/0/8 but will only"))
        self.assertTrue(cisco.ios_error("% Bridge Priority must be in increments of 4096."))
        self.assertTrue(cisco.ios_error("% Invalid input detected at '^' marker."))


class ReadTest(unittest.TestCase):
    def test_show_pvst(self):
        stp = cisco_stp.parse_show(fixture("show_spanning_tree_pvst.txt"))
        self.assertEqual(stp["TenGigabitEthernet1/1/3"],
                         {"stp_role": "root", "stp_state": "forwarding", "stp_pathcost": 2, "stp_edge_port": False})
        self.assertTrue(stp["GigabitEthernet1/0/5"]["stp_edge_port"])
        # Forwarding in VLAN 1, blocked in VLAN 10: shown blocked.
        self.assertEqual((stp["GigabitEthernet1/0/7"]["stp_role"], stp["GigabitEthernet1/0/7"]["stp_state"]),
                         ("alternate", "discarding"))
        self.assertEqual(stp["GigabitEthernet1/0/9"]["stp_state"], "discarding")   # root-guard inconsistent

    def test_show_mst(self):
        stp = cisco_stp.parse_show(fixture("show_spanning_tree_mst.txt"))
        self.assertEqual(stp["TenGigabitEthernet2/0/3"]["stp_pathcost"], 2000)
        self.assertEqual(stp["TenGigabitEthernet2/0/3"]["stp_role"], "root")
        self.assertTrue(stp["TenGigabitEthernet2/0/5"]["stp_edge_port"])
        self.assertEqual(stp["TenGigabitEthernet2/0/6"]["stp_state"], "learning")

    def test_no_instance(self):
        self.assertEqual(cisco_stp.parse_show("\r\nNo spanning tree instance exists.\r\n"), {})

    def test_oper_model(self):
        data = {"Cisco-IOS-XE-spanning-tree-oper:stp-details": {"stp-detail": [
            {"instance": "VLAN0001", "interfaces": {"interface": [
                {"name": "GigabitEthernet1/0/2", "cost": "20000", "role": "stp-designated", "state": "stp-forwarding"},
                {"name": "TenGigabitEthernet1/1/3", "cost": "2000", "role": "stp-root", "state": "stp-forwarding"}]}},
            {"instance": "VLAN0010", "interfaces": {"interface": [
                {"name": "GigabitEthernet1/0/2", "cost": "20000", "role": "stp-alternate", "state": "stp-blocking"}]}}]}}
        stp = cisco_stp.parse_oper(data)
        self.assertEqual(stp["TenGigabitEthernet1/1/3"]["stp_role"], "root")
        self.assertEqual(stp["GigabitEthernet1/0/2"]["stp_state"], "discarding")
        # No edge leaf in the model: the configured portfast decides.
        self.assertTrue(cisco_stp.port_fields(stp["GigabitEthernet1/0/2"], True, True)["stp_edge_port"])

    def test_down_port_is_disabled(self):
        self.assertEqual(cisco_stp.port_fields(None, False, True),
                         {"stp_role": "disabled", "stp_state": "disabled", "stp_pathcost": 0, "stp_edge_port": False})



class BackendReadTest(unittest.TestCase):
    """table() with a switch that leaves the oper model empty (a 3850 on 16.12): the CLI fills the STP fields."""

    def test_table_uses_show_when_oper_is_empty(self):
        import json
        import os
        import tempfile
        from unittest import mock
        env = {"CISCO_HOST": "192.0.2.1", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Gi1/0/5-7,Te1/1/3"}
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, env):
            b = cisco.CiscoBackend(state)
            with open(os.path.join(state, "cisco-applied.json"), "w") as fh:
                json.dump({"GigabitEthernet1/0/6": ["spanning-tree portfast"]}, fh)
            ifs = {"Cisco-IOS-XE-interfaces-oper:interface": [
                {"name": n, "oper-status": "if-oper-state-ready", "speed": "1000000000"} for n in b.ports]}

            def get(path):
                if path.startswith("Cisco-IOS-XE-spanning-tree-oper"):
                    raise json.JSONDecodeError("Expecting value", "", 0)   # what a 204 with no body gives
                if path.startswith("Cisco-IOS-XE-interfaces-oper"):
                    return ifs
                return {}

            async def session(cmds):
                return [fixture("show_spanning_tree_pvst.txt")]

            with mock.patch.object(b.rc, "get", side_effect=get), mock.patch.object(b, "_show", session):
                rows = {r["name"]: r for r in b.table()}
        self.assertTrue(rows["GigabitEthernet1/0/5"]["stp_edge_port"])
        self.assertEqual(rows["GigabitEthernet1/0/7"]["stp_state"], "discarding")
        self.assertEqual(rows["TenGigabitEthernet1/1/3"]["stp_role"], "root")
        # Up but in no instance in the capture: disabled, whatever portfast says.
        self.assertEqual(rows["GigabitEthernet1/0/6"]["stp_state"], "disabled")


if __name__ == "__main__":
    unittest.main()
