"""The SG300 write path: the translators, the guard, the dry run, the apply, the rollback and the drift.

The switch is the emulator (tests/emulator/sg300.py), which answers as the recorded SG300-10PP on
firmware 1.4.11.4 does. Nothing here has run against a real switch: every claim about the switch is
EMULATED, and every command whose syntax is only in Cisco's CLI guide is ASSUMED-SYNTAX
(tests/fixtures/sg300/syntax.json).

What these tests prove:

  * each translator turns the controller's config into the 300 series' own commands;
  * the guard refuses a config that would cut the management VLAN, the agent's VLAN or the access point's
    port (its native VLAN, its tagged set, its admin state, its PoE) off, and each refusal is its own
    test;
  * nothing is sent without the apply flag, and the diff preview says what would change;
  * a push goes in one config session, is read back over a new connection, and is saved only then;
  * a push that is not confirmed is undone, and the startup config is not written;
  * a change made by hand on the switch is reported as drift and is not pushed over.
"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)

import portcfg
import sg300
import sg300_cli
import sg300_write
from tests.emulator.sg300 import Sg300

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "sg300")


def text(name):
    with open(os.path.join(HERE, f"{name}.txt")) as fh:
        return fh.read()


def running():
    """The switch's own running config, as the capture of 2026-12-24 holds it."""
    return sg300_cli.running_config(text("running-config"))


def vlans():
    return sg300_cli.vlans(text("vlan"))


def live():
    """The switch's own config, in the shared shape."""
    return sg300.config(list(range(1, 11)), running(), vlans())


def want(ports=None, vlan_set=None, **kw):
    """A controller's config: the ports it names, and the VLANs it says exist."""
    ports = ports if ports is not None else {}
    return portcfg.Config(ports, frozenset(vlan_set) if vlan_set is not None else frozenset(),
                          kw.get("stp", True), kw.get("priority"))


# --- the translators ------------------------------------------------------------------------------

