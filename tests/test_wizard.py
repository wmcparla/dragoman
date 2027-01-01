"""Setup's own process (agent/webprobe.py) on a simulated switch, and what setup does with a RouterOS's certificate (agent/wizard.py)."""
import json
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401
import controller_api
import discover
import onboard
import webprobe
import wizard
from tests.edgeswitch_sim import EdgeSwitch


class Probe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def ask(self, switch, password="secret", **more):
        env = {"DEVICE_BACKEND": "edgeswitch", "EDGESWITCH_HOST": "127.0.0.1", "EDGESWITCH_PORT": str(switch.port), **more}
        return wizard.probe({"do": "read", "folder": self.dir, "env": env, "user": "reader", "password": password, "enable": ""})

    def test_a_switch_is_read_and_not_changed(self):
        switch = EdgeSwitch()
        self.addCleanup(switch.close)
        before = dict(os.environ)
        got = self.ask(switch)
        self.assertEqual((len(got["ports"]), got["uplink"], got["model"], got["env"]["EDGESWITCH_PW"]), (16, 13, "US-16-XG", "secret"))
        self.assertEqual({k: got["ports"][5][k] for k in ("n", "name", "speed", "up")}, {"n": 6, "name": "0/6", "speed": 10000, "up": True})
        self.assertEqual((switch.typed, switch.run), ([], switch.flash))
        self.assertEqual(dict(os.environ), before)          # the page's own process has no password in its environment
        self.assertEqual(sorted(os.listdir(self.dir)), ["device.json", "pins.json"])
        got = self.ask(switch, password="wrong")
        self.assertIn("refuses the login", got["error"])

    def test_an_odd_answer_is_an_error_in_words(self):
        self.assertIn("error", wizard.probe({"do": "nothing"}))
        self.assertIn("went wrong in dragoman", wizard.probe({})["error"])
        with mock.patch.object(wizard, "PROBE", ["/bin/echo", "x"]), self.assertRaises(ValueError):
            wizard.probe({"do": "read"})
        with mock.patch.object(wizard, "PROBE", ["/bin/sleep", "9"]), mock.patch.object(wizard, "PATIENCE", 0.1), self.assertRaises(ValueError):
            wizard.probe({"do": "read"})

    def test_what_is_copied(self):
        given = {"CONTROLLER_URL": "https://192.0.2.1", "CONTROLLER_API_KEY": "k"}
        with mock.patch.object(onboard, "networks", lambda g: {1: "a", 20: "b"}), mock.patch.object(discover, "vlans", lambda *a: {1, 20, 30}):
            for sites, asked, want in ((([("default", "Home")]), {}, None), ([("abc", "Shop")], {}, "abc"), ([("default", "Home"), ("abc", "Shop")], {"CONTROLLER_SITE": "abc"}, "abc")):
                with mock.patch.object(onboard, "sites", lambda g: sites):
                    got = webprobe.step({"do": "copy", "env": {}, "folder": self.dir, "given": {**given, **asked}})
                    self.assertEqual((got["missing"], got["given"].get("CONTROLLER_SITE")), ([30], want))
            with mock.patch.object(onboard, "sites", lambda g: [("default", "Home")]), self.assertRaises(ValueError):
                webprobe.step({"do": "copy", "env": {}, "folder": self.dir, "given": {**given, "CONTROLLER_SITE": "other"}})
            with mock.patch.object(onboard, "sites", lambda g: [("default", "Home"), ("abc", "Shop")]):
                self.assertEqual(webprobe.step({"do": "copy", "env": {}, "folder": self.dir, "given": dict(given)}), {"sites": [("default", "Home"), ("abc", "Shop")]})

    def test_the_controller(self):
        with mock.patch.object(onboard, "controller", lambda url: True), mock.patch.object(controller_api, "find", lambda host: (f"https://{host}", True, "Home", "ab")):
            self.assertEqual(webprobe.step({"do": "controller", "url": "http://192.0.2.1:8080/inform", "web": True}), {"unifi": True, "web": {"url": "https://192.0.2.1", "console": True, "name": "Home", "pin": "ab"}})
            self.assertIsNone(webprobe.step({"do": "controller", "url": "http://192.0.2.1:8080/inform", "web": False})["web"])


class RouterOS(unittest.TestCase):
    """Its certificate is shown before there is a password to send, and the one that was shown stays the only one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.asked, self.fails = tmp.name, [], False
        p = mock.patch.object(wizard, "probe", self.probe)
        p.start()
        self.addCleanup(p.stop)
        self.w = wizard.Wizard(self.dir, {})
        self.id = self.w.handle("start", {"kind": "routeros"})["id"]

    def probe(self, ask):
        self.asked.append((ask["do"], sorted(os.listdir(ask["folder"])), json.dumps(ask)))
        if ask["do"] == "certificate":
            if self.fails:
                return {"error": "refused", "silent": True}
            with open(os.path.join(ask["folder"], "pins.json"), "w") as fh:
                fh.write("{}")
            return {"certificate": "certificate sha256 ab"}
        with open(os.path.join(ask["folder"], "device.json"), "w") as fh:
            fh.write("{}")
        ports = ["ether1", "ether2", "sfp-sfpplus1"] if ask["do"] == "read" else ask["ports"].split(",")
        return {"env": {**ask["env"], "ROUTEROS_PORTS": ",".join(ports)}, "uplink": 1, "model": "x", "list": ",".join(ports), "ports": [{"n": i, "name": n, "speed": 0, "up": False, "clients": 0} for i, n in enumerate(ports, 1)]}

    def step(self, what, **more):
        return self.w.handle(what, {"id": self.id, **more})

    def test_the_order(self):
        with self.assertRaises(ValueError):
            self.step("login", user="u", password="p")
        self.assertIn("sha256 ab", self.step("address", host="192.0.2.7")["certificate"])
        self.assertNotIn("password", self.asked[0][2])
        self.step("login", user="u", password="p")
        self.step("login", user="u", password="q")
        self.assertEqual([a[:2] for a in self.asked], [("certificate", []), ("read", ["pins.json"]), ("read", ["pins.json"])])

    def test_a_switch_that_is_not_prepared(self):
        self.fails = True
        got = self.step("address", host="192.0.2.7")
        self.assertIn("common-name=192.0.2.7", got["prepare"])
        with self.assertRaises(ValueError):
            self.step("login", user="u", password="p")          # without a certificate that was shown, no password

    def test_ports_can_be_left_out_and_put_in_again(self):
        self.step("address", host="192.0.2.7")
        self.step("login", user="u", password="p")
        self.assertEqual(len(self.step("ports", ports="ether2,sfp-sfpplus1")["ports"]), 2)
        self.assertEqual(len(self.step("ports", ports="ether1,ether2")["ports"]), 2)
        with self.assertRaisesRegex(ValueError, "ether9: not a port"):
            self.step("ports", ports="ether9")

    def test_one_step_at_a_time(self):
        with self.w.busy, self.assertRaisesRegex(ValueError, "still busy"):
            self.step("address", host="192.0.2.7")


if __name__ == "__main__":
    unittest.main()
