"""The agent's own defences: replies sealed with the public default key, set-adopt on an adopted device, values a
controller (or someone forging one) can send, the state file, redaction, and the SSH server's limits."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

import asyncssh

from tests import replay
from tests.test_cmdssh import Loop, ipv4_port
import controller_api
import devauth
import dragoman
import inform
import sshd
from redact import redact

KEY = "6b2e1f0c9d8a7b6c5d4e3f2a1b0c9d8e"
ADOPTED = {"start": {"adopted": True, "authkey": KEY, "cfgversion": "6ae7eaa5899d21f6",
                     "system_cfg": "@change-1.txt"}}


class DefaultKeyAnswerTest(unittest.TestCase):
    def test_adopted_device_ignores_an_answer_sealed_with_the_default_key(self):
        steps = [{"inform": {"_type": "setdefault"}, "sealed": "default"},
                 {"inform": {"_type": "noop", "interval": 10}}]
        r = replay.replay(None, self, (ADOPTED, steps))
        self.assertTrue(r.state["adopted"])
        self.assertEqual(r.state["authkey"], KEY)
        self.assertEqual(set(r.keys), {KEY})
        self.assertIn("answer not readable", r.logs)

    def test_unadopted_device_still_reads_default_key_answers(self):
        r = replay.replay("adoption.jsonl", self)
        self.assertTrue(r.state["adopted"])


class SetAdoptTest(unittest.TestCase):
    def test_factory_login_cannot_move_an_adopted_device(self):
        steps = [{"inform": {"_type": "noop", "interval": 10}},
                 {"ssh": "/usr/bin/syswrapper.sh set-adopt http://198.51.100.9:8080/inform " + "c" * 32,
                  "refused": True},
                 {"inform": {"_type": "noop", "interval": 10}}]
        r = replay.replay(None, self, (ADOPTED, steps))
        self.assertEqual(r.state["authkey"], KEY)
        self.assertEqual(r.state["inform_url"], dragoman.INFORM_URL)
        self.assertIn("factory login refused", r.logs)

    def test_a_key_that_is_not_32_hex_digits_is_refused(self):
        steps = [{"inform": 404},
                 {"ssh": "/usr/bin/syswrapper.sh set-adopt http://192.0.2.1:8080/inform not-a-key",
                  "refused": True},
                 {"inform": 404}]
        r = replay.replay(None, self, ({}, steps))
        self.assertFalse(r.state.get("adopted"))
        self.assertIn("key is not 32 hex digits", r.logs)

    def test_mgmt_cfg_authkey_must_be_hex(self):
        steps = [{"inform": {"_type": "setparam", "mgmt_cfg": "authkey=zz\ncfgversion=0123456789abcdef\n"},
                  "refused": True},
                 {"inform": 404}]
        r = replay.replay(None, self, ({}, steps))
        self.assertFalse(r.state["adopted"])
        self.assertEqual(r.state["authkey"], inform.DEFAULT_KEY)


class IntervalTest(unittest.TestCase):
    def test_bounds_and_bad_types(self):
        for value, want in ((28, 28), ("15", 15), (0, 1), (-5, 1), (10 ** 12, dragoman.MAX_INTERVAL),
                            (float("inf"), 10), ("abc", 10), ([1], 10), (None, 10), (True, 10), ("1e999", 10)):
            self.assertEqual(dragoman.interval(value), want, value)

    def test_a_reply_the_agent_cannot_act_on_does_not_stop_it(self):
        steps = [{"inform": {"_type": "noop", "interval": [1]}},
                 {"inform": {"_type": "cmd", "cmd": "set-locate"}},
                 {"inform": {"_type": "noop", "interval": 10}}]
        with mock.patch.object(replay.Backend, "command", side_effect=RuntimeError("boom")):
            r = replay.replay(None, self, (ADOPTED, steps))
        self.assertIn("not handled", r.logs)
        self.assertEqual(len(r.informs), 3)


class InformDecodeTest(unittest.TestCase):
    def test_bad_inputs_raise_inform_error(self):
        packet = inform.encode(b"{}", "02:00:00:00:00:01", KEY)
        with self.assertRaises(inform.InformError):
            inform.decode(packet, "zz" * 16)
        cbc = inform.encode(b"{}", "02:00:00:00:00:01", KEY, inform.ENCRYPTED)
        hdr = inform.HEADER.unpack_from(cbc)
        body = cbc[inform.HEADER.size:inform.HEADER.size + hdr[-1] - 1]
        short = inform.HEADER.pack(*hdr[:-1], len(body)) + body
        with self.assertRaises(inform.InformError):
            inform.decode(short, KEY)

    def test_valid_key(self):
        self.assertTrue(inform.valid_key(KEY))
        for bad in ("", "a" * 31, "g" * 32, None, 32):
            self.assertFalse(inform.valid_key(bad), bad)


class StateFileTest(unittest.TestCase):
    def test_missing_is_a_new_device_and_unreadable_stops_the_agent(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            with mock.patch.object(dragoman, "STATE_FILE", path):
                self.assertFalse(dragoman.load_state()["adopted"])
                for text in ("{not json", json.dumps({"authkey": "short", "adopted": True}), "[]"):
                    with open(path, "w") as fh:
                        fh.write(text)
                    with self.assertRaises(SystemExit):
                        dragoman.load_state()


class RedactTest(unittest.TestCase):
    def test_single_lines_and_lists(self):
        out = redact({"mgmt_cfg": "authkey=" + KEY, "passwords": ["a", "b"], "x_ssh_keys": [{"k": 1}],
                      "snmp": {"community": "public"}, "url": "http://192.0.2.1:8080/inform"})
        self.assertEqual(out["mgmt_cfg"], "authkey=<redacted>")
        self.assertEqual(out["passwords"], ["<redacted>", "<redacted>"])
        self.assertNotIn(KEY, json.dumps(out))
        self.assertEqual(out["snmp"]["community"], "<redacted>")
        self.assertEqual(out["url"], "http://192.0.2.1:8080/inform")


class ControllerURLTest(unittest.TestCase):
    def test_https_only(self):
        with self.assertRaises(ValueError):
            controller_api.Controller("http://192.0.2.1:8443", "default", api_key="k")
        controller_api.Controller("https://192.0.2.1:8443", "default", api_key="k")

    def test_redirects_are_not_followed(self):
        c = controller_api.Controller("https://192.0.2.1:8443", "default", api_key="k")
        self.assertTrue(any(isinstance(h, controller_api._NoRedirect) for h in c.opener.handlers))


class SSHLimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.loop = Loop()
        self.adopted = []
        self.server = self.loop.run(sshd.create(lambda *a: self.adopted.append(a), self.tmp.name, 0,
                                                devauth.DeviceAuth()))
        self.port = ipv4_port(self.server)

    def tearDown(self):
        self.loop.stop(self.server)
        self.loop.close()
        self.tmp.cleanup()

    def run_cmd(self, cmd):
        async def go():
            async with asyncssh.connect("127.0.0.1", self.port, username="ubnt", password="ubnt",
                                        known_hosts=None, client_keys=None) as c:
                return (await c.run(cmd)).exit_status
        return asyncio.run(go())

    def test_overlong_command_refused(self):
        url = "http://192.0.2.1:8080/inform"
        self.assertEqual(self.run_cmd(f"mca-cli-op set-adopt {url} {KEY} " + "x" * sshd.MAX_COMMAND), 1)
        self.assertEqual(self.adopted, [])

    def test_refused_password_is_delayed(self):
        async def go():
            loop = asyncio.get_running_loop()
            start = loop.time()
            with self.assertRaises(asyncssh.PermissionDenied):
                await asyncssh.connect("127.0.0.1", self.port, username="ubnt", password="wrong",
                                       known_hosts=None, client_keys=None, preferred_auth="password")
            return loop.time() - start
        with mock.patch.object(sshd, "FAIL_DELAY", 0.3):
            self.assertGreaterEqual(asyncio.run(go()), 0.3)


if __name__ == "__main__":
    unittest.main()
