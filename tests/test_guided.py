"""The web page's guided test (agent/guided.py) on what the agent writes for it (agent/live.py)."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401
import guided
import live
import polled
import portcfg
import report
from tests.test_report import CFG, Switch

ENV = {"TPLINK_UPLINK": "1", "TPLINK_PROTECT": "2"}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.put("state.json", {"adopted": True})
        self.put(live.PORTS, {"time": time.time(), "ports": [{"n": n, "up": n in (1, 3), "uplink": n == 1} for n in range(1, 7)]})
        self.now = {str(n): {"name": "", "native": 1, "tagged": []} for n in range(1, 6)}
        self.now["4"]["name"] = "desk"
        self.switch()
        self.test = guided.Guided(self.dir)

    def put(self, name, data):
        with open(os.path.join(self.dir, name), "w") as fh:
            json.dump(data, fh)

    def switch(self, port=None, age=0, applies=True, **more):
        if port:
            self.now[str(port)] = {**self.now[str(port)], **more}
        self.put(live.CONFIG, {"time": time.time() - age, "applies": applies, "ports": self.now})

    def kept(self):
        with open(os.path.join(self.dir, guided.NAME)) as fh:
            return json.load(fh)


class Which(Case):
    def test_only_a_port_nobody_uses(self):
        """Not the uplink, not a protected one, none with a link, none the switch's config does not have."""
        self.assertEqual(guided.candidates(self.dir, ENV), ([4, 5], ""))
        for port in (1, 2, 3, 6, "4", None, 99):
            with self.assertRaises(ValueError):
                self.test.start(port, ENV)
        self.assertIsNone(self.test.look())

    def test_one_with_a_name_is_suggested_first(self):
        """It can be put back whole."""
        self.assertEqual(guided.suggested(self.dir, [4, 5]), 4)
        self.switch(4, name="")
        self.assertEqual(guided.suggested(self.dir, [4, 5]), 4)
        self.switch(5, name="printer")
        self.assertEqual(guided.suggested(self.dir, [4, 5]), 5)
        self.assertIsNone(guided.suggested(self.dir, []))

    def test_why_there_is_none(self):
        for change, word in ((lambda: self.switch(applies=False), "Changes are off"), (lambda: self.switch(age=999), "hasn't read"), (lambda: self.put("state.json", {}), "hasn't adopted"),
                             (lambda: self.put(polled.PENDING, {"time": time.time(), "held": True, "differs": ["x"]}), "different settings"),
                             (lambda: self.put(live.PORTS, {"time": time.time(), "ports": [{"n": 1, "up": True, "uplink": True}]}), "Unplug")):
            self.setUp()
            change()
            ports, why = guided.candidates(self.dir, ENV)
            self.assertEqual(ports, [])
            self.assertIn(word, why)


