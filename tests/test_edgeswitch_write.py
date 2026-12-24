"""Writing with the EdgeSwitch backend (agent/edgeswitch.py, agent/edgeswitch_plan.py) to a simulated switch that keeps its
settings (tests/edgeswitch_sim.py): what it ends up with counts, not which commands it was sent."""
import itertools
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cliwrite
import edgeswitch
import edgeswitch_plan as plan
import lifecycle
from tests.edgeswitch_sim import EdgeSwitch
from tests.test_portcfg import cfg

NETS = [(1, "untagged"), (20, "exclude"), (30, "exclude")]
CHANGE = {5: {"pvid": 20, "@1": "exclude", "@2": "untagged", "@3": "tagged", "name": "Bob's desk!"}, 7: {"status": "disabled"}}


def config(ports=None, nets=NETS):
    return cfg(ports, nets)


class Writing(unittest.TestCase):
    def setUp(self):
        self.sw = EdgeSwitch()
        self.addCleanup(self.sw.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        for patch in (mock.patch.object(cliwrite, "READ_BACK", (0, 0)), mock.patch.object(edgeswitch.clishell, "SSH_TIMEOUT", 5)):
            patch.start()
            self.addCleanup(patch.stop)

    def backend(self, **env):
        env = {"EDGESWITCH_HOST": "127.0.0.1", "EDGESWITCH_PORT": str(self.sw.port), "EDGESWITCH_USER": "reader",
               "EDGESWITCH_PW": "secret", "EDGESWITCH_UPLINK": "13", "EDGESWITCH_APPLY": "1", **env}
        with mock.patch.dict(os.environ, env):
            return edgeswitch.EdgeSwitchBackend(self.dir)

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

    def test_a_change_is_made_read_back_and_saved(self):
        b = self.ready()
        self.assertTrue(b.apply(config(CHANGE)))
        p = self.sw.run["ports"]
        self.assertEqual((p[5]["pvid"], p[5]["member"], p[5]["tag"], p[5]["name"]),
                         (20, {1: "exclude", 20: "include", 30: "include"}, {30}, "Bobs desk"))
        self.assertFalse(p[7]["on"])
        self.assertEqual(set(self.sw.run["vlans"]), {1, 20, 30})
        self.assertEqual((self.sw.saves, self.sw.flash), (1, self.sw.run))
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config(CHANGE)))               # nothing left to do, and nothing saved again
        self.assertEqual((len(self.sw.typed), self.sw.saves), (typed, 1))
        self.assertTrue(b.apply(config()))                     # and back: a name in UniFi's default form stays
        p = self.sw.run["ports"]
        self.assertEqual((p[5]["pvid"], p[7]["on"], p[5]["name"]), (1, True, "Bobs desk"))
        self.assertEqual(b.read_config().ports[5]._replace(name=None), b.read_config().ports[1])

    def test_every_kind_of_port_to_every_other(self):
        kinds = [{}, {"pvid": 20, "@1": "exclude", "@2": "untagged"}, {"@2": "tagged"}, {"@2": "tagged", "@3": "tagged"},
                 {"pvid": 20, "@1": "tagged", "@2": "untagged"}, {"@1": "exclude", "@3": "tagged"}, {"status": "disabled"}]
        b, todo, at = self.ready(), set(itertools.permutations(range(len(kinds)), 2)), 0
        while todo:              # one walk over every pair, each step a change
            to = next((z for a, z in sorted(todo) if a == at), None)
            to = min(todo)[0] if to is None else to
            todo.discard((at, to))
            with self.subTest(a=at, z=to):
                self.assertTrue(b.apply(config({5: kinds[to]})))
            at = to
        others = {n: p for n, p in self.sw.run["ports"].items() if n != 5}
        self.assertEqual({str(p["member"]) + str(p["tag"]) for p in others.values()}, {"{1: 'include'}set()"})

    def test_never_without_an_untagged_vlan_on_the_way(self):
        seen = []

        def watch(at):
            def look():
                self.sw.strike.pop(at)
                out = self.sw._interface(self.sw.run["ports"][5], at)
                p = self.sw.run["ports"][5]
                seen.append(p["member"].get(p["pvid"]) == "include")
                return out
            return look
        b = self.ready()
        text = config({5: {"pvid": 20, "@1": "exclude", "@2": "untagged"}})
        for c in ("vlan participation include 20", "vlan pvid 20", "vlan participation exclude 1"):
            self.sw.strike[c] = watch(c)
        self.assertTrue(b.apply(text))
        self.assertEqual(seen, [True] * 3)

    def test_a_dry_run_and_the_read_only_mode_send_nothing(self):
        for env in ({"EDGESWITCH_APPLY": "0", "FIRST_PUSH": "apply"}, {"EDGESWITCH_APPLY": "0", "EDGESWITCH_READ_ONLY": "1"}):
            with self.subTest(env), mock.patch.dict(os.environ, env), self.assertLogs("dragoman", "INFO") as logs:
                b = self.backend(**env)
                self.assertTrue(b.apply(config(CHANGE)))
                self.assertEqual(self.sw.typed, [])
                self.assertEqual("would send vlan pvid 20" in "\n".join(logs.output), "EDGESWITCH_READ_ONLY" not in env)

    def test_the_first_push_waits_until_it_matches(self):
        self.sw.run["ports"][5]["on"] = False
        b = self.backend()
        self.assertIs(b.apply(config()), lifecycle.HELD)
        self.assertEqual(self.sw.typed, [])

    def test_what_is_refused(self):
        b = self.ready()
        self.refused(b, config({13: {"status": "disabled"}}), "is the uplink and would be disabled")
        self.refused(b, config({13: {"pvid": 20, "@1": "exclude", "@2": "untagged"}}), "its untagged VLAN would change")
        self.refused(b, config({5: {"@1": "exclude"}}), "would have no VLAN at all")
        self.refused(b, config({5: {"pvid": 4094}}), "goes up to 4093")
        self.refused(b, config({1: {"opmode": "aggregate", "lag": "1"}, 2: {"opmode": "aggregate", "lag": "1"}, 3: {"status": "disabled"}}),
                     "link aggregation")
        self.sw.run["ports"][5]["mode"] = "Access"
        self.refused(b, config(CHANGE), "switchport mode general")
        self.sw.run["ports"][5].update(mode="General", accept="Something new")
        self.refused(b, config({5: {"@2": "tagged"}}), "Something new")
        self.sw.strike["show vlan brief"] = "refuse"
        self.refused(b, config({5: {"status": "disabled"}}), "does not list its VLANs")
        self.sw.strike.clear()
        self.sw.up = {6}
        self.refused(b, config({5: {"status": "disabled"}}), "has no link")
        self.refused(self.backend(EDGESWITCH_PROTECT="5-6", EDGESWITCH_UPLINK="6"), config({5: {"name": "x"}}), "EDGESWITCH_PROTECT")

    def test_the_uplink_keeps_the_management_vlan(self):
        b = self.ready()
        self.assertTrue(b.apply(config({13: {"@2": "tagged", "@3": "tagged"}})))
        self.sw.run["management"] = 30
        self.refused(b, config(), "lose the tagged VLANs [30], which the switch is managed in")
        self.sw.strike["show network"] = "refuse"
        self.refused(b, config({13: {"@3": "tagged"}}), "may be the management VLAN")
        self.sw.strike.clear()
        self.assertTrue(b.apply(config({13: {"@3": "tagged"}})))       # 20 may go

    def test_a_refused_command_takes_the_whole_change_back(self):
        for bad, how in (("vlan pvid 20", "refuse"), ("vlan pvid 20", "ignore"), ("vlan 30", "refuse"), ("vlan tagging 30", "cut"),
                         ("shutdown", "ignore")):
            with self.subTest(bad=bad, how=how):
                self.sw.restart()
                b = self.ready() if not self.sw.typed else self.backend()
                before = b.read_config()
                typed = len(self.sw.typed)
                self.sw.strike = {bad: how}
                self.assertIs(b.apply(config(CHANGE)), False)
                self.sw.strike = {}
                after = b.read_config()
                self.assertEqual({i: p._replace(name=None) for i, p in after.ports.items()}, dict(before.ports))
                self.assertEqual((after.vlans, self.sw.saves), (before.vlans, 0))
                self.assertGreater(len(self.sw.typed), typed)
                self.refused(self.backend(), config(CHANGE), "failed on the switch before")      # also after a restart
                self.sw.typed.clear()
                os.remove(os.path.join(self.dir, "edgeswitch-change.json"))

    def test_a_lockout_and_a_restart_of_the_switch(self):
        b = self.ready()
        self.sw.strike["vlan pvid 20"] = "drop"
        self.assertIsNone(b.apply(config(CHANGE)))
        self.assertIsNone(b.apply(config(CHANGE)))             # still away
        self.sw.strike.clear()
        self.sw.restart()
        b = self.backend()                                     # the agent restarted too
        self.refused(b, config(CHANGE), "failed on the switch before")
        self.assertEqual((self.sw.run, self.sw.saves), (self.sw.flash, 0))
        self.assertTrue(b.apply(config({7: {"status": "disabled"}})))

    def test_an_agent_stopped_half_way_undoes_or_keeps_the_change(self):
        b = self.ready()
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config(CHANGE))
        self.assertTrue(self.backend().apply(config(CHANGE)))         # all of it was there: kept, and saved
        self.assertEqual((self.sw.saves, self.sw.flash), (1, self.sw.run))
        b = self.backend()
        self.sw.strike["vlan pvid 1"] = "cut"
        with mock.patch.object(b, "_read_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            b.apply(config())
        self.sw.strike.clear()
        self.refused_after_undo = self.backend().apply(config())
        self.assertIs(self.refused_after_undo, False)
        self.assertEqual((self.sw.run["ports"][5]["pvid"], self.sw.run["ports"][7]["on"]), (20, False))

    def test_somebody_else_at_the_switch(self):
        b = self.ready()
        read, calls = b.read_config, itertools.count()

        def reading():
            if next(calls) == 1:
                self.sw.run["ports"][9]["on"] = False
            return read()
        with mock.patch.object(b, "read_config", side_effect=reading):
            self.assertIsNone(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.typed, [])

    def test_saving(self):
        b = self.ready(EDGESWITCH_SAVE="0")
        self.assertTrue(b.apply(config(CHANGE)))
        self.assertEqual(self.sw.saves, 0)
        self.sw.restart()
        self.assertEqual(self.sw.run["ports"][5]["pvid"], 1)
        b = self.backend()
        self.sw.strike["write memory confirm"] = "cut"
        self.assertIsNone(b.apply(config(CHANGE)))
        self.sw.strike.clear()
        self.assertTrue(self.backend().apply(config(CHANGE)))          # saved later, by an agent that was restarted
        self.assertEqual(self.sw.saves, 1)
        for answer in ("refuse", lambda: "Unable to save: flash error\n"):
            self.sw.strike["write memory confirm"] = answer
            with self.assertLogs("dragoman", "INFO") as logs:
                self.assertTrue(b.apply(config({7: {"status": "disabled" if answer == "refuse" else "enabled"}})))
            self.assertIn("save them by hand", "\n".join(logs.output))

    def test_a_name_the_switch_shortens_is_no_failure(self):
        self.sw.name_limit = 4
        b = self.ready()
        self.assertTrue(b.apply(config({5: {"name": "printer", "status": "disabled"}})))
        typed = len(self.sw.typed)
        self.assertTrue(b.apply(config({5: {"name": "printer", "status": "disabled"}})))
        self.assertEqual((len(self.sw.typed), self.sw.run["ports"][5]["name"], self.sw.saves), (typed, "prin", 1))

    def test_only_its_own_commands_can_be_sent(self):
        w = edgeswitch.Writer(mock.Mock())
        for bad in ("reload", "write memory", "clear config", "no vlan 1\nreload", "description 'a' reload", "description 'a\nb'", "interface 3/1",
                    "network mgmt_vlan 20", "vlan pvid 20 ", "username x password y", "copy a b", "show running-config"):
            with self.subTest(bad), self.assertRaises(edgeswitch.CliError):
                w._send(bad)


class Planning(unittest.TestCase):
    A = plan.State("general", 1, frozenset({1}), frozenset())

    def test_a_port_that_takes_untagged_frames_only_is_opened_for_tagged_ones(self):
        a = self.A._replace(accept="untagged")
        self.assertIn("vlan acceptframe all", plan.port_steps(a, a._replace(tagged=frozenset({20}), accept="all")))

    def test_a_disabled_port_goes_off_first_and_on_last(self):
        b = self.A._replace(enabled=False, tagged=frozenset({20}))
        self.assertEqual(plan.port_steps(self.A, b)[0], "shutdown")
        self.assertEqual(plan.port_steps(b, self.A)[-1], "no shutdown")

    def test_the_journal_keeps_a_state(self):
        s = {"0/1": self.A._replace(tagged=frozenset({30, 20}), name="x")}
        self.assertEqual(plan.load(plan.dump(s)), s)


if __name__ == "__main__":
    unittest.main()
