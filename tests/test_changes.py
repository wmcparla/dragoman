"""The command that turns changes on (agent/changes.py, docs/changes.md)."""
import io
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401
import changes
import envfile
import polled
from tests.test_report import CFG, Switch

FILE = "# mine\nDEVICE_BACKEND=tplink\nDEVICE_MAC=74:83:c2:00:00:31\nTPLINK_HOST=192.0.2.7\nTPLINK_USER=admin\nTPLINK_PW=s3cret=x\nTPLINK_UPLINK=8\n# off\nTPLINK_APPLY=0\n"


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.put("switch.env", FILE)
        self.put("state.json", json.dumps({"adopted": True}))
        self.pending()

    def put(self, name, text):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text)

    def get(self):
        with open(os.path.join(self.dir, "switch.env")) as fh:
            return fh.read()

    def pending(self, differs=(), held=False, refused=(), age=0):
        self.put(polled.PENDING, json.dumps({"time": time.time() - age, "held": held, "differs": list(differs), "refused": list(refused)}))

    def run_it(self, *typed, args=(), **container):
        out, typed = io.StringIO(), iter(typed)

        def read(_):
            got = next(typed, None)
            if got is None:
                raise EOFError
            return got
        with mock.patch.dict(os.environ, {"STATE_DIR": self.dir, **container}), mock.patch("sys.stdout", out), mock.patch("builtins.input", read):
            code = changes.main(list(args))
        self.assertNotIn("s3cret", out.getvalue())
        self.assertIsNone(next(typed, None), out.getvalue())
        return code, out.getvalue()


