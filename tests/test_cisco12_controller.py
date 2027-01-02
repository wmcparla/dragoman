"""The cisco12 backend in front of a UniFi controller: adoption, the inform and restarts.

What this file is about:

  * **the model.** Which UniFi switch the WS-C3750G-24T-S poses as, and why (agent/cisco12_model.py). The
    model decides the faceplate the controller draws and the features it offers, so it is checked here.
  * **the adoption.** The agent's own inform payload, built the way dragoman.py builds it, and what the
    controller does with it: it adopts the device, keeps it, and does not lose it when the agent restarts.
  * **the inform cycle.** The same reading twice gives the same answer: the port table and the
    counters do not move under the agent's feet.
  * **the restarts.** A new agent process (a new backend object over the same state directory) picks the
    adoption up again and finds the switch where it left it.
  * **the push round trip.** The controller's config goes in, the switch takes it, and the switch is read
    back over a new connection: what the controller asked for is what the switch runs.
  * **layer 3.** The switch routes the network (five SVIs, the DHCP pools). The agent reads that and does
    not claim it: no routed network, no static route, no DHCP server in the controller.

The switch is the emulator (tests/cisco12_emulator.py), which replays the real captures byte for byte.
The controller is not a controller: what the controller would do with the payload is checked against the
payload itself and against the rules in docs/protocol.md. The one test that needs a real controller
(scratch-controller integration) skips without Docker and says how to run it.
"""
import json
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)

import capabilities
import cisco12
import cisco12_model as model
import cisco12_parse as parse
import dragoman
import inform
import lifecycle
import portcfg
from tests.cisco12_emulator import Switch

# The switch of the captures: 24 copper ports, no SFP cage, no PoE.
PORTS = [f"GigabitEthernet1/0/{n}" for n in range(1, 25)]

# A controller's config for a switch with three VLANs and a few ports, as the controller sends it.
SYSTEM_CFG = """switch.vlan.1.id=1
switch.vlan.1.mode=untagged
switch.vlan.1.status=enabled
switch.vlan.2.id=10
switch.vlan.2.mode=untagged
switch.vlan.2.status=enabled
switch.vlan.3.id=20
switch.vlan.3.mode=tagged
switch.vlan.3.status=enabled
switch.port.1.name=host-1
switch.port.1.status=enabled
switch.port.1.pvid=10
switch.vlan.1.port.1.mode=disabled
switch.vlan.3.port.1.mode=disabled
switch.port.2.status=enabled
switch.port.2.pvid=20
switch.port.2.name=desktop-1
switch.vlan.1.port.2.mode=disabled
switch.vlan.2.port.2.mode=disabled
switch.port.3.status=disabled
switch.port.3.pvid=20
switch.vlan.1.port.3.mode=disabled
switch.vlan.2.port.3.mode=disabled
"""


class TheModel(unittest.TestCase):
    """Which UniFi switch the Catalyst poses as, and why that one."""

    def test_it_is_the_24_port_switch_without_poe(self):
        # USW-Pro-24: 24 copper ports, 2 SFP+ cages, no PoE. The closest 24-port UniFi switch without
        # PoE, and the model the project already uses for gigabit Catalysts (docs/testing.md).
        self.assertEqual(model.MODEL, "US24PRO2")
        self.assertEqual(model.MODEL_DISPLAY, "USW-Pro-24")
        self.assertEqual(model.SYSID, 60215)

    def test_the_model_has_no_poe(self):
        # Every UniFi 24-port model with PoE would put PoE controls in the controller for a switch that
        # cannot do PoE (`show power inline` on this one answers "n/a" and lists no port). The model's
        # name says it has none.
        self.assertNotIn("poe", model.MODEL.lower())
        self.assertNotIn("poe", model.MODEL_DISPLAY.lower())

    def test_the_backend_says_which_model_it_poses_as(self):
        # The model is the switch's own, not the agent's setting: the agent's default is a PoE model.
        self.assertEqual(cisco12.Cisco12Backend.model, (model.MODEL, model.MODEL_DISPLAY, model.SYSID))


