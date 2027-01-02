"""The command that says what is wrong (agent/check.py, docs/check.md)."""
import io
import json
import os
import socket
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401
import check
import dragoman
import polled
from tests.test_changes import FILE, Case as Folder
from tests.test_report import Switch


class Case(Folder):
    def setUp(self):
        super().setUp()
        self.put("switch.env", FILE + "INFORM_URL=http://192.0.2.1:8080/inform\n")
        self.beat()

    def beat(self, inform="HTTP 200", age=0, problem=None, switch=None):
        self.put("heartbeat", json.dumps({"time": time.time() - age, "inform": inform, "last_answered": 1, "problem": problem, "switch": switch}))

    def say(self, closed={}, **container):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"STATE_DIR": self.dir, **container}), mock.patch("sys.stdout", out), \
                mock.patch.object(check, "reach", lambda host, port, timeout=5: closed.get(host)):
            code = check.main()
        self.assertNotIn("s3cret", out.getvalue())
        return code, out.getvalue()


class Check(Case):
    def test_all_is_well(self):
        code, out = self.say()
        self.assertEqual(code, 0, out)
        for words in ("settings are right", "answers at 192.0.2.7", "is running", "can read the switch", "is connected to it", "the same settings", "Changes are off", "Nothing to put right"):
            self.assertIn(words, out)
        self.put("switch.env", self.get().replace("APPLY=0", "APPLY=1"))
        self.assertIn("Changes are on", self.say()[1])

    def test_each_thing_that_can_be_wrong(self):
        def settings():
            self.put("switch.env", self.get().replace("APPLY=0", "APPLY=maybe"))

        def forgotten():
            self.beat("HTTP 400")
        for name, make, closed, words, do in (
                ("setting", settings, {}, "TPLINK_APPLY='maybe'", "restart it"),
                ("switch", lambda: self.beat(switch="timed out"), {"192.0.2.7": "nothing is at that address"}, "nothing is at that address", "switched on"),
                ("login", lambda: self.beat(switch="login refused"), {}, "cannot read the switch", "user name and password"),
                ("prompt", lambda: self.beat(switch="the switch stopped answering before its prompt; its last line was 'Password:'"), {}, "cannot read the switch", "Open an issue"),
                ("login from the start", lambda: self.beat("not informing: switch unreachable", problem="192.0.2.7 unreachable for 0 s: not informing", switch="Permission denied"), {},
                 "cannot read the switch: Permission denied", "user name and password"),
                ("service", lambda: None, {"192.0.2.7": "something is at that address, but it refuses the connection"}, "refuses the connection", "not turned on"),
                ("pin", lambda: self.beat(problem="pin REFUSED: tls 192.0.2.7", switch="certificate"), {}, "cannot read the switch", "_REPIN=1"),
                ("stopped", lambda: self.beat(age=7300), {}, "not run for 2 hours", "docker compose up -d"),
                ("never", lambda: os.remove(os.path.join(self.dir, "heartbeat")), {}, "is not running", "docker compose logs"),
                ("controller", lambda: self.beat("no answer"), {"192.0.2.1": "nothing answers there"}, "The controller at", "INFORM_URL"),
                ("adopt", lambda: (self.put("state.json", "{}"), self.beat("HTTP 404")), {}, "has not adopted it", "press Adopt"),
                ("forgotten", forgotten, {}, "does not know this switch any more", "state.json"),
                ("held", lambda: self.pending(["port 3: native 30, wanted 1"], held=True), {}, "port 3: untagged VLAN 30; UniFi wants 1", "copy them")):
            with self.subTest(name):
                self.setUp()
                make()
                code, out = self.say(closed)
                self.assertEqual(code, 1, out)
                self.assertIn(words, out)
                self.assertIn(do, out.partition("What to do")[2])
                self.assertEqual(out.count("  2.  "), 0, out)       # one cause, one thing to do

    def test_a_dry_run_lists_what_differs_without_alarm(self):
        self.pending(["port 3: native 30, wanted 1"])
        code, out = self.say()
        self.assertEqual(code, 0)
        self.assertIn("UniFi wants 1", out)

    def test_the_first_start_is_not_a_wrong_setting(self):
        self.put("switch.env", self.get().replace("DEVICE_MAC=74:83:c2:00:00:31\n", ""))
        os.remove(os.path.join(self.dir, "heartbeat"))
        code, out = self.say()
        self.assertNotIn("DEVICE_MAC", out)
        self.assertIn("is not running", out)
        self.put("device.json", json.dumps({"settings": {"DEVICE_MAC": "74:83:c2:00:00:31"}}))
        self.beat()
        self.assertEqual(self.say()[0], 0)

    def test_only_shown(self):
        self.put("switch.env", self.get() + "TPLINK_READ_ONLY=1\n")
        self.assertIn("only shows", self.say()[1])
        self.put("switch.env", "DEVICE_BACKEND=snmp\nDEVICE_MAC=74:83:c2:00:00:31\nSNMP_HOST=192.0.2.7\nSNMP_COMMUNITY=s3cret\n")
        self.assertEqual(self.say()[0], 0)

    def test_broken_files_do_not_break_it(self):
        for name in ("heartbeat", "state.json", polled.PENDING, "device.json"):
            self.setUp()
            self.put(name, "[1")
            self.assertNotIn("Traceback", self.say()[1])


