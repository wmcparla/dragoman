"""Writing with the SG350 backend (agent/sg350.py, agent/sg350_plan.py) to a simulated one that keeps its settings
(tests/sg350_sim.py): what it ends up with counts, not which commands it was sent."""
import copy
import itertools
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cliwrite
import lifecycle
import sg350
import sg350_plan as plan
from tests.sg350_sim import EVERY, PORTS, SG350, port
from tests.test_portcfg import cfg

NETS = [(1, "untagged"), (20, "exclude"), (30, "exclude")]
IN20 = {"pvid": 20, "@1": "exclude", "@2": "untagged"}
CHANGE = {5: {**IN20, "@3": "tagged", "name": "Bob's desk"}, 7: {"status": "disabled"}}
FLAGS = {"stp.edge": "enabled", "stp.bpdu_guard": "enabled", "stp.port_mode": "disabled", "isolation": "enabled"}


def config(ports=None, nets=NETS, stp="enabled", **more):
    """A config in which, unlike UniFi's default, edge ports are off: as on the switch after a factory reset."""
    ports = {i: {"stp.edge": "disabled", **(ports or {}).get(i, {})} for i in range(1, 11)}
    return cfg(ports, nets, **more).replace("switch.stp.status=enabled", f"switch.stp.status={stp}")