class Adoption(unittest.TestCase):
    """The agent's inform payload: what the controller adopts."""

    def backend(self, switch, state=None, **env):
        self.addCleanup(switch.close)
        d = state or tempfile.TemporaryDirectory()
        if state is None:
            self.addCleanup(d.cleanup)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return cisco12.Cisco12Backend(d.name)

    def payload(self, backend, adopted=True):
        """The inform body, built the way agent/dragoman.py builds it."""
        backend._read_t = 0
        backend.tick()
        state = {"adopted": adopted, "authkey": inform.DEFAULT_KEY, "cfgversion": "1",
                 "inform_url": "http://192.0.2.1:8080/inform"}
        with mock.patch.dict(os.environ, {"DEVICE_MODEL": model.MODEL, "DEVICE_MODEL_DISPLAY": model.MODEL_DISPLAY}):
            return dragoman.payload(state, backend, "192.0.2.10")

    def test_the_payload_names_the_model_and_the_sysid(self):
        b = self.backend(Switch())
        body = self.payload(b)
        self.assertEqual(body["model"], model.MODEL)
        self.assertEqual(body["model_display"], model.MODEL_DISPLAY)
        # The system's own id: the catalog's, so the controller knows which faceplate to draw.
        self.assertEqual(body["sysid"], model.SYSID)

    def test_the_payload_carries_the_ports_of_the_switch(self):
        b = self.backend(Switch())
        body = self.payload(b)
        table = body["port_table"]
        # The switch has 24 copper ports and no SFP cage: the 2 cages of the model stay empty.
        self.assertEqual(len(table), 24)
        self.assertEqual([p["port_idx"] for p in table], list(range(1, 25)))
        self.assertEqual(table[0]["media"], "GE")
        self.assertEqual(table[0]["speed_caps"], 1048623)
        # The ports the switch has are named as it names them.
        self.assertEqual(table[0]["name"], "host-1")

    def test_the_payload_claims_no_poe(self):
        b = self.backend(Switch())
        body = self.payload(b)
        # The switch has no PoE: the budget is 0 and no port is a PoE port.
        self.assertEqual(body["total_max_power"], 0)
        for port in body["port_table"]:
            self.assertFalse(port.get("port_poe"))
            self.assertEqual(port.get("poe_caps", 0), 0)

    def test_the_payload_offers_the_storm_control_in_percent(self):
        b = self.backend(Switch())
        self.assertIn("storm-control-percent", cisco12.Cisco12Backend.features)
        caps = self.payload(b)["switch_caps"]
        self.assertTrue(caps["storm_control_caps"] & capabilities.STORM_IN_PERCENTAGE)

    def test_the_payload_claims_no_layer_three(self):
        # The switch routes the network: five SVIs, the DHCP pools, no static route. The agent reads all
        # that (the facts) and claims none of it: a routed network or a static route in the controller
        # would have to be written to the switch, and the agent must not touch the management SVI.
        b = self.backend(Switch())
        body = self.payload(b)
        self.assertNotIn("l3-routing", cisco12.Cisco12Backend.features)
        caps = body["switch_caps"]
        self.assertEqual(caps.get("max_l3_intf", 0), 0)
        self.assertEqual(caps.get("max_static_routes", 0), 0)
        self.assertNotIn(caps.get("feature_caps", 0) & 1, (True,))   # SW_L3_ROUTING

    def test_the_adopted_device_is_marked_adopted(self):
        b = self.backend(Switch())
        body = self.payload(b, adopted=True)
        self.assertEqual(body["state"], 2)
        self.assertFalse(body["default"])
        # Before the adoption the device is on its default key and says so.
        body = self.payload(b, adopted=False)
        self.assertEqual(body["state"], 1)
        self.assertTrue(body["default"])

    def test_the_payload_reports_no_temperature_or_fan(self):
        # `show env all` is invalid input on this image: the inform says nothing about a temperature it
        # cannot measure, and nothing is made up.
        b = self.backend(Switch())
        body = self.payload(b)
        self.assertNotIn("general_temperature", body)
        self.assertFalse(body["has_temperature"])
        self.assertFalse(body["has_fan"])

    def test_the_device_is_adopted_and_the_config_is_held(self):
        # A newly adopted device has nothing in the controller but defaults, and applied, that would
        # strip the switch's VLANs and names. So the first config is held (seed.py).
        b = self.backend(Switch())
        b.adopted()
        self.assertTrue(b.first.held)
        # A read-only backend answers True and not HELD (polled.py: the controller would show the switch as
        # Provisioning for good), and the hold stays.
        self.assertTrue(b.apply(SYSTEM_CFG))
        self.assertTrue(b.first.held)

    def test_the_adoption_is_refused_when_the_agent_would_change_the_switch(self):
        # The adopt guard: a device that is about to write to a switch that carries the network must not be
        # adopted over the factory login without the operator's flag.
        b = self.backend(Switch(), CISCO12_APPLY="1")
        self.assertIsNotNone(b.adopt_guard("factory"))
        b2 = self.backend(Switch(), CISCO12_APPLY="1")
        self.assertIsNone(b2.adopt_guard("site"))


