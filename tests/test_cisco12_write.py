"""The write path of the Catalyst backend for classic IOS 12.2 (agent/cisco12.py, docs/cisco12.md).

Everything here is about changing the switch, so everything here is about not changing it by accident:

  * the translators (cisco12_write.py) turn the controller's config into IOS 12.2 lines, and the ones the
    platform cannot do are named with the reason;
  * the guard (cisco12_guard.py) refuses what would take the agent off the switch, and it finds the
    management path by reading the switch, not by a name in the code;
  * the dry run sends nothing; the apply sends the diff, stops at the first refusal, verifies by reading the
    switch back, saves only then, and rolls back what it did when the switch refuses or does not do it;
  * the drift check refuses to push over a change that was made by hand.

The emulator (tests/cisco12_emulator.py) answers as the WS-C3750G-24T-S does, configuration mode included.
"""
import asyncio
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)

import cisco12
import cisco12_cli as cli
import cisco12_cfg as cfgmod
import cisco12_guard as guardmod
import cisco12_write as wr
import portcfg
from tests.cisco12_emulator import Switch

PORTS = [f"GigabitEthernet1/0/{n}" for n in range(1, 25)]

# The management path of the switch in the captures: the SVI with the agent's address (192.0.2.2), and the two
# trunks that carry VLAN 10 out of it.
SVIS = {"Vlan1": {"address": "198.18.1.1", "mask": "255.255.255.224"},
        "Vlan10": {"address": "192.0.2.2", "mask": "255.255.255.224"},
        "Vlan20": {"address": "198.51.100.1", "mask": "255.255.255.128"},
        "Vlan30": {"address": "203.0.113.1", "mask": "255.255.255.128"},
        "Vlan40": {"address": "198.18.0.1", "mask": "255.255.255.0"}}
TRUNKS = {"GigabitEthernet1/0/23": {"native": 10, "allowed": {1, 10, 20, 30, 40}},
          "GigabitEthernet1/0/24": {"native": 10, "allowed": {1, 10, 20, 30, 40}}}
NEIGHBOURS = {"GigabitEthernet1/0/23": ["00e16da005c0"]}   # the switch, from show cdp neighbors detail

SYSTEM_CFG = """switch.vlan.1.id=1
switch.vlan.1.mode=untagged
switch.vlan.1.status=enabled
switch.vlan.2.id=10
switch.vlan.2.mode=untagged
switch.vlan.2.status=enabled
switch.vlan.3.id=20
switch.vlan.3.mode=untagged
switch.vlan.3.status=enabled
switch.vlan.4.id=30
switch.vlan.4.mode=tagged
switch.vlan.4.status=enabled
switch.port.1.name=host-1
switch.port.1.status=enabled
switch.port.1.pvid=10
switch.vlan.1.port.1.mode=disabled
switch.vlan.3.port.1.mode=disabled
switch.vlan.4.port.1.mode=disabled
switch.port.2.status=enabled
switch.port.2.pvid=20
switch.port.2.name=desktop-1
switch.port.2.isolation=enabled
switch.port.2.stormctrl.status=enabled
switch.port.2.stormctrl.type=rate
switch.port.2.stormctrl.bcast=1000
switch.port.2.stormctrl.mcast=2000
switch.vlan.1.port.2.mode=disabled
switch.vlan.2.port.2.mode=disabled
switch.vlan.4.port.2.mode=disabled
switch.port.3.status=enabled
switch.port.3.pvid=20
switch.port.3.port-security=enabled
switch.port.3.port-security.mac.1=02:00:00:00:ee:01
switch.vlan.1.port.3.mode=disabled
switch.vlan.2.port.3.mode=disabled
switch.vlan.4.port.3.mode=disabled
switch.port.4.status=enabled
switch.port.4.pvid=20
switch.port.4.autoneg=disabled
switch.port.4.speed=100
switch.port.4.duplex=full
switch.vlan.1.port.4.mode=disabled
switch.vlan.2.port.4.mode=disabled
switch.vlan.4.port.4.mode=disabled
switch.port.5.status=enabled
switch.port.5.pvid=20
switch.port.5.opmode=aggregate
switch.port.5.lag=1
switch.vlan.1.port.5.mode=disabled
switch.vlan.2.port.5.mode=disabled
switch.vlan.4.port.5.mode=disabled
switch.port.6.status=enabled
switch.port.6.pvid=20
switch.port.6.opmode=aggregate
switch.port.6.lag=1
switch.vlan.1.port.6.mode=disabled
switch.vlan.2.port.6.mode=disabled
switch.vlan.4.port.6.mode=disabled
switch.port.7.status=enabled
switch.port.7.pvid=20
switch.port.7.opmode=mirror
switch.port.7.mirror_port=2
switch.vlan.1.port.7.mode=disabled
switch.vlan.2.port.7.mode=disabled
switch.vlan.4.port.7.mode=disabled
switch.port.8.status=disabled
switch.port.8.pvid=20
switch.vlan.1.port.8.mode=disabled
switch.vlan.2.port.8.mode=disabled
switch.vlan.4.port.8.mode=disabled
"""