class Writing(unittest.TestCase):
    def setUp(self):
        self.sw = SG350()
        self.addCleanup(self.sw.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        for patch in (mock.patch.object(cliwrite, "READ_BACK", (0, 0)), mock.patch.object(cliwrite.clishell, "SSH_TIMEOUT", 5)):
            patch.start()
            self.addCleanup(patch.stop)

    def backend(self, **env):
        env = {"SG350_HOST": "127.0.0.1", "SG350_PORT": str(self.sw.port), "SG350_USER": "reader", "SG350_PW": "secret",
               "SG350_UPLINK": "9", "SG350_APPLY": "1", **env}
        with mock.patch.dict(os.environ, env):
            return sg350.SG350Backend(self.dir)

    def ready(self, **env):
        """A backend past its first push, which matched."""
        b = self.backend(**env)
        self.assertTrue(b.apply(config(nets=NETS[:1])))
        self.assertFalse(b.first.held)
        self.assertEqual(self.sw.typed, [])
        return b

    def refused(self, b, text, why):
        before = len(self.sw.typed)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.apply(text), False)
        self.assertIn(why, "\n".join(logs.output))
        self.assertEqual(self.sw.typed[before:], [])

    def carried(self, name):
        return self.sw._members(self.sw.run["ports"][name])

    def test_a_change_is_made_read_back_and_saved(self):
        b = self.ready()
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.run["ports"]["gi5"], {**port(), "name": "Bob's desk", "mode": "trunk", "native": 20, "allowed": {20, 30}})
        self.assertEqual(self.carried("gi5"), (20, {30}))
        self.assertFalse(self.sw.run["ports"]["gi7"]["on"])
        self.assertEqual((self.sw.run["vlans"], self.sw.saves, self.sw.flash), ({1, 20, 30}, 1, self.sw.run))
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config(CHANGE)))               # nothing left to do, and nothing saved again
        self.assertEqual((len(self.sw.typed), self.sw.saves), (typed, 1))
        self.assertTrue(b.apply(config()))                     # and back
        self.assertEqual(self.carried("gi5"), (1, set()))
        self.assertTrue(self.sw.run["ports"]["gi7"]["on"])

    def test_the_mode_changes_last(self):
        b = self.ready()
        self.assertTrue(b.apply(config({5: {**IN20, "@3": "tagged"}})))
        mine = self.sw.typed[self.sw.typed.index("interface gi5") + 1:]
        self.assertEqual(mine[:mine.index("exit")], ["switchport trunk native vlan 20", "switchport trunk allowed vlan remove 1-19,21-29,31-4094",
                                                     "switchport mode trunk"])

    def test_every_kind_of_port_to_every_other(self):
        kinds = [{}, IN20, {"@2": "tagged"}, {"@2": "tagged", "@3": "tagged"}, {"pvid": 30, "@1": "exclude", "@3": "untagged", "@2": "tagged"},
                 {**IN20, "@3": "tagged"}, {"status": "disabled"}, {"@1": "exclude", "@2": "tagged"}, FLAGS, {"stp.edge": "auto"}]
        carries = [(1, set()), (20, set()), (1, {20}), (1, {20, 30}), (30, {20}), (20, {30}), (1, set()), (None, {20}), (1, set()), (1, set())]
        b, todo, at = self.ready(), set(itertools.permutations(range(len(kinds)), 2)), 0
        while todo:              # one walk over every pair, each step a change
            to = next((z for a, z in sorted(todo) if a == at), None)
            to = min(todo)[0] if to is None else to
            todo.discard((at, to))
            with self.subTest(a=at, z=to):
                self.assertTrue(b.apply(config({5: kinds[to]})))
                self.assertEqual(self.carried("gi5"), carries[to])
                p = self.sw.run["ports"]["gi5"]
                self.assertEqual((p["on"], p["fast"], p["guard"], p["stp"], p["isolated"]),
                                 (to != 6, "yes" if to == 8 else "auto" if to == 9 else "no", to == 8, to != 8, to == 8))
            at = to
        self.assertTrue(all(p == port() for n, p in self.sw.run["ports"].items() if n != "gi5"))

    def test_a_trunk_that_allows_everything_is_narrowed(self):
        self.sw.run["vlans"] |= {20, 30}
        self.sw.run["ports"]["gi3"]["mode"] = "trunk"
        b = self.backend()
        self.assertTrue(b.apply(config({3: {"@2": "tagged", "@3": "tagged"}})))     # the same VLANs: harmless, so not held
        self.assertEqual(self.sw.run["ports"]["gi3"]["allowed"], {1, 20, 30})
        self.assertTrue(b.apply(config({3: {"@2": "tagged"}})))
        self.assertEqual(self.carried("gi3"), (1, {20}))

    def test_spanning_tree_of_the_switch(self):
        b = self.ready()
        self.assertTrue(b.apply(config(priority=4096)))
        self.assertEqual((self.sw.run["priority"], self.sw.run["stp"]), (4096, True))
        self.assertTrue(b.apply(config(stp="disabled")))
        self.assertEqual((self.sw.run["priority"], self.sw.run["stp"]), (4096, False))
        self.assertTrue(b.apply(config(priority=8192)))
        self.assertEqual((self.sw.run["priority"], self.sw.run["stp"]), (8192, True))

    def test_a_dry_run_and_the_read_only_mode_send_nothing(self):
        for env in ({"SG350_APPLY": "0", "FIRST_PUSH": "apply"}, {"SG350_APPLY": "0", "SG350_READ_ONLY": "1"}):
            with self.subTest(env), mock.patch.dict(os.environ, env), self.assertLogs("dragoman", "INFO") as logs:
                b = self.backend(**env)
                self.assertTrue(b.apply(config(CHANGE)))
                b.port_recovery(4)
                b.clear_counters(None)
                self.assertEqual(self.sw.typed, [])
                self.assertEqual("would send switchport mode trunk" in "\n".join(logs.output), "SG350_READ_ONLY" not in env)
                self.assertEqual("vlan-tagging" in b.features, "SG350_READ_ONLY" not in env)

    def test_the_first_config_is_held_when_it_differs(self):
        self.sw.run["vlans"].add(20)
        self.sw.run["ports"]["gi3"]["access"] = 20
        b = self.backend()
        b.seeder = mock.Mock()
        b.seeder.seed.return_value = (["port 3"], [])
        self.assertIs(b.apply(config()), lifecycle.HELD)
        b.port_recovery(4)
        self.assertEqual(self.sw.typed, [])
        self.assertEqual({i: p["native"] for i, p in b.seeder.seed.call_args[0][0].items()}, {3: 20})

    def test_what_is_refused(self):
        b = self.ready()
        off = config({5: {"status": "disabled"}})
        self.refused(b, config({9: {"status": "disabled"}}), "is the uplink and would be disabled")
        self.refused(b, config({9: IN20}), "its untagged VLAN would change")
        self.refused(b, config({9: {"isolation": "enabled"}}), "port isolation, which can cut the agent off")
        self.refused(b, config({9: {"stp.bpdu_guard": "enabled"}}), "BPDU guard, which can cut the agent off")
        self.refused(b, config({9: {"stp.port_mode": "disabled"}}), "would leave spanning tree")
        self.refused(b, config({5: {"@1": "exclude"}}), "would have no VLAN at all")
        self.refused(b, config({1: {"opmode": "aggregate", "lag": "1"}, 2: {"opmode": "aggregate", "lag": "1"}, 3: {"status": "disabled"}}),
                     "link aggregation")
        for release in ("1.4.11.5", "3.1.1.7"):
            self.sw.release = release
            self.refused(b, off, f"runs firmware {release}")
        self.sw.release, self.sw.mode = "2.5.9.54", "Rapid-PVST"
        self.refused(b, off, "one tree for each VLAN")
        self.sw.mode, self.sw.up = "RSTP", {"gi1"}
        self.refused(b, off, "has no link")
        self.refused(self.backend(SG350_PROTECT="5-6", SG350_UPLINK="1"), config({5: {"name": "x"}}), "SG350_PROTECT")

    def test_a_port_in_another_mode_or_a_port_channel_is_left_alone(self):
        for change, why in ((lambda: self.sw.run["ports"]["gi6"].update(mode="general"), "in general mode"),
                            (lambda: self.sw.lag.update(gi6=1, gi7=1), "in port-channel 1")):
            with self.subTest(why):
                b = self.ready()
                change()
                self.refused(b, config({5: {"status": "disabled"}}), why)
                self.sw.run["ports"]["gi6"] = port()
                self.sw.lag.clear()

    def test_the_uplink_keeps_the_vlan_the_switch_has_its_address_in(self):
        b = self.ready()
        self.assertTrue(b.apply(config({9: {"@2": "tagged", "@3": "tagged"}})))
        self.sw.address = 30
        self.refused(b, config({9: {"@2": "tagged"}}), "would lose the tagged VLANs [30], in which the switch has an address")
        self.sw.address = None
        self.refused(b, config({9: {"@3": "tagged"}}), "one of which may be the management VLAN")
        self.sw.address = 1
        self.assertTrue(b.apply(config({9: {"@3": "tagged"}})))
        self.assertEqual(self.carried("gi9"), (1, {30}))

    def test_a_refused_or_ignored_command_is_taken_back(self):
        for how in ("refuse", "ignore"):
            with self.subTest(how):
                b, before = self.ready(), copy.deepcopy(self.sw.run)
                self.sw.strike["switchport mode trunk"] = how
                self.assertIs(b.apply(config(CHANGE)), False)
                self.assertEqual((self.sw.run, self.sw.saves), (before, 0))       # the trunk settings it had too
                self.sw.strike.clear()
                self.refused(b, config(CHANGE), "failed on the switch before")
                self.sw.typed.clear()
                os.remove(os.path.join(self.dir, "sg350-change.json"))

    def test_a_mode_that_does_not_open_stops_the_change(self):
        b = self.ready()
        self.sw.strike["interface gi5"] = "ignore"
        self.assertIs(b.apply(config({5: {"status": "disabled"}})), False)
        self.assertNotIn("shutdown", self.sw.typed)

    def test_a_lockout_ends_with_a_restart_and_the_config_is_not_sent_again(self):
        b, before = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike["switchport mode trunk"] = "drop"
        self.assertIsNone(b.apply(config(CHANGE, NETS)))
        self.assertEqual(self.sw.saves, 0)
        self.sw.strike.clear()
        self.sw.restart()
        b = self.backend()                                       # the agent was restarted too
        self.assertIsNot(b.apply(config(CHANGE)), True)
        self.assertEqual(self.sw.run, before)

    def test_a_cut_session_is_taken_back(self):
        b, before = self.ready(), copy.deepcopy(self.sw.run)
        self.sw.strike["interface gi5"] = "cut"
        self.assertIsNot(b.apply(config(CHANGE)), True)
        self.sw.strike.clear()
        b.apply(config(CHANGE))
        self.assertEqual((self.sw.run, self.sw.saves), (before, 0))

    def test_a_change_cut_off_after_one_that_was_not_saved(self):
        b = self.ready(SG350_SAVE="0")
        nets = [*NETS, (40, "exclude")]
        self.assertTrue(b.apply(config({5: {"pvid": 40, "@1": "exclude", "@4": "untagged"}}, nets)))
        before = copy.deepcopy(self.sw.run)
        self.sw.strike["shutdown"] = "drop"
        self.assertIsNone(b.apply(config({5: {"pvid": 20, "@1": "exclude", "@2": "untagged"}, 6: {"status": "disabled"}}, nets)))
        self.sw.strike.clear()
        self.sw.restart()                                      # which takes VLAN 40 away, as nothing was saved
        b = self.backend(SG350_SAVE="0")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.unsettled(), False)
        self.assertIn(40, self.sw.run["vlans"])
        self.assertEqual(self.sw.run["ports"], before["ports"])
        self.assertIn("lost VLANs [40]", "\n".join(logs.output))
        self.assertIn("vlan 20, vlan 30 changed meanwhile", "\n".join(logs.output))
        self.assertTrue(b.apply(config({7: {"status": "disabled"}}, nets)))

    def test_an_undo_after_a_restart_names_what_else_is_gone(self):
        b = self.ready(SG350_SAVE="0")
        self.assertTrue(b.apply(config({8: {"status": "disabled"}}, NETS)))
        self.sw.strike["shutdown"] = "drop"
        self.assertIsNone(b.apply(config({8: {"status": "disabled"}, 5: {"pvid": 20, "@1": "exclude", "@2": "untagged"}, 6: {"status": "disabled"}}, NETS)))
        self.sw.strike.clear()
        self.sw.restart()
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.backend(SG350_SAVE="0").unsettled(), False)
        said = "\n".join(logs.output)
        self.assertIn("gi8", said[said.index("the change is undone"):])
        self.assertNotIn("runs its settings from before", said)

    def test_saving(self):
        b = self.ready(SG350_SAVE="0")
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertNotIn("write memory", self.sw.typed)
        b = self.backend()
        self.sw.strike["write memory"] = lambda: "Copy: no space on the device\n"
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(config()))
        self.assertIn("did not save them", "\n".join(logs.output))

    def test_drift_is_repaired(self):
        b = self.ready()
        self.assertTrue(b.apply(config(CHANGE)))
        self.sw.run["ports"]["gi5"]["mode"] = "access"
        b._repair_t = 0
        self.assertTrue(b._reconcile(drift=True))
        self.assertEqual(self.carried("gi5"), (20, {30}))

    def test_a_port_the_switch_closed_is_enabled_again(self):
        b = self.ready()
        self.sw.closed["gi4"] = "stp-bpdu-guard"
        b.tick()
        self.assertEqual(b.table()[3]["error_disabled_reason"], 2)
        b.port_recovery(4)
        self.assertEqual(self.sw.closed, {})

    def test_the_login_inside_the_session(self):
        self.sw.asks = True
        b = self.ready()
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.saves, 1)
        logins, b = self.sw.logins, self.backend(SG350_PW="wrong")
        b.tick()
        self.assertEqual((b.table(), self.sw.logins), ([], logins + 1))      # the password is typed once

    def test_no_other_command_may_be_typed(self):
        for command in ("reload", "delete startup-config", "vlan 5\nreload", 'description "a" b', "username x password y", "no ip ssh server",
                        "switchport trunk allowed vlan none", "show running-config\n"):
            with self.subTest(command):
                self.assertIsNone(sg350.Writer.allowed.fullmatch(command))
        self.assertIsNone(sg350.Cli.allowed.fullmatch("configure terminal"))

    def test_the_journal_keeps_every_setting(self):
        state = {plan.SWITCH: plan.Switch(False, 4096), "gi1": plan.State("trunk", 1, None, plan.ALL, name="x", edge="auto"),
                 "gi2": plan.State("access", None, 5, frozenset({5, 7}))}
        self.assertEqual(plan.load(plan.dump(state)), state)

    def test_long_lists_are_split(self):
        odd = set(range(1, 4094, 2))
        self.assertTrue(all(len(x) <= plan.LINE_MAX for x in plan.lists(odd)))
        self.assertEqual(set().union(*(sg350._ids(x) for x in plan.lists(odd))), odd)
        self.assertEqual(plan.lists(EVERY), ["1-4094"])
        self.assertEqual(plan.lists(()), [])

    def test_the_table(self):
        b = self.backend()
        b.tick()
        t = b.table()
        self.assertEqual([r["name"] for r in t], PORTS)
        self.assertEqual((t[0]["up"], t[0]["speed"], t[0]["stp_state"], t[0]["mac_table_count"], t[0]["media"]), (True, 1000, "forwarding", 1, "GE"))
        self.assertEqual((t[1]["up"], t[8]["is_uplink"], b.system()["uptime"]), (False, True, 268066))
        self.assertGreater(t[0]["rx_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