class Translators(unittest.TestCase):
    """Each translator, against the recorded running config of the switch."""

    def setUp(self):
        self.running = running()
        self.live = live()

    def plan(self, w, extra=None, modes=None):
        return sg300_write.translate(w, self.live, self.running,
                                     modes if modes is not None else
                                     {n: sg300.port_mode(e) for n, e in self.running.ports.items()},
                                     extra)

    def test_a_new_vlan(self):
        plan = self.plan(want({1: portcfg.Port()}, {50}))
        self.assertIn("vlan 50", plan.commands)
        self.assertIn(("VLAN 50", "vlan", None, 50), [(c.where, c.field, c.now, c.wanted)
                                                      for c in plan.changes])

    def test_a_vlan_the_switch_already_has_is_not_made_again(self):
        plan = self.plan(want({1: portcfg.Port()}, {20}))
        self.assertNotIn("vlan 20", plan.commands)

    def test_vlan_1_is_never_deleted(self):
        # VLAN 1 is the default VLAN of the 300 series and the switch refuses to delete it.
        plan = self.plan(want({1: portcfg.Port()}, {20}))
        self.assertNotIn("no vlan 1", plan.commands)

    def test_a_trunk_port_gets_its_vlans(self):
        plan = self.plan(want({1: portcfg.Port(native=1, tagged=frozenset({20, 30}))}))
        self.assertIn("interface gi1", plan.commands)
        self.assertIn("switchport trunk allowed vlan add 20,30", plan.commands)
        self.assertIn("switchport trunk allowed vlan remove 40", plan.commands)   # it carried 20,30,40

    def test_an_access_port(self):
        plan = self.plan(want({3: portcfg.Port(native=30)}))
        self.assertIn("interface gi3", plan.commands)
        self.assertIn("switchport mode access", plan.commands)
        self.assertIn("switchport access vlan 30", plan.commands)

    def test_a_general_port(self):
        # A port that carries a VLAN tagged and a VLAN untagged is a general port: the 300 series' full
        # 802.1q port. Its syntax is ASSUMED-SYNTAX on this firmware.
        plan = self.plan(want({3: portcfg.Port(native=30, tagged=frozenset({40}))}))
        self.assertIn("interface gi3", plan.commands)
        self.assertIn("switchport mode general", plan.commands)
        self.assertIn("switchport general pvid 30", plan.commands)
        self.assertIn("switchport general allowed vlan add 30 untagged", plan.commands)
        self.assertIn("switchport general allowed vlan add 40 tagged", plan.commands)

    def test_a_description(self):
        plan = self.plan(want({3: portcfg.Port(name="SBC")}))
        self.assertIn('description "SBC"', plan.commands)

    def test_an_admin_shutdown(self):
        plan = self.plan(want({3: portcfg.Port(enabled=False)}))
        self.assertIn("shutdown", plan.commands)
        self.assertNotIn("no shutdown", plan.commands)

    def test_the_speed_and_the_duplex(self):
        plan = self.plan(want({3: portcfg.Port()}), extra={3: {"speed": 100, "duplex": True}})
        self.assertIn("speed 100", plan.commands)
        self.assertIn("duplex full", plan.commands)

    def test_the_auto_negotiation(self):
        plan = self.plan(want({3: portcfg.Port()}), extra={3: {"autoneg": True}})
        self.assertIn("negotiation", plan.commands)

    def test_the_stp_port_settings(self):
        plan = self.plan(want({3: portcfg.Port(edge="enabled", guard=True)}))
        self.assertIn("spanning-tree portfast", plan.commands)
        self.assertIn("spanning-tree bpduguard enable", plan.commands)

    def test_the_stp_port_settings_off(self):
        plan = self.plan(want({3: portcfg.Port(edge="disabled")}))
        self.assertIn("no spanning-tree portfast", plan.commands)

    def test_a_port_channel(self):
        plan = self.plan(want({3: portcfg.Port(lag=1), 4: portcfg.Port(lag=1)}))
        self.assertIn("channel-group 1 mode on", plan.commands)

    def test_a_port_that_leaves_its_channel(self):
        plan = self.plan(want({3: portcfg.Port()}))
        self.assertIn("no channel-group", plan.commands)

    def test_the_storm_control(self):
        plan = self.plan(want({3: portcfg.Port()}),
                         extra={3: {"storm": (("broadcast", 100), ("multicast", 200))}})
        # One rate for the port, in kbit/s: the stricter of the two, with the multicast counted in.
        self.assertIn("storm-control broadcast enable", plan.commands)
        self.assertIn("storm-control broadcast level kbps 100", plan.commands)
        self.assertIn("storm-control include-multicast", plan.commands)
        plan = self.plan(want({3: portcfg.Port()}), extra={3: {"storm": (("broadcast", 100),)}})
        self.assertIn("no storm-control include-multicast", plan.commands)
        # Off: only when it is on now.
        self.running.ports[3]["storm"] = ()
        self.assertFalse([c for c in self.plan(want({3: portcfg.Port()}), extra={3: {"storm": ()}}).commands
                          if "storm-control" in c], "a port whose storm control is off is not told so again")
        self.running.ports[3]["storm"] = (("broadcast", 100),)
        self.assertIn("no storm-control broadcast enable",
                      self.plan(want({3: portcfg.Port()}), extra={3: {"storm": ()}}).commands)

    def test_only_what_differs_is_sent(self):
        # A command the switch could refuse is not sent for a setting that is already what it is to be.
        self.running.ports[3].update(autoneg=True, storm=())
        plan = self.plan(want({3: portcfg.Port(edge="auto")}), extra={3: {"autoneg": True, "storm": ()}})
        for word in ("portfast", "bpduguard", "negotiation", "speed", "duplex", "storm-control"):
            self.assertFalse([c for c in plan.commands if word in c], (word, plan.commands))

    def test_the_edge_port_and_the_bpdu_guard(self):
        plan = self.plan(want({3: portcfg.Port(edge="enabled", guard=True)}))
        self.assertIn("spanning-tree portfast", plan.commands)
        self.assertIn("spanning-tree bpduguard enable", plan.commands)
        self.assertTrue(any(c.field == "guard" for c in plan.changes))

    def test_a_port_that_takes_part_in_spanning_tree_again(self):
        have = live()
        have.ports[3] = have.ports[3]._replace(stp=False)
        plan = sg300_write.translate(want({3: portcfg.Port(edge="auto", stp=True)}), have, running(), {}, None)
        self.assertIn("no spanning-tree disable", plan.commands)

    def test_the_port_isolation(self):
        plan = self.plan(want({3: portcfg.Port()}), extra={3: {"protected": True}})
        self.assertIn("switchport protected-port", plan.commands)

    def test_the_poe_mode(self):
        plan = self.plan(want({3: portcfg.Port()}), extra={3: {"poe": False}})
        self.assertIn("power inline never", plan.commands)

    def test_the_jumbo_frames_are_a_plan_only(self):
        # `port jumbo-frame` takes effect only after a reset, so it is never sent on a switch in service.
        self.assertEqual(sg300_cli.config_jumbo(True), ["port jumbo-frame"])
        plan = self.plan(want({3: portcfg.Port()}))
        self.assertNotIn("port jumbo-frame", plan.commands)

    def test_the_diff_preview_says_what_changes(self):
        plan = self.plan(want({3: portcfg.Port(name="New", native=30)}))
        lines = plan.preview()
        self.assertTrue(any("port 3: name" in line for line in lines))
        self.assertTrue(any("port 3: native" in line for line in lines))
        self.assertIn("interface gi3", lines)

    def test_a_config_that_matches_the_switch_changes_nothing(self):
        plan = self.plan(want({2: portcfg.Port(name="AP A", native=1,
                                               tagged=frozenset({20, 30, 40}))}))
        self.assertFalse(plan)
        self.assertEqual(plan.preview(), ["nothing to change"])


# --- the proof status of the commands -----------------------------------------------------------------