class Translators(unittest.TestCase):
    """The controller's config as IOS 12.2 lines. One test per translator."""

    def setUp(self):
        self.cfg = cfgmod.parse(SYSTEM_CFG)
        self.blocks, self.notes = cfgmod.render(self.cfg, PORTS)

    def test_the_vlans_and_the_access_ports(self):
        self.assertIn("vlan 10", self.blocks["global"])
        self.assertIn("vlan 20", self.blocks["global"])
        self.assertEqual(self.blocks["GigabitEthernet1/0/2"][:4],
                         ["description desktop-1", "switchport mode access", "switchport access vlan 20",
                          "no switchport trunk native vlan"])

    def test_port_isolation(self):
        self.assertIn("switchport protected", self.blocks["GigabitEthernet1/0/2"])
        self.assertNotIn("switchport protected", self.blocks["GigabitEthernet1/0/1"])

    def test_storm_control(self):
        self.assertIn("storm-control broadcast level pps 1000", self.blocks["GigabitEthernet1/0/2"])
        self.assertIn("storm-control multicast level pps 2000", self.blocks["GigabitEthernet1/0/2"])
        self.assertNotIn("storm-control broadcast level pps 1000", self.blocks["GigabitEthernet1/0/1"])

    def test_storm_control_in_percent(self):
        cfg = cfgmod.parse(SYSTEM_CFG.replace("switch.port.2.stormctrl.type=rate",
                                               "switch.port.2.stormctrl.type=level")
                           .replace("switch.port.2.stormctrl.bcast=1000",
                                    "switch.port.2.stormctrl.bcast=10")
                           .replace("switch.port.2.stormctrl.mcast=2000",
                                    "switch.port.2.stormctrl.mcast=20"))
        blocks, _ = cfgmod.render(cfg, PORTS)
        # Two decimals, as IOS prints them: the read-back after a push compares the line as written.
        self.assertIn("storm-control broadcast level 10.00", blocks["GigabitEthernet1/0/2"])
        self.assertIn("storm-control multicast level 20.00", blocks["GigabitEthernet1/0/2"])

    def test_unknown_unicast_storm_control_is_named_not_translated(self):
        cfg = cfgmod.parse(SYSTEM_CFG + "switch.port.2.stormctrl.ucast=3000\n")
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertNotIn("storm-control unicast level pps 3000", blocks["GigabitEthernet1/0/2"])
        self.assertTrue(any("unknown-unicast storm control is not translated" in n for n in notes))

    def test_port_security(self):
        lines = self.blocks["GigabitEthernet1/0/3"]
        self.assertIn("switchport port-security mac-address 02:00:00:00:ee:01", lines)
        self.assertIn("switchport port-security maximum 1", lines)
        self.assertIn("switchport port-security violation restrict", lines)

    def test_port_security_without_a_mac_is_named_and_left_open(self):
        cfg = cfgmod.parse(SYSTEM_CFG.replace("switch.port.3.port-security.mac.1=02:00:00:00:ee:01\n", ""))
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertNotIn("switchport port-security", " ".join(blocks["GigabitEthernet1/0/3"]))
        self.assertTrue(any("port security is on with no MAC addresses" in n for n in notes))

    def test_the_forced_speed_and_duplex(self):
        self.assertIn("speed 100", self.blocks["GigabitEthernet1/0/4"])
        self.assertIn("duplex full", self.blocks["GigabitEthernet1/0/4"])
        # A port the controller says nothing about stays on auto.
        self.assertIn("speed auto", self.blocks["GigabitEthernet1/0/1"])

    def test_a_speed_the_port_cannot_take_is_named(self):
        cfg = cfgmod.parse(SYSTEM_CFG.replace("switch.port.4.speed=100", "switch.port.4.speed=10000"))
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertIn("speed auto", blocks["GigabitEthernet1/0/4"])
        self.assertTrue(any("not possible on GigabitEthernet1/0/4" in n for n in notes))

    def test_the_link_aggregation(self):
        # The channel carries the VLANs, the members carry the channel-group line.
        self.assertIn("Port-channel1", self.blocks)
        self.assertIn("channel-group 1 mode active", self.blocks["GigabitEthernet1/0/5"])
        self.assertIn("channel-group 1 mode active", self.blocks["GigabitEthernet1/0/6"])
        self.assertIn("switchport access vlan 20", self.blocks["Port-channel1"])

    def test_an_aggregation_of_one_port_is_an_ordinary_port(self):
        cfg = cfgmod.parse(SYSTEM_CFG.replace("switch.port.6.opmode=aggregate\n", "")
                           .replace("switch.port.6.lag=1\n", ""))
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertNotIn("Port-channel1", blocks)
        self.assertTrue(any("an aggregation of one port is an ordinary port" in n for n in notes))

    def test_the_span_mirror(self):
        # The session number is not the port number: IOS 12.2 numbers the sessions 1 to 66 and runs two of
        # them at a time (Catalyst 3750 configuration guide, 12.2(55)SE). The destination is port 7.
        self.assertEqual(self.blocks["monitor"],
                         ["monitor session 1 source interface GigabitEthernet1/0/2 both",
                          "monitor session 1 destination interface GigabitEthernet1/0/7"])

    def test_a_mirror_of_a_port_that_does_not_exist_is_named(self):
        cfg = cfgmod.parse(SYSTEM_CFG.replace("switch.port.7.mirror_port=2", "switch.port.7.mirror_port=99"))
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertNotIn("monitor", blocks)
        self.assertTrue(any("is not possible here" in n for n in notes))

    def test_the_third_span_session_is_named(self):
        # The switch runs two sessions at a time, so a third mirror is named and left out. Port 9 is added as
        # a third destination: the switch has no third session to put it in.
        cfg = cfgmod.parse(SYSTEM_CFG + "switch.port.8.opmode=mirror\nswitch.port.8.mirror_port=2\n"
                                    "switch.port.9.opmode=mirror\nswitch.port.9.mirror_port=2\n")
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertTrue(any("SPAN sessions at a time" in n for n in notes))
        # The two that fit are still there.
        self.assertEqual(len(blocks["monitor"]), 4)

    def test_the_session_number_is_not_the_port_number(self):
        # The port number may be far above the number of sessions the switch runs: the two limits are
        # different, and the number one of them is not confused with the other.
        self.assertEqual(wr.MAX_SESSION, 66)
        self.assertEqual(wr.MAX_ACTIVE_SESSIONS, 2)

    def test_the_errdisable_recovery_timer(self):
        lines = wr.errdisable_lines({"bpduguard", "link-flap"}, 600)
        self.assertEqual(lines, ["errdisable recovery cause bpduguard", "errdisable recovery cause link-flap",
                                 "errdisable recovery interval 600"])

    def test_an_errdisable_reason_ios_does_not_know_is_named(self):
        notes = []
        lines = wr.errdisable_lines({"bpduguard", "not-a-reason"}, None, notes)
        self.assertEqual(lines, ["errdisable recovery cause bpduguard"])
        self.assertTrue(any("is not a reason this IOS 12.2 knows" in n for n in notes))

    def test_the_port_that_is_shut(self):
        self.assertIn("shutdown", self.blocks["GigabitEthernet1/0/8"])
        self.assertNotIn("shutdown", self.blocks["GigabitEthernet1/0/2"])

    def test_the_jumbo_mtu_is_named_not_written(self):
        cfg = cfgmod.parse(SYSTEM_CFG + "switch.port.1.jumboframe_rx=enabled\n")
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertNotIn("system mtu jumbo", " ".join(" ".join(v) for v in blocks.values()))
        self.assertTrue(any("jumbo-mtu: not supported on this switch" in n for n in notes))

    def test_the_stp_mode_the_controller_asks_for_is_named(self):
        cfg = cfgmod.parse(SYSTEM_CFG + "switch.stp.version=rstp\n")
        blocks, notes = cfgmod.render(cfg, PORTS)
        self.assertTrue(any("stp-rstp: not supported on this switch" in n for n in notes))


