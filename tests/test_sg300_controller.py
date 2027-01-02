"""The SG300 backend in the controller's own loop (docs/sg300.md, "In the controller").

What the controller sees of the switch: the identity it adopts, the port table it draws, the capabilities it
is offered, and what happens when the controller restarts or the agent does.

The switch is the emulator (tests/emulator/sg300.py), which answers as the recorded SG300-10PP on firmware
1.4.11.4 does. Nothing here has run against a real switch: every claim about the switch is EMULATED.

What these tests prove:

  * the backend adopts as a UniFi switch of its own shape (the model, the ten ports, the PoE ports, the
    capability bits the controller offers);
  * the inform is the same at every cycle: the port table does not wander and the capabilities do not
    change between two informs;
  * the state survives a restart: the agent's record of what it applied is in the state directory and a
    backend that starts again with it knows what the switch runs;
  * a config the controller sends goes to the switch and comes back: the round trip through the project's
    own comparison, the push and the read-back.

The scratch controller (a real UniFi Network application in Docker) is a separate test, in
tests/test_sg300_lab.py, which skips when there is no Docker.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)

import capabilities
import dragoman
import portcfg
import sg300
import sg300_ctrl
from tests.emulator.sg300 import Sg300

KEY = "0" * 32
STATE = {"authkey": KEY, "cfgversion": "v1", "adopted": True, "inform_url": "http://192.0.2.1:8080/inform"}


class Backend:
    """The backend against the emulator, with the settings a test needs."""

    def __init__(self, testcase, switch, **env):
        testcase.addCleanup(switch.close)
        self.switch = switch
        self.dir = tempfile.TemporaryDirectory()
        testcase.addCleanup(self.dir.cleanup)
        self.env = {"SG300_HOST": "127.0.0.1", "SG300_PORT": str(switch.port), "SG300_USER": "reader",
                    "SG300_PW": "secret", "FIRST_PUSH": "apply", **env}
        with mock.patch.dict(os.environ, self.env):
            self.backend = sg300.Sg300Backend(self.dir.name)
        self.backend.state_dir = self.dir.name

    def restart(self, **env):
        """A new backend over the same state directory: what an agent restart looks like."""
        with mock.patch.dict(os.environ, {**self.env, **env}):
            b = sg300.Sg300Backend(self.dir.name)
        b.state_dir = self.dir.name
        return b


# --- the model the switch poses as ------------------------------------------------------------------------------

class Model(unittest.TestCase):
    """The UniFi model the backend draws as, and why that one."""

    def test_the_model_is_a_ten_port_poe_switch(self):
        # USLP8P is the USW Pro 8 PoE: eight PoE copper ports and two SFP+ cages, ten ports in all.
        b = Backend(self, Sg300())
        self.assertEqual(b.backend.model, ("USLP8P", "USW-Pro-8-PoE", 60762))

    def test_the_model_is_not_the_agents_default(self):
        # The default is a 24-port switch: an SG300-10PP has ten ports, so the backend says which model it is.
        self.assertNotEqual(Backend(self, Sg300()).backend.model[0], dragoman.MODEL)

    def test_the_model_follows_the_number_of_ports(self):
        # The controller refuses the port settings of a switch with more ports than its model has, so an SG300-28 or
        # an SG300-52 cannot pose as the ten-port model. The choice is discover.model_for()'s, as for the other backends.
        b = Backend(self, Sg300()).backend
        for count, code in ((8, "USL8LP"), (10, "USLP8P"), (28, "USPH24P"), (52, "US48PRO2")):
            b.ports = list(range(1, count + 1))
            self.assertEqual(b.model[0], code, f"{count} ports")

    def test_the_model_before_the_ports_are_known_is_the_ten_port_one(self):
        # SG300_PORTS=auto: the map is made at the first read, and until then the ten-port model of the SG300-10PP is used.
        b = Backend(self, Sg300()).backend
        b.ports = []
        self.assertEqual(b.model, ("USLP8P", "USW-Pro-8-PoE", 60762))

    def test_a_switch_with_more_ports_than_any_model_falls_back_to_the_agents_default(self):
        b = Backend(self, Sg300()).backend
        b.ports = list(range(1, 100))
        self.assertIsNone(b.model)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dragoman.model_identity(b), (dragoman.MODEL, dragoman.MODEL_DISPLAY, dragoman.SYSID))

    def test_the_agent_poses_as_the_models_of_the_backend(self):
        switch = Sg300()
        b = Backend(self, switch)
        env = {k: v for k, v in os.environ.items()
               if k not in ("DEVICE_MODEL", "DEVICE_MODEL_DISPLAY", "DEVICE_SYSID")}
        with mock.patch.dict(os.environ, env, clear=True):
            code, display, sysid = dragoman.model_identity(b.backend)
        self.assertEqual((code, display, sysid), ("USLP8P", "USW-Pro-8-PoE", 60762))

    def test_the_operators_settings_are_the_operators_own(self):
        # DEVICE_MODEL set by the operator wins over the backend's own model.
        switch = Sg300()
        b = Backend(self, switch)
        with mock.patch.dict(os.environ, {"DEVICE_MODEL": "US8P150", "DEVICE_MODEL_DISPLAY": "US-8-150W"}):
            code, display, _ = dragoman.model_identity(b.backend)
        self.assertEqual((code, display), ("US8P150", "US-8-150W"))


# --- what the controller sees ------------------------------------------------------------------------------------

class Inform(unittest.TestCase):
    """The inform the controller gets: the identity, the ports, the capabilities."""

    def setUp(self):
        self.switch = Sg300()
        self.b = Backend(self, self.switch)
        self.backend = self.b.backend
        self.backend.tick()     # the first read: the table is empty until the switch has answered

    def payload(self):
        return dragoman.payload(dict(STATE), self.backend, "192.0.2.10")

    def test_the_inform_carries_the_model_and_the_sysid(self):
        msg = self.payload()
        self.assertEqual(msg["model"], "USLP8P")
        self.assertEqual(msg["model_display"], "USW-Pro-8-PoE")
        self.assertEqual(msg["sysid"], 60762)

    def test_the_inform_carries_the_ten_ports_of_the_switch(self):
        msg = self.payload()
        self.assertEqual([r["port_idx"] for r in msg["port_table"]], list(range(1, 11)))
        # The port names are the switch's own: the description of a port, or its own name when it has none.
        self.assertEqual([r["name"] for r in msg["port_table"]],
                         ["gi1", "AP A", "SBC", "SBC IoT", "gi5", "gi6",
                          "Uplink to SW3750 Gi1/0/23", "gi8", "gi9", "gi10"])

    def test_the_inform_carries_the_poe_ports(self):
        msg = self.payload()
        # The switch has eight PoE ports (gi1..gi8); the other two are copper without power.
        poe = [r["port_idx"] for r in msg["port_table"] if r.get("port_poe")]
        self.assertEqual(poe, list(range(1, 9)))
        self.assertEqual(msg["total_max_power"], 62)

    def test_the_inform_carries_the_link_state_and_the_clients(self):
        msg = self.payload()
        rows = {r["port_idx"]: r for r in msg["port_table"]}
        # gi2 carries the access point and gi7 the uplink to the switch above: those two are up.
        self.assertTrue(rows[2]["up"])
        self.assertTrue(rows[7]["up"])
        self.assertFalse(rows[1]["up"])
        # The clients the switch learned are on the two ports that are up.
        self.assertTrue(rows[2]["mac_table"])
        self.assertTrue(rows[7]["mac_table"])
        # The access point's neighbour is in the topology, with the chassis MAC the controller draws from.
        self.assertEqual([n["local_port_idx"] for n in msg["lldp_table"]], [2])

    def test_the_inform_carries_the_switchs_own_uptime_and_cpu(self):
        msg = self.payload()
        self.assertEqual(msg["system-stats"]["cpu"], "53")
        self.assertEqual(int(msg["system-stats"]["uptime"]), 277 * 86400 + 16 * 3600 + 26 * 60 + 57)

    def test_the_capabilities_are_only_what_the_switch_does(self):
        caps = self.backend.capabilities()
        claimed = caps["switch_caps"]["feature_caps"]
        names = sorted(n for n, (field, bit) in capabilities.FEATURES.items()
                       if field == "feature_caps" and claimed & bit == bit)
        # The backend claims device-ssh, stp, vlan-access, vlan-tagging, the forced speed, the storm control and the
        # edge port and BPDU guard of spanning tree: each is read back from the switch. It claims no IGMP snooping or
        # port isolation (neither is read back), and no LACP, jumbo frames, DHCP snooping or 802.1X: the write path
        # translates none of those to this switch (docs/sg300.md).
        self.assertIn("stp", names)
        self.assertNotIn("igmp-snooping", names)
        # Read back from the switch's own tables, so they are claimed: the storm control, and the edge port and the
        # BPDU guard of spanning tree.
        self.assertIn("storm-control", names)
        stp = caps["switch_caps"]["stp_caps"]
        self.assertEqual(stp & (capabilities.STP_BPDU_GUARD | capabilities.STP_AUTO_EDGE),
                         capabilities.STP_BPDU_GUARD | capabilities.STP_AUTO_EDGE)
        self.assertNotIn("port-isolation", names)
        self.assertNotIn("lacp", names)
        self.assertNotIn("dhcp-snooping", names)
        self.assertNotIn("dot1x", names)
        # The VLAN capabilities are there, so the controller offers the access and tagging modes.
        vlan = caps["switch_caps"]["vlan_caps"]
        self.assertTrue(vlan & capabilities.VLAN_ACCESS)
        self.assertTrue(vlan & capabilities.VLAN_TAGGING)

    def test_the_capabilities_do_not_change_between_two_informs(self):
        first = self.backend.capabilities()
        self.backend.tick()
        self.assertEqual(first, self.backend.capabilities())

    def test_igmp_snooping_is_not_claimed(self):
        # The snooping is neither read nor written on this switch: the controller is offered no IGMP settings.
        caps = Backend(self, Sg300()).backend.capabilities()
        self.assertEqual(caps["switch_caps"]["feature_caps"] & capabilities.SW_IGMP_SNOOPING, 0)


# --- the inform is the same at every cycle -------------------------------------------------------------------------

class Stable(unittest.TestCase):
    """The same switch, read again: the inform does not wander."""

    def setUp(self):
        self.switch = Sg300()
        self.b = Backend(self, self.switch)
        self.backend = self.b.backend
        self.backend.tick()     # the first read: the table is empty until the switch has answered

    def test_two_reads_give_the_same_table(self):
        first = self.backend.table()
        second = self.backend.table()
        self.assertEqual(len(first), 10)
        # The fields that do not change between two reads: the link, the counters, the clients.
        for a, b in zip(first, second):
            for key in ("port_idx", "name", "up", "enable", "speed", "full_duplex", "mac_table_count",
                        "rx_bytes", "tx_bytes"):
                self.assertEqual(a.get(key), b.get(key), f"port {a['port_idx']} {key}")

    def test_the_table_survives_several_inform_cycles(self):
        tables = []
        for _ in range(3):
            self.backend.tick()
            tables.append(self.backend.table())
        self.assertEqual(len(tables), 3)
        for row, first in zip(tables[0], tables[0]):
            self.assertEqual(row, first)
        self.assertEqual(tables[0], tables[1])
        self.assertEqual(tables[1], tables[2])

    def test_the_switch_that_stops_answering_keeps_the_last_table(self):
        self.backend.tick()
        self.assertEqual(len(self.backend.table()), 10)
        self.switch.close()      # the switch is gone
        self.backend.tick()
        # The table is still there: the controller keeps seeing the switch's last state, marked stale.
        self.assertEqual(len(self.backend.table()), 10)


# --- a restart -----------------------------------------------------------------------------------------------------

class Restart(unittest.TestCase):
    """The state that has to survive: what the agent applied, and what the switch runs."""

    def test_the_applied_record_survives_a_restart(self):
        switch = Sg300()
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = ("switch.port.3.name=SBC New\n"
                        "switch.port.3.pvid=1\n"
                        "switch.port.3.opmode=switch\n")
        backend._reconcile()
        # The record of what the agent applied is in the state directory.
        self.assertTrue(os.path.exists(backend.applied_file))
        with open(backend.applied_file) as fh:
            record = json.load(fh)
        self.assertEqual(record["ports"]["3"]["name"], "SBC New")

        # A new backend over the same state directory: what an agent restart looks like.
        again = b.restart(SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        with open(again.applied_file) as fh:
            after = json.load(fh)
        self.assertEqual(after, record)
        # The restarted agent knows what the switch runs, so the drift check compares against it.
        applied = again._applied_config()
        self.assertEqual(applied.ports[3].name, "SBC New")

    def test_the_switchs_own_config_is_still_there_after_a_restart(self):
        # The switch is the source of truth: it runs what the agent applied, and it says so again.
        switch = Sg300()
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = ("switch.port.3.name=SBC New\n"
                        "switch.port.3.pvid=1\n"
                        "switch.port.3.opmode=switch\n")
        backend._reconcile()
        self.assertIn('description "SBC New"', switch.running)
        again = b.restart(SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        live = again.read_config()
        self.assertEqual(live.ports[3].name, "SBC New")

    def test_a_restart_with_a_different_switch_sees_a_drift(self):
        # Somebody changed the switch by hand while the agent was down: the drift check says so.
        switch = Sg300()
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = ("switch.port.3.name=SBC New\n"
                        "switch.port.3.pvid=1\n"
                        "switch.port.3.opmode=switch\n")
        backend._reconcile()
        switch.running = switch.running.replace('description "SBC New"', 'description "By Hand"')
        again = b.restart(SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        live = again.read_config()
        drift = again._drift(live)
        self.assertTrue(any(d.where == "port 3" and d.field == "name" for d in drift), drift)


# --- the config the controller sends --------------------------------------------------------------------------------

class Push(unittest.TestCase):
    """A config the controller sends, through the project's own comparison, push and read-back."""

    def setUp(self):
        self.switch = Sg300()
        self.b = Backend(self, self.switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        self.backend = self.b.backend

    def config(self):
        return ("switch.port.3.name=SBC New\n"
                "switch.port.3.pvid=1\n"
                "switch.port.3.opmode=switch\n")

    def _state_dir(self):
        """The agent's state directory and file: the state is written there.

        STATE_FILE is a module constant built from STATE_DIR when the module is imported, so patching
        STATE_DIR alone is not enough: the file name has to be patched with it.
        """
        return mock.patch.multiple(dragoman, STATE_DIR=self.b.dir.name,
                                   STATE_FILE=os.path.join(self.b.dir.name, "state.json"))

    def test_the_config_reaches_the_switch_and_comes_back(self):
        self.backend._cfg = self.config()
        self.backend._reconcile()
        # The switch runs it.
        self.assertIn('description "SBC New"', self.switch.running)
        # The agent read it back over a new connection and says so.
        live = self.backend.read_config()
        self.assertEqual(live.ports[3].name, "SBC New")
        # The startup config was written, so the change survives a reload of the switch.
        self.assertTrue(self.switch.saved)

    def test_the_controller_is_told_the_config_was_applied(self):
        # The agent reports the cfgversion only after the switch took it.
        state = dict(STATE)
        with self._state_dir():
            dragoman.handle({"_type": "setparam", "cfgversion": "v2", "system_cfg": self.config(),
                             "mgmt_cfg": "cfgversion=v2\n"}, state, self.backend)
        self.assertEqual(state["cfgversion"], "v2")
        msg = dragoman.payload(state, self.backend, "192.0.2.10")
        self.assertEqual(msg["cfgversion"], "v2")
        self.assertNotIn("commit_errors", msg)

    def test_the_controllers_per_port_settings_reach_the_switch(self):
        # The controller's own settings: the storm control (in kbit/s: the switch has one rate for the port) and the
        # PoE mode. The port isolation is not claimed, so it is not sent.
        self.backend._cfg = (self.config() +
                             "switch.port.3.stormctrl.status=enabled\n"
                             "switch.port.3.stormctrl.type=rate\n"
                             "switch.port.3.stormctrl.bcast=100\n"
                             "switch.port.3.isolation=enabled\n"
                             "switch.port.3.poe=shutdown\n")
        self.backend._reconcile()
        sent = " ".join(self.switch.typed)
        self.assertIn("storm-control broadcast enable", sent)
        self.assertIn("storm-control broadcast level kbps 68", sent)
        self.assertNotIn("switchport protected-port", sent)
        self.assertIn("power inline never", sent)

    def ask(self, extra):
        """The controller's config with the port-3 keys `extra`, taken through a push."""
        self.backend._cfg = self.config() + extra
        self.backend._reconcile()

    def test_a_forced_speed_is_pushed_and_read_back(self):
        self.ask("switch.port.3.autoneg=disabled\nswitch.port.3.speed=100\nswitch.port.3.duplex=full\n")
        sent = " ".join(self.switch.typed)
        self.assertIn("no negotiation speed 100 duplex full", sent)
        self.assertTrue(self.switch.saved)
        live = self.backend.read_config()
        self.assertEqual(live.ports[3].speed, (100, True))
        self.assertEqual(live.ports[4].speed, None)
        # The second time there is nothing to send.
        before = len(self.switch.typed)
        self.backend._reconcile()
        self.assertFalse([c for c in self.switch.typed[before:] if c in ("speed 100", "no negotiation")])

    def test_a_forced_speed_the_switch_refuses_stops_the_push(self):
        self.switch.refuse = {"speed 100": "% Invalid input detected at '^' marker."}
        self.ask("switch.port.3.autoneg=disabled\nswitch.port.3.speed=100\nswitch.port.3.duplex=full\n")
        self.assertFalse(self.switch.saved)
        self.assertNotIn("no negotiation", self.switch.running)

    def test_the_storm_control_is_pushed_and_read_back(self):
        self.ask("switch.port.3.stormctrl.status=enabled\nswitch.port.3.stormctrl.type=level\n"
                 "switch.port.3.stormctrl.bcast=5\nswitch.port.3.stormctrl.mcast=5\n")
        self.assertTrue(self.switch.saved)
        self.assertIn("storm-control broadcast level kbps 50000", self.switch.running)
        live = self.backend.read_config()
        self.assertEqual(live.ports[3].storm, frozenset({"broadcast rate 74404", "multicast rate 74404"}))
        self.assertEqual(live.ports[4].storm, frozenset())

    def test_a_storm_control_that_is_taken_off(self):
        self.ask("switch.port.3.stormctrl.status=enabled\nswitch.port.3.stormctrl.type=level\n"
                 "switch.port.3.stormctrl.bcast=5\n")
        self.assertTrue(self.backend.read_config().ports[3].storm)
        self.ask("switch.port.3.stormctrl.status=disabled\n")
        self.assertEqual(self.backend.read_config().ports[3].storm, frozenset())
        self.assertNotIn("storm-control broadcast", self.switch.running)

    def test_the_edge_port_and_the_bpdu_guard_are_pushed_and_read_back(self):
        self.ask("switch.port.3.stp.edge=enabled\nswitch.port.3.stp.bpdu_guard=enabled\n")
        self.assertTrue(self.switch.saved)
        live = self.backend.read_config()
        self.assertEqual((live.ports[3].edge, live.ports[3].guard), ("enabled", True))
        self.assertEqual((live.ports[4].edge, live.ports[4].guard), ("auto", False))

    def test_a_setting_the_switch_cannot_be_read_for_is_left_alone(self):
        # A firmware that refuses `show storm-control`: the storm control is neither compared nor written, and the
        # rest of the push goes ahead.
        self.switch.refuse = {"show storm-control": "% Invalid input detected at '^' marker."}
        self.ask("switch.port.3.stormctrl.status=enabled\nswitch.port.3.stormctrl.type=level\n"
                 "switch.port.3.stormctrl.bcast=5\n")
        self.assertFalse([c for c in self.switch.typed if c.startswith(("storm-control", "no storm-control"))])
        self.assertIn('description "SBC New"', self.switch.running)
        self.assertTrue(self.switch.saved)

    def test_the_inform_carries_the_spanning_tree_of_each_port(self):
        rows, _, _, _ = self.backend.read_state()
        by = {r["port_idx"]: r for r in rows}
        self.assertEqual(by[2]["stp_state"], "forwarding")
        self.assertEqual(by[2]["stp_role"], "designated")
        self.assertTrue(by[2]["stp_edge_port"])
        self.assertEqual(by[1]["stp_state"], "disabled")

    def test_a_config_the_switch_refuses_is_not_reported_as_applied(self):
        self.switch.refuse = {'description "SBC New"': "% Invalid input detected at '^' marker."}
        state = dict(STATE)
        with self._state_dir():
            dragoman.handle({"_type": "setparam", "cfgversion": "v2", "system_cfg": self.config(),
                             "mgmt_cfg": "cfgversion=v2\n"}, state, self.backend)
        self.assertEqual(state["cfgversion"], "v1")
        msg = dragoman.payload(state, self.backend, "192.0.2.10")
        self.assertIn("v2", msg["commit_errors"])

    def test_the_round_trip_is_a_no_change_the_second_time(self):
        # The same config twice: the second time there is nothing to send.
        self.backend._cfg = self.config()
        self.backend._reconcile()
        before = len(self.switch.typed)
        self.backend._reconcile()
        self.assertEqual([c for c in self.switch.typed[before:] if c.startswith("interface ")], [])

    def test_the_guard_refuses_a_config_that_would_cut_the_access_point_off(self):
        # The controller wants the access point's port (gi2) on another VLAN: nothing is sent.
        self.backend._cfg = ("switch.port.2.name=AP\n"
                             "switch.port.2.pvid=10\n"
                             "switch.port.2.opmode=switch\n")
        self.backend._reconcile()
        self.assertNotIn("configure terminal", self.switch.typed)

    def test_the_guard_refuses_a_config_that_would_turn_the_access_points_poe_off(self):
        # The end-to-end guard: the controller's own config says the access point's port has no PoE, and
        # the switch's PoE is what powers the access point. The port's PoE mode is one of the settings the
        # shared port shape cannot carry, so it comes from the controller's own config (sg300_ctrl.parse)
        # through _controller_extra. The whole push is refused and nothing is sent.
        self.backend._cfg = ("switch.port.2.name=AP A\n"
                             "switch.port.2.pvid=1\n"
                             "switch.port.2.opmode=switch\n"
                             "switch.port.2.poe=shutdown\n")
        self.backend._reconcile()
        # Nothing was sent: the refusal stops the push whole.
        self.assertNotIn("configure terminal", self.switch.typed)
        self.assertNotIn("power inline never", self.switch.typed)
        # The switch still powers the access point.
        self.assertNotIn("power inline never", self.switch.running)

    def test_the_guard_refuses_a_config_that_would_cut_the_uplink_off(self):
        # The uplink's port (gi7) keeps its untagged VLAN: the management path runs over it. The uplink is
        # the port the operator names (SG300_GUARD_PORTS); the switch's own LLDP names only the access
        # point, so the uplink comes from the setting.
        switch = Sg300()
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5",
                    SG300_GUARD_PORTS="7")
        backend = b.backend
        backend._cfg = ("switch.port.7.name=Uplink to SW3750 Gi1/0/23\n"
                        "switch.port.7.pvid=10\n"
                        "switch.port.7.opmode=switch\n")
        backend._reconcile()
        self.assertNotIn("configure terminal", switch.typed)

    def test_the_guard_refuses_a_config_that_would_delete_the_management_vlan(self):
        # The VLAN the switch's own address is on (VLAN 1) is never deleted: the controller's config names
        # VLANs 20, 30 and 40 but not VLAN 1, so the plan would delete the VLAN the agent talks on.
        switch = Sg300()
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = ("switch.port.3.name=SBC New\n"
                        "switch.port.3.pvid=1\n"
                        "switch.port.3.opmode=switch\n"
                        "switch.vlan.20.id=20\n"
                        "switch.vlan.20.mode=tagged\n"
                        "switch.vlan.30.id=30\n"
                        "switch.vlan.30.mode=tagged\n"
                        "switch.vlan.40.id=40\n"
                        "switch.vlan.40.mode=tagged\n")
        backend._reconcile()
        self.assertNotIn("configure terminal", switch.typed)

    def test_the_watchdog_is_cancelled_after_a_good_push(self):
        # The watchdog is the switch's own `reload in <minutes>`: it reloads the switch if nothing takes it
        # off. A push that worked and was saved must take it off, or the switch reloads itself minutes
        # later - with the new config, but for no reason, and the agent is watching it happen.
        switch = Sg300()
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = self.config()
        backend._reconcile()
        # The watchdog was armed and then taken off again: the switch is left with no pending reload.
        self.assertIn("reload in 5", switch.typed)
        self.assertIn("reload cancel", switch.typed)
        self.assertEqual(switch.reloads, [])
        # The push was good, so the startup config was written and the change survives a reload.
        self.assertTrue(switch.saved)

    def test_the_watchdog_is_cancelled_after_a_push_that_failed(self):
        # The watchdog is taken off on the failure paths too: a push that was undone must not leave the
        # switch with a pending reload.
        switch = Sg300(broken=True)
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = self.config()
        backend._reconcile()
        self.assertIn("reload in 5", switch.typed)
        self.assertIn("reload cancel", switch.typed)
        self.assertEqual(switch.reloads, [])

    def test_a_watchdog_the_switch_refuses_is_not_cancelled(self):
        # The switch refused the watchdog, so there is nothing to cancel: the agent does not send a
        # `reload cancel` to a switch that never had a reload scheduled.
        switch = Sg300(refuse={"reload in 5": "% Invalid input detected at '^' marker."})
        b = Backend(self, switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        backend = b.backend
        backend._cfg = self.config()
        backend._reconcile()
        self.assertNotIn("reload cancel", switch.typed)
        self.assertEqual(switch.reloads, [])


# --- the controller's own commands -----------------------------------------------------------------------------------

class Commands(unittest.TestCase):
    """The one-off messages the controller sends to the device."""

    def setUp(self):
        self.switch = Sg300()
        self.b = Backend(self, self.switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        self.backend = self.b.backend
        self.backend.tick()     # the first read: the table is empty until the switch has answered

    def test_the_counters_are_zeroed(self):
        self.backend.clear_counters(3)
        self.assertIn("clear counters gigabitethernet 3", self.switch.typed)

    def test_every_counter_is_zeroed(self):
        self.backend.clear_counters(None)
        self.assertIn("clear counters", self.switch.typed)

    def test_a_port_that_is_not_mapped_is_refused(self):
        self.backend.clear_counters(99)
        self.assertNotIn("clear counters gigabitethernet 99", self.switch.typed)

    def test_the_restart_does_not_reload_the_switch_without_the_flag(self):
        self.assertFalse(self.backend.reboot({"reboot_type": "soft"}))
        self.assertNotIn("reload", self.switch.typed)

    def test_the_restart_reloads_the_switch_with_the_flag(self):
        switch = Sg300()
        b = Backend(self, switch, SG300_ALLOW_RELOAD="1")
        self.assertTrue(b.backend.reboot({"reboot_type": "soft"}))
        self.assertIn("reload", switch.typed)

    def test_the_switch_is_cut_off_when_its_uplink_is_down(self):
        # The switch is managed in band: with the uplink down the agent cannot reach it either.
        switch = Sg300()
        b = Backend(self, switch, SG300_UPLINK="7")
        backend = b.backend
        backend.tick()
        self.assertIsNone(backend.cut_off())
        # The uplink port goes down: the switch is cut off from the controller.
        backend._rows = [dict(r, up=(r["port_idx"] != 7)) for r in backend.table()]
        self.assertIn("uplink port 7", backend.cut_off())


class OneSession(unittest.TestCase):
    """A read opens one login, not one per port: the switch is slow to log in to (about 3 s between two)."""

    def test_a_read_after_the_first_is_one_session(self):
        switch = Sg300()
        b = Backend(self, switch).backend
        b.read_state()                       # SG300_PORTS=auto: the first read has to learn the ports
        first = switch.sessions
        self.assertLessEqual(first, 2)
        b.read_state()
        self.assertEqual(switch.sessions - first, 1)

    def test_with_the_ports_named_even_the_first_read_is_one_session(self):
        switch = Sg300()
        b = Backend(self, switch, SG300_PORTS="1-10").backend
        b.read_state()
        self.assertEqual(switch.sessions, 1)

    def test_the_error_counters_of_every_port_are_still_asked_for(self):
        switch = Sg300()
        b = Backend(self, switch, SG300_PORTS="1-10").backend
        b.read_state()
        asked = [c for c in switch.typed if c.startswith("show interfaces counters gigabitethernet")]
        self.assertEqual(asked, [f"show interfaces counters gigabitethernet {n}" for n in range(1, 11)])


class PoE(unittest.TestCase):
    """What the controller adds up of the ports' PoE is what the switch draws, not a multiple of it."""

    def test_the_ports_power_adds_up_to_the_switchs_own_figure(self):
        b = Backend(self, Sg300()).backend
        b.tick()
        status = b.poe_status()
        powered = {n: s for n, s in status.items() if s.get("powered")}
        self.assertTrue(powered)
        # The recorded switch draws 4 W, and one port (gi2, the access point) is on.
        self.assertEqual(round(sum(float(s["poe_power"]) for s in powered.values()), 2), 4.0)

    def test_two_powered_ports_share_the_figure(self):
        b = Backend(self, Sg300()).backend
        b.tick()
        b._poe[3]["powered"] = True
        status = b.poe_status()
        self.assertEqual([status[n]["poe_power"] for n in (2, 3)], ["2.00", "2.00"])
        self.assertNotIn("poe_power", status[1])

    def test_the_total_in_the_inform_is_the_switchs_own(self):
        b = Backend(self, Sg300()).backend
        b.tick()
        msg = dragoman.payload(dict(STATE), b, "192.0.2.10")
        self.assertEqual(msg["poe_power_used"], "4.00")


if __name__ == "__main__":
    unittest.main()