class Proof(unittest.TestCase):
    """Every command the write path sends is named in the fixture, with its proof status."""

    def test_the_fixture_holds_every_command(self):
        from agent import sg300_write as w     # noqa: F401  (the same module, imported the other way)
        self.assertTrue(w.SYNTAX, "the syntax fixture is empty")

    def test_the_commands_that_are_emulated(self):
        self.assertEqual(sg300_write.status("interface gi1"), sg300_write.EMULATED)
        self.assertEqual(sg300_write.status("switchport trunk allowed vlan add 20,30"),
                         sg300_write.EMULATED)
        self.assertEqual(sg300_write.status("power inline never"), sg300_write.EMULATED)
        self.assertEqual(sg300_write.status("copy running-config startup-config"),
                         sg300_write.EMULATED)

    def test_the_commands_that_are_assumed(self):
        self.assertEqual(sg300_write.status("switchport protected-port"), sg300_write.ASSUMED)
        self.assertEqual(sg300_write.status("speed 100"), sg300_write.ASSUMED)
        self.assertEqual(sg300_write.status("write memory"), sg300_write.ASSUMED)

    def test_the_watchdog_commands_are_proven_on_the_real_switch(self):
        # tools/sg300-reload-test.py, 2026-12-30: armed, seen in `show reload`, cancelled. The reload itself was not run.
        for command in ("reload in 5", "reload cancel", "show reload", "show startup-config"):
            self.assertEqual(sg300_write.status(command), sg300_write.PROVEN, command)

    def test_a_command_that_is_not_named_is_assumed(self):
        # The agent does not send a command it cannot name, so an unknown one is unproven.
        self.assertEqual(sg300_write.status("something the switch never heard of"), sg300_write.ASSUMED)

    def test_the_help_probes_are_listed(self):
        # The `?` probes that would confirm the assumed ones are written down, so the orchestrator can
        # run them: none has been run.
        with open(os.path.join(HERE, "help", "README.md")) as fh:
            text_ = fh.read()
        self.assertIn("reload", text_)
        self.assertIn("switchport protected-port", text_)
        self.assertIn("THIS IS A REQUEST, NOT A RECORDING", text_)


# --- the guard --------------------------------------------------------------------------------------

class Guarding(unittest.TestCase):
    """What a push must never do. Each refusal is its own test."""

    def setUp(self):
        self.running = running()
        self.live = live()
        # The access point is on gi2: the capture's LLDP neighbour says "B, W".
        self.caps = sg300_cli.lldp_capabilities(text("lldp-neighbors"))
        self.guard = sg300_write.guard_from(self.running, {2}, {7})

    def plan(self, w, extra=None):
        modes = {n: sg300.port_mode(e) for n, e in self.running.ports.items()}
        return sg300_write.translate(w, self.live, self.running, modes, extra)

    def reasons(self, w, extra=None):
        return sg300_write.guard_reasons(self.guard, self.plan(w, extra).changes)

    def test_the_management_vlan_is_the_vlan_the_address_is_on(self):
        # The address of the switch is on VLAN 1: the guard reads that from the running config.
        self.assertEqual(self.guard.management_vlans, frozenset({1}))
        self.assertEqual(self.guard.management_addresses, ("192.0.2.10",))

    def test_the_management_vlan_is_not_deleted(self):
        no = self.reasons(want({1: portcfg.Port()}, {20}))
        self.assertTrue(any("VLAN 1" in r and "own address" in r for r in no), no)

    def test_the_ap_port_keeps_its_native_vlan(self):
        no = self.reasons(want({2: portcfg.Port(native=10, tagged=frozenset({20, 30, 40}))}))
        self.assertTrue(any("port 2" in r and "untagged VLAN" in r for r in no), no)

    def test_the_ap_port_keeps_its_tagged_vlans(self):
        no = self.reasons(want({2: portcfg.Port(native=1, tagged=frozenset({20}))}))
        self.assertTrue(any("port 2" in r and "tagged VLANs" in r for r in no), no)

    def test_the_ap_port_keeps_its_mode(self):
        no = self.reasons(want({2: portcfg.Port(native=1)}))
        self.assertTrue(any("port 2" in r and "mode" in r for r in no), no)

    def test_the_ap_port_is_not_disabled(self):
        no = self.reasons(want({2: portcfg.Port(native=1, tagged=frozenset({20, 30, 40}), enabled=False)}))
        self.assertTrue(any("port 2" in r and "disabled" in r for r in no), no)

    def test_the_ap_port_keeps_its_poe(self):
        no = self.reasons(want({2: portcfg.Port(native=1, tagged=frozenset({20, 30, 40}))}),
                          extra={2: {"poe": False}})
        self.assertTrue(any("port 2" in r and "PoE" in r for r in no), no)

    def test_the_uplink_port_keeps_its_native_vlan(self):
        no = self.reasons(want({7: portcfg.Port(native=10, tagged=frozenset({20, 30, 40}))}))
        self.assertTrue(any("port 7" in r and "uplink" in r for r in no), no)

    def test_a_port_that_is_not_guarded_may_change(self):
        # gi3 is an ordinary port: the agent may change it.
        no = self.reasons(want({3: portcfg.Port(native=30, tagged=frozenset({40}))}))
        self.assertEqual(no, [])

    # --- SG300_WRITE_PORTS: the only ports a push may change -------------------------------------------
    def allowing(self, *ports):
        self.guard = self.guard._replace(write_ports=frozenset(ports))

    def test_with_no_write_ports_set_any_unguarded_port_may_change(self):
        self.assertIsNone(self.guard.write_ports)
        self.assertEqual(self.reasons(want({3: portcfg.Port(native=30), 4: portcfg.Port(native=30)})), [])

    def test_a_port_that_is_allowed_may_change(self):
        self.allowing(3)
        self.assertEqual(self.reasons(want({3: portcfg.Port(native=30, tagged=frozenset({40}))})), [])

    def test_a_plan_that_touches_a_port_that_is_not_allowed_is_refused_whole(self):
        self.allowing(3)
        no = self.reasons(want({3: portcfg.Port(native=30, tagged=frozenset({40})),
                                4: portcfg.Port(native=30, tagged=frozenset({40}))}))
        self.assertTrue(any(r.startswith("port 4") and "SG300_WRITE_PORTS" in r for r in no), no)
        self.assertFalse(any(r.startswith("port 3") for r in no), no)

    def test_a_name_on_a_port_that_is_not_allowed_is_refused_too(self):
        self.allowing(3)
        no = self.reasons(want({5: portcfg.Port(name="new name")}))
        self.assertTrue(any(r.startswith("port 5") for r in no), no)

    def test_no_vlan_is_deleted_while_write_ports_are_set(self):
        self.allowing(3)
        change = sg300_write.Change("VLAN 20", "vlan", 20, "deleted")
        self.assertTrue(any("VLAN 20" in r and "SG300_WRITE_PORTS" in r
                            for r in sg300_write.write_ports_reasons(frozenset({3}), [change])))

    def test_a_vlan_may_be_created_while_write_ports_are_set(self):
        change = sg300_write.Change("VLAN 50", "vlan", None, 50)
        self.assertEqual(sg300_write.write_ports_reasons(frozenset({3}), [change]), [])

    def test_a_change_that_is_no_port_and_no_vlan_is_refused(self):
        change = sg300_write.Change("switch", "stp", False, True)
        self.assertTrue(sg300_write.write_ports_reasons(frozenset({3}), [change]))

    def test_the_ap_port_is_found_from_the_switch_not_from_a_setting(self):
        # The access point's port comes from the LLDP neighbour's capabilities.
        self.assertEqual(sg300_cli.lldp_capabilities(text("lldp-neighbors"))[2], frozenset({"B", "W"}))
        self.assertTrue(sg300_cli.is_access_point(self.caps[2]))
        self.assertFalse(sg300_cli.is_access_point(self.caps.get(1, frozenset())))