class On(Case):
    def test_when_all_is_well(self):
        code, out = self.run_it("", "y")
        self.assertEqual((code, self.get()), (0, FILE.replace("APPLY=0", "APPLY=1")))
        self.assertIn("UniFi and the switch agree", out)
        self.assertEqual(os.stat(os.path.join(self.dir, "switch.env")).st_mode & 0o777, 0o600)

    def test_the_agents_own_port_is_protected(self):
        self.assertEqual(self.run_it("n", "3", "y")[0], 0)
        self.assertEqual(envfile.parse(self.get())[0]["TPLINK_PROTECT"], "3")
        self.put("switch.env", FILE + "TPLINK_PROTECT=1-2\n")
        self.run_it("n", "3", "y")
        self.assertEqual(envfile.parse(self.get())[0]["TPLINK_PROTECT"], "1-2,3")

    def test_what_would_change_is_said_in_plain_words(self):
        self.pending(["switch: VLANs missing: 30", "port 3: native 30, wanted 1", "port 4: enabled False, wanted True", "port 5: tagged VLANs 20, wanted 20,30"], refused=["port 8 is the uplink"])
        code, out = self.run_it("", "n")
        self.assertEqual((code, self.get()), (1, FILE))
        for words in ("does not have VLAN 30 yet", "port 3: untagged VLAN 30; UniFi wants 1", "port 4: is off; UniFi wants it on", "port 5: tagged VLANs 20; UniFi wants 20,30", "changed on the switch at once",
                      "refuse them all: port 8 is the uplink"):
            self.assertIn(words, out)
        self.assertEqual(self.run_it("", "y", "y")[0], 0)

    def test_a_held_config_says_what_to_do(self):
        self.pending(["port 3: name Printer, wanted None"], held=True)
        code, out = self.run_it("", "")
        self.assertEqual((code, self.get()), (1, FILE))
        self.assertIn("port 3: name Printer; UniFi wants none", out)
        self.assertIn("copy them", out)

    def test_it_stops_in_time(self):
        self.assertIn("How to get both", self.run_it("", "n")[1])
        self.assertEqual(self.get(), FILE)
        self.put("state.json", "{}")
        self.assertIn("not adopted", self.run_it()[1])
        self.setUp()
        self.pending(age=5000)
        self.assertEqual(self.run_it("", "")[0], 1)
        self.put("switch.env", FILE.replace("UPLINK=8", "UPLINK=0"))
        self.assertEqual(self.run_it()[0], 1)

    def test_only_shown_goes_to_a_dry_run_first(self):
        self.put("switch.env", FILE + "TPLINK_READ_ONLY=1\n")
        self.assertEqual(self.run_it("")[0], 0)
        env = envfile.parse(self.get())[0]
        self.assertEqual((env["TPLINK_READ_ONLY"], env["TPLINK_APPLY"]), ("0", "0"))
        self.assertEqual(self.run_it("", "y")[0], 0)
        self.assertEqual(envfile.parse(self.get())[0]["TPLINK_APPLY"], "1")

    def test_a_switch_without_a_setting_to_protect_a_port(self):
        self.put("switch.env", "DEVICE_BACKEND=junos\nDEVICE_MAC=74:83:c2:00:00:31\nJUNOS_HOST=h\nJUNOS_USER=u\nJUNOS_PW=s3cret\nJUNOS_PORTS=ge-0/0/0-3\nJUNOS_UPLINK=1\n")
        code, out = self.run_it("n")
        self.assertEqual(code, 1)
        self.assertIn("junos.md", out)
        self.assertEqual(self.run_it("", "y")[0], 0)

    def test_settings_on_the_container(self):
        code, out = self.run_it("", "y", TPLINK_APPLY="0")
        self.assertEqual((code, self.get()), (1, FILE))
        self.assertIn("set on the container itself", out)
        os.remove(os.path.join(self.dir, "switch.env"))
        self.assertIn("on the container itself", self.run_it()[1])

    def test_the_unraid_fields(self):
        self.put("switch.env", "")
        self.put("device.json", json.dumps({"settings": {"DEVICE_MAC": "74:83:c2:00:00:31"}}))
        code, out = self.run_it("", "y", SWITCH_TYPE="tplink", SWITCH_HOST="192.0.2.7", SWITCH_USER="a", SWITCH_PASSWORD="s3cret", SWITCH_UPLINK="8", DEVICE_MAC="")
        self.assertEqual((code, self.get()), (0, "TPLINK_APPLY=1\n"), out)

    def test_only_shown_kinds_and_others(self):
        self.put("switch.env", "DEVICE_BACKEND=snmp\nSNMP_HOST=h\nSNMP_COMMUNITY=s3cret\n")
        self.assertIn("only shows", self.run_it()[1])
        self.put("switch.env", "DEVICE_BACKEND=engenius\n")
        self.assertIn("does not know", self.run_it()[1])


class Off(Case):
    def test_off(self):
        self.put("switch.env", FILE.replace("APPLY=0", "APPLY=1"))
        self.assertIn("on already", self.run_it()[1])
        self.assertEqual(self.run_it(args=["off"])[0], 0)
        self.assertEqual(self.get(), FILE)
        self.assertEqual(self.run_it(args=["of"])[0], 1)


class Agent(unittest.TestCase):
    def test_it_notes_what_differs(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Switch(tmp)
            s.apply_enabled = False
            s.apply(CFG)
            seen = changes.read(os.path.join(tmp, polled.PENDING))
            self.assertFalse(seen["held"])
            self.assertIn("port 2: native 1, wanted 30", seen["differs"])
            self.assertEqual(os.stat(os.path.join(tmp, polled.PENDING)).st_mode & 0o777, 0o600)
            s.apply_enabled = True
            s.apply(CFG)                        # taken, and read back: nothing differs any more
            self.assertEqual(changes.read(os.path.join(tmp, polled.PENDING))["differs"], [])
            s.works = False
            s.apply(CFG)
            self.assertTrue(changes.read(os.path.join(tmp, polled.PENDING))["differs"])
            s.first.adopted()
            s.apply(CFG)
            self.assertTrue(changes.read(os.path.join(tmp, polled.PENDING))["held"])


if __name__ == "__main__":
    unittest.main()