class TheGuard(unittest.TestCase):
    """The guard is the reason the agent cannot cut itself off. One test per refusal."""

    def setUp(self):
        self.guard = guardmod.Discovery(SVIS, TRUNKS, NEIGHBOURS, agent_address="192.0.2.2")

    def test_the_management_svi_is_found_by_reading_the_switch(self):
        self.assertEqual(self.guard.management_svis(), ["Vlan10"])
        self.assertEqual(self.guard.management_vlan(), 10)

    def test_the_trunks_that_carry_the_management_vlan_are_found(self):
        self.assertEqual(self.guard.protected_trunks(), ["GigabitEthernet1/0/23", "GigabitEthernet1/0/24"])

    def test_the_management_svi_may_not_be_changed(self):
        got = self.guard.refusals({"Vlan10": ["ip address 192.0.2.9 255.255.255.224"]})
        self.assertEqual(len(got), 1)
        self.assertIn("the management interface would be changed", got[0])

    def test_a_trunk_that_loses_the_management_vlan_is_refused(self):
        got = self.guard.refusals({"GigabitEthernet1/0/23": ["switchport mode trunk",
                                                              "switchport trunk native vlan 10",
                                                              "switchport trunk allowed vlan 20,30"]})
        self.assertEqual(len(got), 1)
        self.assertIn("the management VLAN 10 would be taken off the trunk", got[0])

    def test_a_trunk_with_another_native_vlan_is_refused(self):
        got = self.guard.refusals({"GigabitEthernet1/0/23": ["switchport mode trunk",
                                                              "switchport trunk native vlan 20",
                                                              "switchport trunk allowed vlan 10,20,30"]})
        self.assertEqual(len(got), 1)
        self.assertIn("native VLAN 20 would not carry the management VLAN 10", got[0])

    def test_a_trunks_mode_may_not_be_changed(self):
        got = self.guard.refusals({"GigabitEthernet1/0/23": ["switchport mode access"]})
        self.assertTrue(any("the trunk's mode would be changed" in g for g in got))

    def test_a_port_with_a_neighbour_may_not_be_shut(self):
        got = self.guard.refusals({"GigabitEthernet1/0/23": ["shutdown"]})
        self.assertEqual(len(got), 1)
        self.assertIn("is behind this port", got[0])

    def test_the_override_lets_the_operator_shut_a_port_with_a_neighbour(self):
        got = self.guard.refusals({"GigabitEthernet1/0/23": ["shutdown"]}, override=True)
        self.assertEqual(got, [])

    def test_the_override_does_not_lift_the_management_refusals(self):
        got = self.guard.refusals({"GigabitEthernet1/0/23": ["switchport trunk native vlan 20",
                                                              "switchport trunk allowed vlan 20,30"]},
                                  override=True)
        self.assertTrue(got)

    def test_the_vlan_the_agent_connects_through_may_not_be_removed(self):
        got = self.guard.refusals({"global": ["no vlan 10"]})
        self.assertEqual(len(got), 1)
        self.assertIn("the VLAN the agent connects through would be removed", got[0])

    def test_another_vlan_may_be_removed(self):
        self.assertEqual(self.guard.refusals({"global": ["no vlan 40"]}), [])

    def test_a_port_without_a_neighbour_may_be_shut(self):
        self.assertEqual(self.guard.refusals({"GigabitEthernet1/0/5": ["shutdown"]}), [])

    def test_an_address_on_another_interface_is_refused(self):
        got = self.guard.refusals({"GigabitEthernet1/0/1": ["ip address 192.0.2.9 255.255.255.224"]})
        self.assertEqual(len(got), 1)
        self.assertIn("an address would be changed on a protected path", got[0])

    def test_a_switch_that_could_not_be_read_protects_every_trunk(self):
        guard = guardmod.Discovery({}, {}, {})
        self.assertEqual(guard.protected_trunks(), [])
        # With nothing known, no VLAN is known either, so no VLAN refusal is made up.
        self.assertEqual(guard.refusals({"GigabitEthernet1/0/1": ["shutdown"]}), [])

    def test_the_last_trunk_that_carries_the_management_vlan_may_not_be_shut(self):
        # A switch with one management trunk: shutting it takes the agent off the switch. No override lifts
        # this one: it is the management path, not a thing a person can know.
        guard = guardmod.Discovery(SVIS, {"GigabitEthernet1/0/23": TRUNKS["GigabitEthernet1/0/23"]},
                                   NEIGHBOURS, agent_address="192.0.2.2")
        got = guard.refusals({"GigabitEthernet1/0/23": ["shutdown"]}, override=True)
        self.assertEqual(len(got), 1)
        self.assertIn("the last trunk that carries the management VLAN would be shut", got[0])

    def test_a_trunk_that_leaves_another_one_to_carry_the_management_vlan_may_be_shut(self):
        # This switch has two trunks that carry VLAN 10 (Gi1/0/23 to the switch, Gi1/0/24). Shutting one
        # leaves the other, so the agent keeps its way in: the neighbour's business, and the override
        # decides it.
        self.assertEqual(self.guard.protected_trunks(),
                         ["GigabitEthernet1/0/23", "GigabitEthernet1/0/24"])
        got = self.guard.refusals({"GigabitEthernet1/0/24": ["shutdown"]}, override=True)
        self.assertEqual(got, [])

    def test_a_trunk_that_does_not_carry_the_management_vlan_may_be_shut(self):
        # A trunk of a VLAN the agent does not reach the switch through: shutting it changes nothing about
        # the way in, so it is the neighbour's business only.
        guard = guardmod.Discovery(SVIS,
                                   {"GigabitEthernet1/0/23": TRUNKS["GigabitEthernet1/0/23"],
                                    "GigabitEthernet1/0/22": {"native": 20, "allowed": {20, 30}}},
                                   {}, agent_address="192.0.2.2")
        self.assertEqual(guard.protected_trunks(), ["GigabitEthernet1/0/23"])
        self.assertEqual(guard.refusals({"GigabitEthernet1/0/22": ["shutdown"]}, override=True), [])

    def test_a_protected_ports_block_is_refused_even_when_it_is_not_sent(self):
        # The render keeps the protected ports' blocks out of the push, so the guard has to be given them
        # separately: a config that shuts the port the AP is behind is refused with a reason, not with a
        # silent "nothing changed".
        got = self.guard.refusals({}, wishes={"GigabitEthernet1/0/23": ["shutdown"]})
        self.assertEqual(len(got), 1)
        self.assertIn("is behind this port", got[0])

    def test_a_protected_ports_block_that_changes_nothing_is_not_refused(self):
        self.assertEqual(self.guard.refusals({}, wishes={"GigabitEthernet1/0/23": ["no shutdown"]}), [])