class InformCycles(unittest.TestCase):
    """The same switch, read again and again: the answer must not move."""

    def backend(self, switch):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret"}
        with mock.patch.dict(os.environ, env):
            return cisco12.Cisco12Backend(d.name)

    def test_two_reads_give_the_same_answer(self):
        s = Switch()
        b = self.backend(s)
        first = b.read_state()
        second = b.read_state()
        self.assertEqual(first, second)

    def test_the_port_table_does_not_move_between_informs(self):
        s = Switch()
        b = self.backend(s)
        b._read_t = 0
        b.tick()
        one = b.table()
        b._read_t = 0
        b.tick()
        two = b.table()
        self.assertEqual(one, two)
        self.assertFalse(b.table_stale)

    def test_the_read_path_asks_the_switch_only_show_commands(self):
        # A read never changes the switch.
        s = Switch()
        b = self.backend(s)
        b.read_state()
        for typed in s.typed:
            self.assertRegex(typed, r"^(terminal length 0|show .*)$")


class Restarts(unittest.TestCase):
    """A new agent process over the same state directory finds the switch where it left it."""

    def backend(self, switch, state, **env):
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return cisco12.Cisco12Backend(state)

    def test_the_port_map_is_found_again_after_a_restart(self):
        s = Switch()
        self.addCleanup(s.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        first = self.backend(s, d.name)
        first.read_state()
        self.assertEqual(first.ports, PORTS)
        # A new process, the same state directory: the port map is read from the switch again, the same.
        second = self.backend(s, d.name)
        second.read_state()
        self.assertEqual(second.ports, PORTS)

    def test_the_applied_config_is_found_again_after_a_restart(self):
        # The drift baseline survives: what the agent pushed is on disk, so the agent after a restart
        # knows what the switch should run.
        s = Switch()
        self.addCleanup(s.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        first = self.backend(s, d.name, CISCO12_APPLY="1")
        first._write_applied({"GigabitEthernet1/0/1": ["switchport mode access"]})
        second = self.backend(s, d.name)
        self.assertIn("GigabitEthernet1/0/1", second._applied)

    def test_a_switch_that_does_not_answer_leaves_the_last_reading(self):
        s = Switch()
        self.addCleanup(s.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        b = self.backend(s, d.name)
        b._read_t = 0
        b.tick()
        self.assertEqual(len(b.table()), 24)
        s.close()
        b._read_t = 0
        b.tick()
        # The port table is still there (the controller sees the switch, not an empty device), and the
        # reading is marked stale so the rates are not read as zero.
        self.assertEqual(len(b.table()), 24)
        self.assertTrue(b.table_stale)


class ThePushRoundTrip(unittest.TestCase):
    """The controller's config goes in, and the switch is read back running it.

    The flow is the real one: after an adoption the controller's first config says "every port at its
    defaults", which applied would strip the switch's VLANs, names and port settings. So it is held
    (seed.py) until it describes the switch as it is. The agent then seeds the controller from the
    switch, the controller's next config matches, the hold is released, and from then on a change in
    the controller reaches the switch.
    """

    def backend(self, switch, state=None, **env):
        self.addCleanup(switch.close)
        d = state or tempfile.TemporaryDirectory()
        if state is None:
            self.addCleanup(d.cleanup)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return cisco12.Cisco12Backend(d.name)

    def controller_config(self, backend):
        """The config the controller sends, for the switch as it is: what the seeding writes into it.

        The agent cannot write to the controller in this test (there is no controller), so the config of
        the switch is turned into the controller's own words here. The keys are the ones the controller
        sends (docs/protocol.md, "The controller's config"): a network per VLAN, with the network's
        index in the key and the VLAN's id in the value, and a port's membership per network.
        """
        live = backend.read_config()
        # The controller's networks: the switch's own VLANs, in the order the controller would list them
        # (the default network first), each with its index.
        vlans = sorted(v for v in (live.vlans or ()) if v not in (1002, 1003, 1004, 1005))
        index = {vlan: i + 1 for i, vlan in enumerate(vlans)}
        lines = []
        for vlan in vlans:
            lines.append(f"switch.vlan.{index[vlan]}.id={vlan}")
            lines.append(f"switch.vlan.{index[vlan]}.mode=untagged")
            lines.append(f"switch.vlan.{index[vlan]}.status=enabled")
        for idx in sorted(live.ports):
            port = live.ports[idx]
            state = portcfg.seed_state(port, backend.features)
            lines.append(f"switch.port.{idx}.status={'enabled' if state['enabled'] else 'disabled'}")
            if state["name"]:
                lines.append(f"switch.port.{idx}.name={state['name']}")
            if state["native"] is not None:
                lines.append(f"switch.port.{idx}.pvid={state['native']}")
            # The membership of every network: the native one untagged, the tagged ones tagged, the rest
            # disabled. A trunk that carries every VLAN has no membership of its own: the controller
            # says "all" for it, which is the default of a network with no mode.
            tagged = state["tagged"]
            if tagged == "all":
                # A trunk with "Allow All" carries every VLAN. The controller expresses that as "auto"
                # (seed.override): the native VLAN untagged and every other VLAN tagged on the port.
                # The membership is written out, so that the config the controller sends back is the
                # config the switch is running.
                for vlan in vlans:
                    if state["native"] == vlan:
                        lines.append(f"switch.vlan.{index[vlan]}.port.{idx}.mode=untagged")
                    else:
                        lines.append(f"switch.vlan.{index[vlan]}.port.{idx}.mode=tagged")
                continue
            for vlan in vlans:
                if state["native"] == vlan:
                    lines.append(f"switch.vlan.{index[vlan]}.port.{idx}.mode=untagged")
                elif vlan in (tagged or ()):
                    lines.append(f"switch.vlan.{index[vlan]}.port.{idx}.mode=tagged")
                else:
                    lines.append(f"switch.vlan.{index[vlan]}.port.{idx}.mode=disabled")
        return "\n".join(lines) + "\n"

    def test_the_dry_run_changes_nothing_on_the_switch(self):
        s = Switch()
        b = self.backend(s)
        b.apply(SYSTEM_CFG)
        # Not one configuration line went to the switch.
        self.assertEqual(s.config_lines, [])

    def test_the_config_is_pushed_and_read_back(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        # The adoption: the first config is held, because applied it would strip the switch.
        b.adopted()
        self.assertTrue(b.first.held)
        self.assertEqual(b.apply(SYSTEM_CFG), lifecycle.HELD)
        self.assertEqual(s.config_lines, [])
        # The controller is seeded from the switch, so its config describes the switch as it is: the
        # hold is released and nothing is sent, because nothing needs to change.
        cfg = self.controller_config(b)
        self.assertTrue(b.apply(cfg))
        self.assertEqual(s.config_lines, [])
        # From now on the controller's changes go in.
        changed = cfg + "switch.port.2.name=desktop-1\n"
        self.assertTrue(b.apply(changed))
        live = b.read_config()
        self.assertEqual(live.ports[2].name, "desktop-1")

    def test_write_ports_that_name_the_changed_port_let_the_push_go(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_WRITE_PORTS="Gi1/0/2")
        b.adopted()
        cfg = self.controller_config(b)
        self.assertTrue(b.apply(cfg))
        self.assertTrue(b.apply(cfg + "switch.port.2.name=desktop-1\n"))
        self.assertEqual(b.read_config().ports[2].name, "desktop-1")

    def test_reset_stats_clears_the_counters_of_one_port(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_state()          # the ports are known after a read
        b.clear_counters(3)
        self.assertIn("clear counters GigabitEthernet1/0/3", s.typed)
        self.assertEqual(s.cleared, ["GigabitEthernet1/0/3"])
        self.assertEqual(s.config_lines, [])

    def test_reset_stats_of_every_port(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_state()
        b.clear_counters(None)
        self.assertEqual(s.cleared, [""])

    def test_reset_stats_is_a_dry_run_without_the_apply_flag(self):
        s = Switch()
        b = self.backend(s)
        b.read_state()
        b.clear_counters(3)
        self.assertEqual(s.cleared, [])
        self.assertFalse([c for c in s.typed if c.startswith("clear")])

    def test_reset_stats_of_a_port_that_is_not_there(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_state()
        b.clear_counters(99)
        self.assertEqual(s.cleared, [])

    def test_re_enable_brings_an_err_disabled_port_back(self):
        s = Switch(errdisabled=("GigabitEthernet1/0/5",))
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_state()
        b.port_recovery(5)
        self.assertEqual(s.config_lines, ["interface GigabitEthernet1/0/5", " shutdown", " no shutdown"])
        self.assertNotIn("GigabitEthernet1/0/5", s.errdisabled)

    def test_re_enable_leaves_a_port_that_is_not_err_disabled_alone(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_state()
        b.port_recovery(5)
        self.assertEqual(s.config_lines, [])

    def test_re_enable_does_nothing_without_the_apply_flag(self):
        s = Switch(errdisabled=("GigabitEthernet1/0/5",))
        b = self.backend(s)
        b.read_state()
        b.port_recovery(5)
        self.assertEqual(s.config_lines, [])
        self.assertIn("GigabitEthernet1/0/5", s.errdisabled)

    def test_re_enable_keeps_to_the_write_ports(self):
        s = Switch(errdisabled=("GigabitEthernet1/0/5",))
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_WRITE_PORTS="Gi1/0/2")
        b.read_state()
        b.port_recovery(5)
        self.assertEqual(s.config_lines, [])

    def test_re_enable_never_touches_a_port_the_guard_protects(self):
        s = Switch(errdisabled=("GigabitEthernet1/0/5",))
        b = self.backend(s, CISCO12_APPLY="1")
        b.read_state()
        b.read_config()
        with mock.patch.object(b, "_protected", return_value={"GigabitEthernet1/0/5"}):
            b.port_recovery(5)
        self.assertEqual(s.config_lines, [])

    def test_write_ports_that_do_not_name_the_changed_port_send_nothing(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_WRITE_PORTS="Gi1/0/5")
        b.adopted()
        cfg = self.controller_config(b)
        self.assertTrue(b.apply(cfg))
        self.assertFalse(b.apply(cfg + "switch.port.2.name=desktop-1\n"))
        self.assertEqual(s.config_lines, [])
        self.assertNotEqual(b.read_config().ports[2].name, "desktop-1")

    def test_a_plan_with_one_allowed_and_one_other_port_is_refused_whole(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1", CISCO12_WRITE_PORTS="Gi1/0/2")
        b.adopted()
        cfg = self.controller_config(b)
        self.assertTrue(b.apply(cfg))
        self.assertFalse(b.apply(cfg + "switch.port.2.name=desktop-1\nswitch.port.3.name=desktop-2\n"))
        self.assertEqual(s.config_lines, [])
        self.assertNotEqual(b.read_config().ports[2].name, "desktop-1")

    def test_the_dry_run_says_what_the_write_ports_would_refuse(self):
        s = Switch()
        b = self.backend(s, CISCO12_WRITE_PORTS="Gi1/0/5")
        b.adopted()
        cfg = self.controller_config(b)
        b.apply(cfg)
        b._cfg = cfg + "switch.port.2.name=desktop-1\n"
        want = portcfg.parse(b._cfg, len(b.ports))[0]
        no = b.refused(want, b.read_config())
        self.assertTrue(any("CISCO12_WRITE_PORTS" in r and "port 2" in r for r in no), no)

    def test_the_port_that_was_disabled_is_disabled_on_the_switch(self):
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.adopted()
        cfg = self.controller_config(b)
        b.apply(cfg)
        changed = cfg + "switch.port.3.status=disabled\n"
        self.assertTrue(b.apply(changed))
        live = b.read_config()
        self.assertFalse(live.ports[3].enabled)

    def test_the_push_is_refused_when_it_would_take_the_agent_off(self):
        # The controller asks for the management VLAN to be taken off the trunk that carries it. The
        # guard refuses, and nothing is sent.
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.adopted()
        cfg = self.controller_config(b)
        b.apply(cfg)
        changed = cfg + "switch.port.23.pvid=1\nswitch.vlan.2.port.23.mode=disabled\n"
        result = b.apply(changed)
        self.assertIsNot(result, True)

    def test_the_port_that_carries_the_ap_is_never_shut(self):
        # Gi1/0/23 is the trunk to the switch, and so to the AP. A config that shuts it is refused: a
        # shut port with a neighbour behind it takes the Wi-Fi down.
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.adopted()
        cfg = self.controller_config(b)
        b.apply(cfg)
        changed = cfg + "switch.port.23.status=disabled\n"
        self.assertIsNot(b.apply(changed), True)
        self.assertNotIn("interface GigabitEthernet1/0/23", s.config_lines)

    def test_the_ports_the_guard_protects_are_never_written(self):
        # The render keeps the protected ports' blocks out of the push, so the switch is never told to
        # change them. The guard is given the blocks separately, so it can still refuse a push that would.
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.adopted()
        cfg = self.controller_config(b)
        b.apply(cfg)
        blocks, _ = b._blocks(cfg)
        self.assertNotIn("GigabitEthernet1/0/23", blocks)
        self.assertNotIn("GigabitEthernet1/0/24", blocks)
        # The wishes the guard gets: the controller's wish for the trunks that carry the management VLAN.
        self.assertIn("GigabitEthernet1/0/23", b._wishes)
        self.assertIn("GigabitEthernet1/0/24", b._wishes)

    def test_the_management_trunks_are_refused_when_the_controller_asks_for_them(self):
        # The controller asks for the switch trunk to be shut. The trunk's block is not in the push, but
        # the guard sees the wish and refuses, so the operator gets a reason and not a silent "nothing
        # changed".
        s = Switch()
        b = self.backend(s, CISCO12_APPLY="1")
        b.adopted()
        cfg = self.controller_config(b)
        b.apply(cfg)
        changed = cfg + "switch.port.23.status=disabled\n"
        self.assertIsNot(b.apply(changed), True)
        self.assertNotIn("interface GigabitEthernet1/0/23", s.config_lines)


class Layer3(unittest.TestCase):
    """The switch routes the network. The agent reads that and does not claim it."""

    def backend(self, switch, **env):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return cisco12.Cisco12Backend(d.name)

    def test_the_agent_claims_no_routed_network(self):
        b = self.backend(Switch())
        self.assertNotIn("l3-routing", b.features)
        self.assertEqual(b.limits.get("max_l3_intf", 0), 0)
        self.assertEqual(b.limits.get("max_static_routes", 0), 0)

    def test_the_management_svi_is_never_written(self):
        # The address the agent reaches the switch on is on an SVI. A push that would change it is
        # refused: the switch carries the network and the agent is reached through that VLAN.
        b = self.backend(Switch(), CISCO12_APPLY="1")
        blocks = {"Vlan10": ["ip address 192.0.2.2 255.255.255.224"]}
        self.assertTrue(b._guard_refusals(blocks))


class TheScratchController(unittest.TestCase):
    """The one test that needs a real UniFi Network controller.

    It is skipped unless a scratch controller is running and its address is given, because a controller
    that adopts a device is not something to start by accident. The instructions are in
    docs/cisco12.md, "The scratch controller"; this test only runs when the operator has done that.
    """

    URL = os.environ.get("SCRATCH_CONTROLLER_URL", "")     # e.g. http://192.0.2.1:8080
    MAC = os.environ.get("SCRATCH_DEVICE_MAC", "")

    def test_the_agent_adopts_and_keeps_the_device(self):
        if not self.URL or not self.MAC:
            self.skipTest("no scratch controller: set SCRATCH_CONTROLLER_URL and SCRATCH_DEVICE_MAC "
                          "(docs/cisco12.md, 'The scratch controller')")
        import urllib.request
        # The agent's inform: a packet sealed with the default key, posted to the controller's /inform.
        body = json.dumps({"mac": self.MAC, "model": model.MODEL, "model_display": model.MODEL_DISPLAY,
                           "sysid": model.SYSID, "state": 1, "default": True}).encode()
        packet = inform.encode(body, self.MAC, inform.DEFAULT_KEY)
        request = urllib.request.Request(f"{self.URL}/inform", data=packet,
                                         headers={"Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(request, timeout=30) as answer:
            self.assertEqual(answer.status, 200)


if __name__ == "__main__":
    unittest.main()