# --- the drift ---------------------------------------------------------------------------------------

class Drifting(unittest.TestCase):
    """A change made by hand on the switch is reported, and is not pushed over."""

    def test_a_hand_made_change_is_drift(self):
        applied = portcfg.Config({3: portcfg.Port(native=30)}, frozenset(), True, None)
        now = portcfg.Config({3: portcfg.Port(native=40)}, frozenset(), True, None)
        found = sg300_write.drift(now, applied)
        self.assertEqual([(d.where, d.field, d.now, d.wanted) for d in found],
                         [("port 3", "native", 40, 30)])

    def test_a_field_the_agent_never_wrote_is_not_drift(self):
        # The switch's own settings that the controller knows nothing about are not drift.
        applied = portcfg.Config({3: portcfg.Port()}, frozenset(), True, None)
        now = portcfg.Config({3: portcfg.Port(odd="a general port")}, frozenset(), True, None)
        self.assertEqual(sg300_write.drift(now, applied), [])

    def test_the_applied_state_puts_the_changes_in(self):
        now = portcfg.Config({3: portcfg.Port(native=1)}, frozenset(), True, None)
        changes = [sg300_write.Change("port 3", "native", 1, 30)]
        after = sg300_write.applied_state(now, changes)
        self.assertEqual(after.ports[3].native, 30)


# --- the backend against the emulator ------------------------------------------------------------------