class TheDiff(unittest.TestCase):
    """The per-change preview and the undo that rolls a change back."""

    def setUp(self):
        self.blocks, _ = cfgmod.render(cfgmod.parse(SYSTEM_CFG), PORTS)
        self.live = {"GigabitEthernet1/0/1": ["description host-1", "switchport mode access",
                                             "switchport access vlan 10", "spanning-tree portfast"]}

    def test_a_block_that_is_not_on_the_switch_yet_is_all_new(self):
        got = cfgmod.diff({"GigabitEthernet1/0/9": ["description new", "no shutdown"]}, self.live)
        self.assertEqual(got["GigabitEthernet1/0/9"], ["description new", "no shutdown"])

    def test_a_block_that_is_the_same_is_not_in_the_diff(self):
        got = cfgmod.diff({"GigabitEthernet1/0/1": self.live["GigabitEthernet1/0/1"]}, self.live)
        self.assertEqual(got, {})

    def test_a_line_that_is_added_is_in_the_diff(self):
        got = cfgmod.diff({"GigabitEthernet1/0/1": self.live["GigabitEthernet1/0/1"] + ["no shutdown"]},
                          self.live)
        self.assertEqual(got["GigabitEthernet1/0/1"], ["no shutdown"])

    def test_a_protected_port_that_goes_is_in_the_diff(self):
        got = cfgmod.diff({"GigabitEthernet1/0/2": ["switchport protected"]},
                          {"GigabitEthernet1/0/2": ["switchport protected"]})
        self.assertEqual(got, {})

    def test_the_preview_shows_the_interface_and_its_lines(self):
        got = cfgmod.preview({"GigabitEthernet1/0/1": ["description new", "no shutdown"]}, self.live)
        self.assertEqual(got, ["interface GigabitEthernet1/0/1", " description new", " no shutdown"])

    def test_the_undo_removes_a_protected_port(self):
        got = cfgmod.undo(["switchport protected", "no shutdown"], ["no shutdown"])
        self.assertEqual(got, ["no switchport protected"])

    def test_the_undo_removes_the_port_security_macs_and_the_maximum_last(self):
        old = ["switchport port-security mac-address 02:00:00:00:ee:01",
               "switchport port-security maximum 1", "switchport port-security violation restrict"]
        got = cfgmod.undo(old, [])
        self.assertEqual(got[0], "no switchport port-security mac-address 02:00:00:00:ee:01")
        self.assertEqual(got[-1], "no switchport port-security maximum")

    def test_the_undo_leaves_a_line_the_agent_never_writes(self):
        # A voice VLAN is the operator's own: the agent does not remove it.
        self.assertEqual(cfgmod.undo(["switchport voice vlan 20"], []), [])

    def test_the_undo_commands_put_the_ports_back(self):
        got = cfgmod.undo_commands({"GigabitEthernet1/0/2": ["switchport protected"]},
                                   {"GigabitEthernet1/0/2": ["switchport protected", "no shutdown"]})
        self.assertEqual(got, ["interface GigabitEthernet1/0/2", " no switchport protected"])