class Steps(Case):
    def test_all_of_it(self):
        self.test.start(4, ENV)
        self.assertEqual(self.test.look()["step"], "name")
        self.switch(4, name="dragoman test")
        self.assertEqual((self.test.look()["name"], self.test.look()["step"]), ("worked", "vlan"))
        self.switch(4, name="dragoman test", native=30)
        self.assertEqual(self.test.look()["step"], "back")
        self.switch(4, name="desk", native=30)
        self.assertEqual(self.test.look()["step"], "back")          # only half of it
        self.switch(4, name="desk", native=1)
        self.assertEqual((self.test.look()["back"], self.test.look()["step"]), ("worked", None))
        self.assertEqual({k: v for k, v in self.kept().items() if k != "time"}, {"switch": None, "name": "worked", "vlan": "worked", "back": "worked", "left": False})     # no port, no name

    def test_a_port_that_had_no_name_keeps_the_new_one(self):
        """UniFi's own name for a port replaces none on the switch, so only the VLAN comes back."""
        self.test.start(5, ENV)
        self.switch(5, name="dragoman test", native=30)
        self.assertEqual(self.test.look()["step"], "back")
        self.switch(5, name="dragoman test", native=1)
        self.assertEqual((self.test.look()["back"], self.test.look()["left"], self.kept()["left"]), ("worked", True, True))
        self.assertIn("keeps the new one", "\n".join(report.test_lines(self.kept())))
        self.switch(5, name="")
        self.test.start(5, ENV)
        self.switch(5, name="another")
        self.test.look()
        self.test.skip()                # without a second network there is nothing to see come back
        self.assertEqual((self.test.look()["back"], self.test.look()["left"]), ("skipped", True))

    def test_both_at_once_and_in_the_other_order(self):
        self.test.start(4, ENV)
        self.switch(4, tagged=[30])
        self.assertEqual((self.test.look()["vlan"], self.test.look()["step"]), ("worked", "name"))
        self.switch(4, name="x", tagged="all")
        self.assertEqual(self.test.look()["step"], "back")

    def test_another_port_does_not_count(self):
        self.test.start(4, ENV)
        self.switch(5, name="x", native=30)
        self.assertEqual(self.test.look()["step"], "name")

    def test_what_cannot_be_done_is_skipped(self):
        self.test.start(4, ENV)
        self.test.skip()
        self.test.skip()
        got = self.test.look()
        self.assertEqual((got["name"], got["vlan"], got["back"], got["step"]), ("skipped", "skipped", "skipped", None))       # nothing to put back
        self.test.start(4, ENV)
        self.switch(4, name="x")
        self.test.look()
        self.test.skip()
        self.test.skip()
        self.assertEqual(self.kept()["back"], "no")

    def test_an_old_reading_says_nothing(self):
        self.test.start(4, ENV)
        self.switch(4, name="x", age=999)
        self.assertEqual((self.test.look()["step"], self.test.look()["stale"]), ("name", True))

    def test_it_says_when_nothing_arrives_and_ends_by_itself(self):
        self.test.start(4, ENV)
        self.test.now["since"] -= guided.LATE + 1
        self.assertTrue(self.test.look()["late"])
        self.test.now["started"] -= guided.LASTS + 1
        self.assertIsNone(self.test.look())
        self.test.skip()
        self.test.stop()


class Written(Case):
    """By the agent, and only when there is a page."""

    def test_by_a_backend_that_compares(self):
        for page in ({}, {"WEB_PORT": "8480"}):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, page):
                s = Switch(tmp)
                s.apply(CFG)
                live.ports(tmp, {"port_table": [{"port_idx": 1, "name": "x", "up": True, "speed": 1000, "is_uplink": True, "mac_table": [{"mac": "02:00:00:00:00:01"}], "mac_table_count": 1}, "odd"]})
                self.assertEqual({live.CONFIG, live.PORTS} & set(os.listdir(tmp)), {live.CONFIG, live.PORTS} if page else set())
                if page:
                    got = guided.fresh(tmp, live.CONFIG)
                    self.assertTrue(got["ports"])
                    row = guided.fresh(tmp, live.PORTS)["ports"][0]
                    self.assertEqual((row["n"], row["up"], row["uplink"], row["clients"]), (1, True, True, 1))
                    self.assertNotIn("02:00", json.dumps(row))
                    self.assertEqual(os.stat(os.path.join(tmp, live.PORTS)).st_mode & 0o777, 0o600)

    def test_every_vlan_and_a_folder_that_is_gone(self):
        with mock.patch.dict(os.environ, {"WEB_PORT": "8480"}):
            live.config(self.dir, portcfg.Config({1: portcfg.Port(tagged=portcfg.ALL, native=None)}), True)
            self.assertEqual(guided.fresh(self.dir, live.CONFIG)["ports"]["1"], {"name": "", "native": None, "tagged": "all"})
            live.config("/nowhere", portcfg.Config({}), True)            # the agent goes on


if __name__ == "__main__":
    unittest.main()