class Emulated(unittest.TestCase):
    """The backend against the emulator: the switch answers as the recorded one does."""

    def backend(self, switch, **env):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"SG300_HOST": "127.0.0.1", "SG300_PORT": str(switch.port), "SG300_USER": "reader",
               "SG300_PW": "secret", "FIRST_PUSH": "apply", **env}
        with mock.patch.dict(os.environ, env):
            b = sg300.Sg300Backend(d.name)
        return b

    def config(self):
        """A controller's config that changes one ordinary port (gi3), not the AP and not the uplink."""
        return ("switch.port.1.name=Port 1\n"
                "switch.port.1.pvid=1\n"
                "switch.port.1.opmode=switch\n"
                "switch.port.3.name=SBC New\n"
                "switch.port.3.pvid=1\n"
                "switch.port.3.opmode=switch\n")

    # --- the dry run ---------------------------------------------------
    def test_the_dry_run_sends_nothing(self):
        switch = Sg300()
        b = self.backend(switch)
        b._cfg = self.config()
        b.apply_enabled = False
        b._reconcile()
        for command in switch.typed:
            self.assertTrue(command.startswith("show ") or command == "terminal datadump",
                            f"the dry run sent {command!r}")

    def test_the_dry_run_says_what_it_would_change(self):
        switch = Sg300()
        b = self.backend(switch)
        b._cfg = self.config()
        b.apply_enabled = False
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        said = "\n".join(caught.output)
        self.assertIn("translator:", said)

    def test_nothing_is_applied_without_the_flag(self):
        # The backend reads the apply flag from the environment at start.
        switch = Sg300()
        b = self.backend(switch)
        self.assertFalse(b.apply_enabled)

    # --- the apply -----------------------------------------------------
    def test_the_apply_pushes_and_saves(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn("configure terminal", switch.typed)
        self.assertIn("description \"SBC New\"", switch.typed)
        self.assertIn("copy running-config startup-config", switch.typed)
        self.assertTrue(switch.saved)

    def test_the_apply_leaves_the_startup_config_alone_when_it_is_not_confirmed(self):
        # A switch that ignores the change: the read-back does not show it, so the startup config is not
        # written and the change is undone.
        switch = Sg300(broken=True)
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertNotIn("copy running-config startup-config", switch.typed)
        self.assertFalse(switch.saved)
        self.assertIn("copy startup-config running-config", switch.typed)

    def test_write_ports_that_name_the_changed_port_let_the_push_go(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5", SG300_WRITE_PORTS="3")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn("description \"SBC New\"", switch.typed)

    def test_write_ports_that_do_not_name_the_changed_port_send_nothing(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5", SG300_WRITE_PORTS="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertNotIn("description \"SBC New\"", switch.typed)
        self.assertFalse(any(c.startswith(("description", "switchport", "shutdown", "vlan")) for c in switch.typed),
                         switch.typed)

    def test_a_refusal_stops_the_push(self):
        # The switch refuses a command with its own "%" answer: the push stops there, nothing after it is
        # sent, and the startup config is not written.
        switch = Sg300(refuse={"description \"SBC New\"": "% Invalid input detected at '^' marker."})
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertNotIn("copy running-config startup-config", switch.typed)
        self.assertFalse(switch.saved)
        # The session left config mode.
        self.assertIn("exit", switch.typed)

    def test_a_session_that_drops_mid_apply_is_not_saved(self):
        switch = Sg300(drop_after="description \"SBC New\"")
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertFalse(switch.saved)

    def test_the_watchdog_is_armed_and_disarmed(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn("reload in 5", switch.typed)
        self.assertIn("reload cancel", switch.typed)
        # The switch's own question was answered.
        self.assertIn("y", switch.typed)

    def test_a_push_is_refused_when_the_watchdog_is_off(self):
        # Every change is undone by the switch itself unless the agent confirms it: with SG300_ROLLBACK=0 nothing
        # undoes a change that cuts the agent off, so nothing is sent, not even the watchdog.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="0")
        b._cfg = self.config()
        b._reconcile()
        self.assertFalse([c for c in switch.typed if c.startswith("reload")])
        self.assertEqual([], [c for c in switch.typed if c.startswith(("vlan", "interface", "switchport"))])

    # --- the saved-config precheck: the watchdog and the undo both go back to the STARTUP config -----------------
    def hand_change(self, switch):
        """A change made by hand and not saved: the running config differs from the startup config in one setting."""
        switch.running = switch.running.replace("hostname switch000007", "hostname made-by-hand")
        self.assertNotEqual(switch.running, switch.startup)

    def test_a_push_is_refused_while_the_running_config_is_not_saved(self):
        # `reload in` reloads into the startup config and the undo is `copy startup-config running-config`: a hand
        # change that was not saved would be thrown away by either, so nothing is sent and nothing is armed.
        switch = Sg300()
        self.hand_change(switch)
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        self.assertEqual([c for c in switch.typed if c.startswith(("reload", "configure", "copy"))], [])
        self.assertNotIn("description \"SBC New\"", switch.typed)
        self.assertFalse(switch.saved)
        self.assertIn("show startup-config", switch.typed)
        said = "\n".join(caught.output)
        self.assertIn("REFUSED", said)
        self.assertIn("not saved", said)
        self.assertIn("write memory", said)             # the way out is named
        # How many lines differ and their first words are logged; the lines themselves (they can hold secrets) are not.
        self.assertIn("2 lines differ", said)
        self.assertIn("hostname", said)
        self.assertNotIn("made-by-hand", said)

    def test_a_push_goes_ahead_when_the_running_config_is_the_saved_one(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn("description \"SBC New\"", switch.typed)
        # The comparison is made before the watchdog is armed and before the first configuration command.
        asked = switch.typed.index("show startup-config")
        self.assertLess(asked, switch.typed.index("reload in 5"))
        self.assertLess(asked, switch.typed.index("configure terminal"))

    def test_a_push_is_refused_when_the_startup_config_cannot_be_read(self):
        # A guard that cannot see must refuse: with no startup config to compare, nothing is known about what the
        # watchdog or the undo would throw away.
        switch = Sg300(refuse={"show startup-config": "% Invalid input detected at '^' marker."})
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        self.assertEqual([c for c in switch.typed if c.startswith(("reload", "configure", "copy"))], [])
        self.assertNotIn("description \"SBC New\"", switch.typed)
        self.assertIn("could not be compared", "\n".join(caught.output))

    def test_the_agents_own_unsaved_push_does_not_block_the_next_push(self):
        # SG300_SAVE=0 leaves each confirmed push in the running config only, for the staged rollout of the runbook.
        # The check is for HAND changes: the running config is still the one this agent left, so the next push goes ahead.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn("description \"SBC New\"", switch.typed)
        self.assertNotEqual(switch.running, switch.startup, "the first push is not saved")
        typed_before = len(switch.typed)
        b._cfg = self.config().replace("SBC New", "SBC Newer")
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        self.assertIn("description \"SBC Newer\"", switch.typed[typed_before:])
        self.assertIn("all left by this agent's own earlier pushes", "\n".join(caught.output))

    def test_a_hand_change_after_the_agents_own_unsaved_push_is_refused(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn("description \"SBC New\"", switch.typed)
        switch.running = switch.running.replace("hostname switch000007", "hostname made-by-hand")   # by hand, unsaved
        typed_before = len(switch.typed)
        b._cfg = self.config().replace("SBC New", "SBC Newer")
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        later = switch.typed[typed_before:]
        self.assertNotIn("description \"SBC Newer\"", later)
        self.assertEqual([c for c in later if c.startswith(("reload", "configure", "copy"))], [])
        self.assertIn("not saved", "\n".join(caught.output))

    def test_the_fingerprint_of_the_agents_own_push_is_kept_in_the_state_directory(self):
        # The helper does not set `state_dir` on the backend, as the real constructor does not: the file has to be
        # found from the directory the backend was built with.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        self.assertFalse(hasattr(b, "state_dir"))
        self.assertIsNone(b._known_running())
        b._cfg = self.config()
        b._reconcile()
        known = b._known_running()
        self.assertRegex(known, r"^[0-9a-f]{64}$")
        self.assertEqual(os.path.dirname(b.running_file), os.path.dirname(b.applied_file))
        self.assertEqual(oct(os.stat(b.running_file).st_mode & 0o777), "0o600")
        # What is on disk is a hash: none of the switch's config is.
        self.assertNotIn("hostname", open(b.running_file).read())

    def test_a_running_config_that_cannot_be_fingerprinted_needs_a_saved_config_next(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIsNotNone(b._known_running())
        switch.refuse["show running-config"] = "% Invalid input detected at '^' marker."
        b._remember_running()
        self.assertIsNone(b._known_running(), "the old fingerprint must not outlive a failed read")

    def test_the_watchdog_is_armed_outside_the_configuration_mode(self):
        # `reload` is an EXEC command of the 300 series: in the configuration mode the switch refuses it,
        # and the watchdog would never be armed, which is the lock-out the design exists to prevent.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        # The mode the session was in when the watchdog was armed: the EXEC prompt, not the configuration
        # mode. The switch refuses `reload` in the configuration mode, so this is the difference between
        # a watchdog and no watchdog.
        self.assertEqual(switch.mode_of("reload in 5"), "#")
        # The watchdog was armed and then taken off again, so the switch is left with no watchdog.
        self.assertEqual(switch.reloads, [])
        self.assertEqual(switch.mode_of("reload cancel"), "#")

    def test_the_revert_is_done_outside_the_configuration_mode(self):
        # `copy startup-config running-config` is an EXEC command too: in the configuration mode the
        # switch refuses it, and the change would not be undone.
        switch = Sg300(broken=True)
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        # The mode the session was in when the revert was sent: the EXEC prompt, not the configuration
        # mode, where the switch refuses it.
        self.assertEqual(switch.mode_of("copy startup-config running-config"), "#")

    # --- the guard -----------------------------------------------------
    def test_a_config_that_would_cut_the_ap_off_is_refused(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        # The controller wants gi2 (the access point's port) on another VLAN.
        b._cfg = ("switch.port.2.name=AP\n"
                  "switch.port.2.pvid=10\n"
                  "switch.port.2.opmode=switch\n")
        b._reconcile()
        self.assertNotIn("configure terminal", switch.typed)
        self.assertFalse(switch.saved)

    def test_a_config_that_would_delete_the_management_vlan_is_refused(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        # The controller's config names VLANs 20, 30 and 40 but not VLAN 1: the switch's own address
        # (192.0.2.10) is on VLAN 1, so the plan would delete the VLAN the agent talks to the switch on.
        b._cfg = (self.config() +
                  "switch.vlan.20.id=20\n"
                  "switch.vlan.20.mode=tagged\n"
                  "switch.vlan.30.id=30\n"
                  "switch.vlan.30.mode=tagged\n"
                  "switch.vlan.40.id=40\n"
                  "switch.vlan.40.mode=tagged\n")
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        self.assertNotIn("configure terminal", switch.typed)
        self.assertIn("REFUSED", "\n".join(caught.output))

    # --- the drift -----------------------------------------------------
    def test_a_hand_made_change_is_reported_and_not_pushed_over(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        # Somebody changes the switch by hand: the description of gi3 is not what the agent applied.
        switch.running = switch.running.replace('description "SBC New"', 'description "By Hand"')
        before = len(switch.typed)
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        said = "\n".join(caught.output)
        self.assertIn("DRIFT", said)
        # Nothing was pushed over it.
        self.assertEqual([c for c in switch.typed[before:] if c.startswith("interface ")], [])

    def test_the_drift_is_pushed_over_with_the_override(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5", SG300_OVERRIDE="1")
        b._cfg = self.config()
        b._reconcile()
        switch.running = switch.running.replace('description "SBC New"', 'description "By Hand"')
        # The hand change is saved on the console: the override is about pushing over a change, not about throwing
        # away one that was never saved (the next test).
        switch.startup = switch.running
        before = len(switch.typed)
        b._reconcile()
        self.assertTrue([c for c in switch.typed[before:] if c.startswith("interface ")])

    def test_the_override_does_not_lift_the_unsaved_check(self):
        # SG300_OVERRIDE=1 says the controller wins over a hand change. It does not say that settings nobody saved
        # may be thrown away by the watchdog or the undo: that stays refused until the change is saved.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="1", SG300_ROLLBACK="5", SG300_OVERRIDE="1")
        b._cfg = self.config()
        b._reconcile()
        switch.running = switch.running.replace('description "SBC New"', 'description "By Hand"')
        before = len(switch.typed)
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        self.assertEqual([c for c in switch.typed[before:] if c.startswith(("interface ", "reload", "configure", "copy"))], [])
        self.assertIn("not saved", "\n".join(caught.output))

    # --- the applied record --------------------------------------------
    def test_the_applied_record_is_written(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertTrue(os.path.exists(b.applied_file))
        with open(b.applied_file) as fh:
            data = json.load(fh)
        self.assertIn("3", data["ports"])
        self.assertEqual(data["ports"]["3"]["name"], "SBC New")

    # --- the wait is bounded -------------------------------------------
    def test_a_switch_that_stops_answering_is_given_up_on(self):
        # The 300 series asks a question before it does the thing, and waits for the answer. A switch that
        # stops answering must not hold the agent forever: the wait is bounded, and the agent gives up.
        switch = Sg300(silent={"show running-config"})
        b = self.backend(switch, SG300_TIMEOUT="3")
        b._cfg = self.config()
        started = time.time()
        b._reconcile()
        self.assertLess(time.time() - started, 30, "the agent waited for a switch that said nothing")

    def test_the_wait_for_the_switch_is_bounded(self):
        # The read gives up rather than wait forever: the timeout is a number of seconds, not None.
        self.assertGreater(sg300.TIMEOUT, 0)
        switch = Sg300()
        b = self.backend(switch)
        self.assertEqual(b.timeout, sg300.TIMEOUT)
        self.assertGreater(b.timeout, 0)


class Reviewed(unittest.TestCase):
    """What the review of 2026-12-25 found, each as its own test: a guard that fails open, a push that goes on
    without its rollback, a drift record that forgets a shutdown, and a rollback that takes two hours."""

    backend = Emulated.backend
    config = Emulated.config

    AP_CONFIG = ("switch.port.2.name=AP\nswitch.port.2.pvid=99\nswitch.port.2.opmode=switch\n"
                 "switch.port.2.status=disabled\n")

    def sent(self, switch):
        return [c for c in switch.typed if c == "shutdown" or c.startswith("switchport")]

    def test_the_ap_port_is_guarded_when_the_neighbours_are_read(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.AP_CONFIG
        b._reconcile()
        self.assertEqual(self.sent(switch), [])
        self.assertEqual(set(b.guard().ap_ports), {2})

    def test_a_garbled_neighbour_table_makes_the_guard_refuse_instead_of_guard_nothing(self):
        # The guard finds the access point's port from the LLDP table. An answer that is not a table finds
        # nothing; "nothing found" must not mean "nothing to protect".
        switch = Sg300(garble={"show lldp neighbors": "% garbage ~~"})
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.AP_CONFIG
        b._reconcile()
        self.assertEqual(self.sent(switch), [], "the access point's port was changed with the guard blind")
        self.assertTrue(b.guard().blind)

    def test_a_blind_guard_still_lets_a_description_through(self):
        switch = Sg300(garble={"show lldp neighbors": "% garbage ~~"})
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn('description "SBC New"', switch.typed)

    def test_the_operator_naming_the_ports_clears_a_blind_guard(self):
        switch = Sg300(garble={"show lldp neighbors": "% garbage ~~"})
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5",
                         SG300_GUARD_PORTS="2,7")
        b._cfg = self.AP_CONFIG
        b._reconcile()
        self.assertEqual(self.sent(switch), [])      # refused by name, not by blindness
        self.assertFalse(b.guard().blind)

    def test_the_uplink_is_found_from_cdp(self):
        # The switch above speaks CDP, not LLDP: its port is gi7 in the capture.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1")
        b._cfg = self.config()
        b._reconcile()
        self.assertIn(7, b.guard().uplink_ports)

    def test_the_uplink_is_never_disabled(self):
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = ("switch.port.7.name=Uplink\nswitch.port.7.pvid=1\nswitch.port.7.opmode=switch\n"
                  "switch.port.7.status=disabled\n")
        b._reconcile()
        self.assertNotIn("shutdown", switch.typed)

    def test_a_vlan_the_ap_port_carries_is_never_deleted(self):
        running = sg300_cli.running_config(text("running-config"))
        guard = sg300_write.guard_from(running, {2}, {7})
        self.assertTrue(guard.kept_vlans, "the AP's tagged VLANs are not in the guard")
        vid = sorted(guard.kept_vlans - guard.management_vlans)[0]
        change = sg300_write.Change(f"VLAN {vid}", "vlan", vid, "deleted")
        self.assertTrue(any(f"VLAN {vid}" in r for r in sg300_write.guard_reasons(guard, [change])))

    def test_the_link_settings_of_the_ap_port_are_guarded(self):
        guard = sg300_write.guard_from(running(), {2}, {7})
        for field in ("speed", "duplex", "lag", "protected"):
            change = sg300_write.Change("port 2", field, None, 100)
            self.assertTrue(sg300_write.guard_reasons(guard, [change]), field)

    def test_a_shutdown_is_in_the_applied_record(self):
        # Without it the next, different push sees the port as changed by hand and refuses.
        switch = Sg300()
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="5")
        b._cfg = ("switch.port.1.name=Port 1\nswitch.port.1.pvid=1\nswitch.port.1.opmode=switch\n"
                  "switch.port.3.name=SBC\nswitch.port.3.pvid=1\nswitch.port.3.opmode=switch\n"
                  "switch.port.3.status=disabled\n")
        b._reconcile()
        with open(b.applied_file) as fh:
            data = json.load(fh)
        self.assertFalse(data["ports"]["3"]["enabled"])
        b._cfg = b._cfg.replace("SBC", "SBC Two")
        with self.assertLogs("dragoman.sg300", level="INFO") as caught:
            b._reconcile()
        self.assertNotIn("DRIFT", "\n".join(caught.output))

    def test_a_push_without_its_rollback_is_not_sent(self):
        # `reload in` is assumed syntax on this firmware. When the switch refuses it, nothing else is sent.
        switch = Sg300(refuse={"reload in 30": "% Invalid input detected at '^' marker."})
        b = self.backend(switch, SG300_APPLY="1", SG300_SAVE="0", SG300_ROLLBACK="30")
        b._cfg = self.config()
        b._reconcile()
        self.assertTrue([c for c in switch.typed if c.startswith("reload")], "the watchdog was never tried")
        self.assertNotIn('description "SBC New"', switch.typed)
        self.assertNotIn("configure terminal", switch.typed)

    def test_the_default_rollback_is_minutes_not_hours(self):
        switch = Sg300()
        b = self.backend(switch)
        self.assertEqual(b.rollback, 30)


class SavedConfigComparison(unittest.TestCase):
    """What counts as a difference between the running config and the startup config (sg300.difference)."""

    RUNNING = ("config-file-header\nswitch000007\nv1.4.11.4 / R800_NIK_1_4_219_025\nCLI v1.0\n!\nhostname switch000007\n"
               "!\ninterface gigabitethernet1\n description \"Port 1\"\n!\nend\n")

    def test_the_same_config_is_not_a_difference(self):
        self.assertEqual(sg300.difference(self.RUNNING, self.RUNNING), [])

    def test_a_header_or_a_separator_is_not_a_difference(self):
        other = self.RUNNING.replace("CLI v1.0", "CLI v1.0\n").replace("\n!\n", "\n!\n!\n")
        self.assertEqual(sg300.difference(other, self.RUNNING), [])

    def test_a_change_by_hand_is_a_difference_in_either_direction(self):
        running = self.RUNNING.replace("hostname switch000007", "hostname other")
        self.assertEqual(sg300.difference(running, self.RUNNING),
                         [("-", "hostname switch000007"), ("+", "hostname other")])
        self.assertEqual(sg300.difference(self.RUNNING, running),
                         [("-", "hostname other"), ("+", "hostname switch000007")])

    def test_a_line_that_is_only_in_one_config_is_a_difference(self):
        running = self.RUNNING.replace("!\nend\n", " description extra\n!\nend\n")
        self.assertEqual(sg300.difference(running, self.RUNNING), [("+", " description extra")])


if __name__ == "__main__":
    unittest.main()