class Parts(unittest.TestCase):
    def test_cisco_snmp_cannot_silently_reuse_discovered_ports(self):
        env = dict(DEVICE_BACKEND="cisco", CISCO_READ="snmp", CISCO_HOST="192.0.2.7", CISCO_USER="lab",
                   CISCO_PW="test", CISCO_SNMP_COMMUNITY="public", INFORM_URL="http://192.0.2.1:8080/inform")
        cached = {"settings": {"CISCO_PORTS": "Gi1/0/1-24", "DEVICE_MAC": "74:83:c2:00:00:31"}}
        out = mock.Mock(words=check.WORDS)
        with mock.patch.object(check, "reach") as reach, mock.patch.object(check.changes, "read", return_value=cached), \
                mock.patch.object(check.settings, "load", return_value=([], [], None)):
            check.look(".", env, out)
        reach.assert_not_called()
        self.assertIn("CISCO_PORTS", out.bad.call_args.args[0])

    def test_cisco_checks_ssh_instead_of_restconf_for_snmp(self):
        for reader, port in (("snmp", 22), ("restconf", 443)):
            env = dict(DEVICE_BACKEND="cisco", DEVICE_MAC="74:83:c2:00:00:31", INFORM_URL="http://192.0.2.1:8080/inform",
                       CISCO_HOST="192.0.2.7", CISCO_USER="admin", CISCO_PW="s3cret", CISCO_PORTS="Gi1/0/1-24", CISCO_READ=reader)
            if reader == "snmp":
                env["CISCO_SNMP_COMMUNITY"] = "s3cret-reader"
            with mock.patch.object(check, "reach", return_value=None) as reach, mock.patch.object(check.changes, "read", return_value={}), \
                    mock.patch.object(check.settings, "load", return_value=([], [], None)):
                check.look(".", env, mock.Mock(words=check.WORDS))
            reach.assert_called_once_with("192.0.2.7", port)

    def test_why_nothing_answers(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            self.assertIn("refuses", check.reach("127.0.0.1", port))
            s.listen()
            self.assertIsNone(check.reach("127.0.0.1", port))
        self.assertIn("IP address", check.reach("no-such-host.invalid", 1))

    def test_the_agent_says_why_a_reading_failed(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            s = Switch(tmp)
            with mock.patch.object(s, "read_state", side_effect=ValueError("login refused")):
                s.tick()
            self.assertEqual(s.failing, "login refused")
            s.tick()
            self.assertIsNone(s.failing)
            with mock.patch.object(dragoman, "STATE_DIR", tmp):
                dragoman.beat("HTTP 200", 1, None, "login refused")
            with open(os.path.join(tmp, "heartbeat")) as fh:
                self.assertEqual(json.load(fh)["switch"], "login refused")


if __name__ == "__main__":
    unittest.main()