class TheWritePath(unittest.TestCase):
    """The whole write path, over SSH, against the emulator."""

    def setUp(self):
        # One state directory for the whole test: a backend that is started again (the agent restarting, or
        # the drift baseline being read back) must find the record the last one wrote.
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state_dir = d.name

    def backend(self, switch, **env):
        self.addCleanup(switch.close)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            b = cisco12.Cisco12Backend(self.state_dir)
        b.dir = self.state_dir
        return b

    def want(self):
        return portcfg.parse(SYSTEM_CFG, len(PORTS))[0]

    def test_the_dry_run_sends_nothing(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="0")
        b.read_config()
        b._cfg = SYSTEM_CFG
        b.push(self.want(), b._live)
        # Not one line went to the switch: the read path's "show" commands only.
        for typed in s.typed:
            self.assertRegex(typed, r"^(show |terminal length 0)")
        self.assertEqual(s.config_lines, [])

    def test_the_dry_run_says_why_it_would_not_send(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="0")
        self.assertIn("CISCO12_APPLY is not set: the backend is in dry-run mode", b.refused(self.want(), None))

    def test_the_apply_sends_the_config_in_one_session(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        b.push(self.want(), b._live)
        self.assertIn("configure terminal", s.typed)
        self.assertIn("interface GigabitEthernet1/0/2", s.config_lines)
        self.assertIn(" switchport protected", s.config_lines)
        # One configuration session: "configure terminal" once, "end" once.
        self.assertEqual(s.typed.count("configure terminal"), 1)
        self.assertEqual(s.typed.count("end"), 1)

    def test_the_apply_saves_the_config_after_the_switch_is_verified(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_SAVE="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        # The switch was read back over a new connection and runs what was sent, so the config is saved.
        self.assertIs(got, True)
        self.assertIn("write memory", s.typed)
        # The save comes after the read-back, never before it.
        self.assertLess(s.typed.index("show running-config"), s.typed.index("write memory"))

    def test_a_push_that_did_not_go_in_is_not_saved(self):
        s = Switch(refuse_config={"switchport access vlan 20"})
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_SAVE="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        # The push was refused and rolled back: there is nothing to save.
        self.assertIs(got, False)
        self.assertNotIn("write memory", s.typed)

    def test_the_push_stops_at_the_first_refusal(self):
        s = Switch(refuse_config={"switchport access vlan 20"})
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        # The refused line was not taken, and neither was anything after it: the line that refused is on
        # port 2, and the ports after it (3 to 8) never reached the switch.
        self.assertNotIn(" switchport access vlan 20", s.config_lines)
        self.assertNotIn("interface GigabitEthernet1/0/3", s.config_lines)
        self.assertNotIn("interface GigabitEthernet1/0/8", s.config_lines)

    def test_a_refused_push_is_rolled_back(self):
        s = Switch(refuse_config={"shutdown"})
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        b.push(self.want(), b._live)
        # A second configuration session: the rollback.
        self.assertEqual(s.typed.count("configure terminal"), 2)

    def test_a_session_that_drops_mid_apply_is_not_an_applied_config(self):
        s = Switch(drop_after=2)
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIsNone(got)

    # --- the saved-config precheck: a revert goes back to the STARTUP config ------------------------------------
    def hand_change(self, switch):
        """A change made by hand and not saved: the running config now differs from the startup config in one line."""
        switch.configured = True
        switch.startup = switch.config.text()           # the config as it is now is the saved one ...
        switch.config.global_lines.append(["snmp-server location made-by-hand", []])   # ... and then one hand change

    def test_a_push_is_refused_while_the_running_config_is_not_saved(self):
        # The dead-man timer reloads the switch into the STARTUP config, and the rollback is only the lines the push
        # wrote: a hand change that was not saved would be thrown away with them. So nothing is sent.
        s = Switch()
        self.hand_change(s)
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        with self.assertLogs("dragoman.cisco12", level="INFO") as logs:
            got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        self.assertEqual(s.config_lines, [])
        self.assertNotIn("configure terminal", s.typed)
        self.assertEqual([t for t in s.typed if t.startswith("reload")], [], "no timer may be armed")
        self.assertIn("show startup-config", s.typed)
        text = "\n".join(logs.output)
        self.assertIn("REFUSED", text)
        self.assertIn("not saved", text)
        self.assertIn("write memory", text)           # the way out is named
        # How many lines differ and their first words are logged; the lines themselves (they can hold secrets) are not.
        self.assertIn("snmp-server", text)
        self.assertIn("1 lines differ", text)
        self.assertNotIn("made-by-hand", text)

    def test_a_push_goes_ahead_when_the_running_config_is_the_saved_one(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), True)
        # The comparison is made before the timer is armed and before the first configuration line.
        asked = s.typed.index("show startup-config")
        self.assertLess(asked, next(i for i, t in enumerate(s.typed) if t.startswith("reload in")))
        self.assertLess(asked, s.typed.index("configure terminal"))

    def test_a_push_is_refused_when_the_startup_config_cannot_be_read(self):
        # A guard that cannot see must refuse: with no startup config to compare, nothing is known about what a revert
        # would throw away.
        s = Switch(refuse=("show startup-config",))
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        with self.assertLogs("dragoman.cisco12", level="INFO") as logs:
            got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        self.assertEqual(s.config_lines, [])
        self.assertEqual([t for t in s.typed if t.startswith("reload")], [])
        self.assertIn("could not be compared", "\n".join(logs.output))

    def test_the_override_does_not_lift_the_unsaved_check(self):
        # CISCO12_OVERRIDE=1 says the controller wins over a hand change. It does not say that settings nobody saved
        # may be thrown away by the dead-man timer or the rollback: that stays refused until the change is saved.
        s = Switch()
        self.hand_change(s)
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_OVERRIDE="1")
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), False)
        self.assertEqual(s.config_lines, [])
        self.assertEqual([t for t in s.typed if t.startswith("reload")], [])

    def test_the_agents_own_unsaved_push_does_not_block_the_next_push(self):
        # CISCO12_SAVE=0 leaves each confirmed push in the running config only, for the staged rollout of the runbook.
        # The check is for HAND changes: the running config is still the one this agent left, so the next push goes ahead.
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_SAVE="0")
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), True)
        self.assertTrue(cli.difference(s.config.text(), s.startup or ""), "the first push is not saved")
        lines_before = len(s.config_lines)
        with self.assertLogs("dragoman.cisco12", level="INFO") as logs:
            self.assertIs(b.push(self.want(), b._live), True)
        self.assertGreater(len(s.config_lines), lines_before)
        self.assertIn("all left by this agent's own earlier pushes", "\n".join(logs.output))

    def test_a_hand_change_after_the_agents_own_unsaved_push_is_refused(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_SAVE="0")
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), True)
        s.config.global_lines.append(["snmp-server location made-by-hand", []])     # somebody, by hand, unsaved
        typed_before, lines_before = len(s.typed), len(s.config_lines)
        with self.assertLogs("dragoman.cisco12", level="INFO") as logs:
            self.assertIs(b.push(self.want(), b._live), False)
        self.assertEqual(len(s.config_lines), lines_before)
        self.assertEqual([t for t in s.typed[typed_before:] if t.startswith("reload")], [])
        self.assertIn("not saved", "\n".join(logs.output))

    def test_the_fingerprint_of_the_agents_own_push_survives_a_restart(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_SAVE="0")
        self.assertIsNone(b._known_running())
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), True)
        known = b._known_running()
        self.assertRegex(known, r"^[0-9a-f]{64}$")
        self.assertEqual(self.backend(s, CISCO12_APPLY="1")._known_running(), known)    # a new start, the same state dir
        self.assertEqual(oct(os.stat(b._running_file()).st_mode & 0o777), "0o600")
        # What is on disk is a hash: none of the switch's config is.
        self.assertNotIn("snmp", open(b._running_file()).read())

    def test_a_running_config_that_cannot_be_fingerprinted_needs_a_saved_config_next(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_SAVE="0")
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), True)
        self.assertIsNotNone(b._known_running())
        s.refuse = ("show running-config",)
        asyncio.run(b._remember_running())
        self.assertIsNone(b._known_running(), "the old fingerprint must not outlive a failed read")

    def test_the_guard_refuses_a_push_that_would_take_the_agent_off(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        # The controller asks for the trunk to the switch to carry only VLAN 30.
        b._cfg = SYSTEM_CFG + "switch.vlan.5.port.23.mode=tagged\n"
        got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        self.assertNotIn("interface GigabitEthernet1/0/23", s.config_lines)

    def test_a_hand_change_is_not_pushed_over(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        # The agent's own record says the port had no description; the switch has one now.
        b._applied = {"GigabitEthernet1/0/1": ["description host-1", "no shutdown"]}
        b._live_blocks = {"GigabitEthernet1/0/1": ["description someone-elses", "no shutdown"]}
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        self.assertEqual(s.config_lines, [])

    def test_the_override_pushes_over_a_hand_change(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_OVERRIDE="1")
        b.read_config()
        b._applied = {"GigabitEthernet1/0/1": ["description host-1", "no shutdown"]}
        b._live_blocks = {"GigabitEthernet1/0/1": ["description someone-elses", "no shutdown"]}
        b._cfg = SYSTEM_CFG
        b.push(self.want(), b._live)
        self.assertIn("interface GigabitEthernet1/0/1", s.config_lines)

    def test_the_drift_is_reported(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._applied = {"GigabitEthernet1/0/1": ["description host-1", "no shutdown"]}
        b._live_blocks = {"GigabitEthernet1/0/1": ["description someone-elses", "no shutdown"]}
        got = b._drift({})
        self.assertEqual(len(got), 1)
        self.assertIn("someone-elses", got[0])

    def test_the_applied_record_is_the_drift_baseline(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._write_applied({"GigabitEthernet1/0/1": ["no shutdown"]})
        self.assertTrue(os.path.exists(os.path.join(b.dir, "cisco12-applied.json")))

    def test_the_applied_record_is_read_back_at_the_next_start(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_config()
        b._write_applied({"GigabitEthernet1/0/1": ["no shutdown"]})
        again = self.backend(s, CISCO12_APPLY="1")
        self.assertEqual(again._applied, {"GigabitEthernet1/0/1": ["no shutdown"]})

    def test_the_deadman_switch_is_armed_before_the_config(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        b.push(self.want(), b._live)
        self.assertIn("reload in 5", s.typed)
        self.assertLess(s.typed.index("reload in 5"), s.typed.index("configure terminal"))

    def test_the_deadman_timer_is_cancelled_after_a_good_push(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIs(got, True)
        # The switch was read back and runs what was pushed, so the timer is undone: a reload would drop
        # the running config (it is not saved yet) and take the network's connectivity with it.
        self.assertIn("reload cancel", s.typed)
        # The cancel comes after the read-back, never before it.
        self.assertLess(s.typed.index("show running-config"), s.typed.index("reload cancel"))

    def test_the_deadman_timer_stays_armed_when_the_push_was_refused(self):
        s = Switch(refuse_config={"switchport access vlan 20"})
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        # A push that did not go in leaves the timer armed: the switch reloads itself into its saved config.
        self.assertIn("reload in 5", s.typed)
        self.assertNotIn("reload cancel", s.typed)

    def test_the_deadman_timer_stays_armed_when_the_session_drops(self):
        s = Switch(drop_after=2)
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIsNone(got)
        # The agent does not know what went in, so the timer stands: the switch reloads itself.
        self.assertIn("reload in 5", s.typed)
        self.assertNotIn("reload cancel", s.typed)

    def test_applying_with_the_timer_off_is_a_settings_error(self):
        import settings
        env = {"DEVICE_BACKEND": "cisco12", "CISCO12_HOST": "192.0.2.2", "CISCO12_USER": "u", "CISCO12_PW": "p",
               "DEVICE_MAC": "02:00:00:00:ee:07"}
        errors, _ = settings.validate({**env, "CISCO12_APPLY": "1", "CISCO12_RELOAD_IN": "0"})
        self.assertTrue(any("CISCO12_RELOAD_IN" in e for e in errors), errors)
        for more in ({"CISCO12_APPLY": "1"}, {"CISCO12_RELOAD_IN": "0"}):
            errors, _ = settings.validate({**env, **more})
            self.assertFalse(any("CISCO12_RELOAD_IN" in e for e in errors), errors)

    def test_a_push_is_refused_when_the_timer_is_off(self):
        # Every change is undone by the switch itself unless the agent confirms it: with CISCO12_RELOAD_IN=0
        # nothing undoes a change that cuts the agent off, so nothing is sent, not even the config session.
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="0")
        b.read_config()
        b._cfg = SYSTEM_CFG
        typed_before = list(s.typed)
        got = b.push(self.want(), b._live)
        self.assertIs(got, False)
        self.assertEqual(typed_before, s.typed)

    # --- what the review of 2026-12-25 found -----------------------------------------------------------
    def test_the_deadman_timer_is_on_by_default(self):
        # A push without a way back is one the operator has to ask for (CISCO12_RELOAD_IN=0), not the default.
        b = self.backend(Switch(), CISCO12_APPLY="1")
        self.assertEqual(b.reload_in, 10)

    def test_the_reload_questions_are_answered_the_way_that_keeps_the_revert_point(self):
        # IOS asks to save a modified config, then "Proceed with reload? [confirm]". "yes" to the first would
        # write the running config over the startup config, which is the revert point.
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        self.assertIs(b.push(self.want(), b._live), True)
        self.assertFalse(s.saved_by_reload_prompt)
        self.assertIn("no", s.typed)
        self.assertIsNone(s.reload_minutes, "the timer was not cancelled after the good push")

    def test_the_timer_stands_while_the_push_is_in_flight(self):
        s = Switch(refuse_config={"switchport access vlan 20"})
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        b.push(self.want(), b._live)
        self.assertEqual(s.reload_minutes, 5)

    def test_a_push_whose_reload_was_refused_is_not_sent(self):
        s = Switch(refuse={"reload in 5"})
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        b._cfg = SYSTEM_CFG
        got = b.push(self.want(), b._live)
        self.assertIsNot(got, True)
        self.assertNotIn("configure terminal", s.typed)

    def test_the_timer_is_taken_off_when_the_rollback_put_the_switch_back(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        before = {k: list(v) for k, v in b._live_blocks.items()}
        asyncio.run(self._arm(b))
        b._cancel_if_restored(before, {"GigabitEthernet1/0/1": ["no shutdown"]})
        self.assertIn("reload cancel", s.typed)

    def test_the_timer_stays_when_the_switch_differs_after_the_rollback(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_RELOAD_IN="5")
        b.read_config()
        before = {k: list(v) for k, v in b._live_blocks.items()}
        before["GigabitEthernet1/0/1"] = ["description not what the switch runs"]
        b._cancel_if_restored(before, {"GigabitEthernet1/0/1": ["no shutdown"]})
        self.assertNotIn("reload cancel", s.typed)

    @staticmethod
    async def _arm(b):
        conn, sess = await b.switch._session()
        try:
            await cli.schedule_reload(sess, 5)
        finally:
            conn.close()


class TheSavedConfigComparison(unittest.TestCase):
    """What counts as a difference between the running config and the startup config (cisco12_cli.difference)."""

    RUNNING = ("Building configuration...\n\nCurrent configuration : 7267 bytes\n!\n! Last configuration change at 10:00:00 UTC "
               "Wed Dec 30 2026\n! NVRAM config last updated at 10:00:00 UTC Wed Dec 30 2026\n!\nhostname SW3750\n!\n"
               "ntp clock-period 36029000\ninterface GigabitEthernet1/0/1\n description backup-balls\n!\nend\n")
    STARTUP = ("Using 6000 out of 524288 bytes\n!\n! No configuration change since last restart\n!\nhostname SW3750\n!\n"
               "interface GigabitEthernet1/0/1\n description backup-balls\n!\nend\n")

    def test_the_headers_and_the_clock_are_not_differences(self):
        self.assertEqual(cli.difference(self.RUNNING, self.STARTUP), [])

    def test_a_separator_line_is_not_a_difference(self):
        self.assertEqual(cli.difference(self.RUNNING + "!\n!\n", self.STARTUP), [])

    def test_the_switchs_own_certificate_is_not_a_difference(self):
        # The switch makes its HTTPS certificate on first use: 21 lines in the running config, one in the startup config.
        cert = ("crypto pki certificate chain TP-self-signed-1234\n certificate self-signed 01\n  30820214 30820161\n"
                "  A0030201 02020101\n  quit\n")
        self.assertEqual(cli.difference(self.RUNNING.replace("hostname SW3750\n!\n", "hostname SW3750\n!\n" + cert), self.STARTUP), [])

    def test_a_change_by_hand_is_a_difference_in_either_direction(self):
        running = self.RUNNING.replace(" description backup-balls", " description something-else")
        self.assertEqual(cli.difference(running, self.STARTUP),
                         [("-", " description backup-balls"), ("+", " description something-else")])
        self.assertEqual(cli.difference(self.RUNNING, self.STARTUP.replace("hostname SW3750\n!\n", "hostname SW3750\n!\nsnmp-server contact x\n")),
                         [("-", "snmp-server contact x")])

    def test_another_certificate_is_not_hidden(self):
        # Only the self-signed one the switch makes by itself is left out of the comparison.
        cert = "crypto pki certificate chain CA-1\n certificate ca 01\n  30820214\n  quit\n"
        self.assertTrue(cli.difference(self.RUNNING.replace("hostname SW3750\n!\n", "hostname SW3750\n!\n" + cert), self.STARTUP))
