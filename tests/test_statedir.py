"""What the agent keeps in STATE_DIR (docs/deploy.md, "State"): past configs only as many as DEVICE_CFG_HISTORY says and
with their secrets redacted, a bounded private message log; and the heartbeat through a long wait."""
import json
import os
import stat
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401 (puts agent/ on the path)
import dragoman

SECRET = "Rk4-radius-only-here"
CFG = f"switch.radius.auth.1.ip=192.0.2.10\nswitch.radius.auth.1.secret={SECRET}\nusers.1.password=$6$hash\n"


class StateDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(dragoman, "STATE_DIR", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def record(self, n=1, history=0):
        with mock.patch.object(dragoman, "CFG_HISTORY", history):
            for i in range(n):
                with mock.patch.object(dragoman.time, "strftime", return_value=f"20261221-10000{i}"):
                    dragoman.record({"_type": "setparam", "system_cfg": CFG, "mgmt_cfg": "authkey=abc"},
                                      {"cfgversion": "1"}, dragoman.Ports())

    def files(self):
        out = {}
        for root, _, names in os.walk(self.tmp.name):
            for n in names:
                with open(os.path.join(root, n)) as fh:
                    out[os.path.relpath(os.path.join(root, n), self.tmp.name)] = fh.read()
        return out

    def test_by_default_no_past_config_is_kept(self):
        # The reviewed failure: every config, RADIUS secrets included, kept whole and forever under cfg/.
        self.record(3)
        files = self.files()
        self.assertEqual(sorted(files), ["messages.jsonl"])
        self.assertNotIn(SECRET, files["messages.jsonl"])
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.tmp.name, "messages.jsonl")).st_mode), 0o600)

    def test_history_keeps_the_newest_redacted(self):
        self.record(3, history=2)
        cfgs = {k: v for k, v in self.files().items() if k.startswith("cfg/")}
        self.assertEqual(sorted(cfgs), ["cfg/20261221-100001.txt", "cfg/20261221-100002.txt"])
        for text in cfgs.values():
            self.assertIn("switch.radius.auth.1.ip=192.0.2.10", text)
            self.assertNotIn(SECRET, text)
            self.assertNotIn("$6$hash", text)

    def test_start_prunes_and_redacts_what_an_older_agent_kept(self):
        os.makedirs(os.path.join(self.tmp.name, "cfg"))
        for i in range(3):
            with open(os.path.join(self.tmp.name, "cfg", f"2026122{i}-000000.txt"), "w") as fh:
                fh.write(CFG)
        log = os.path.join(self.tmp.name, "messages.jsonl")
        with open(log, "w") as fh:
            fh.write("{}\n")
        os.chmod(log, 0o644)
        with mock.patch.object(dragoman, "CFG_HISTORY", 1):
            dragoman.tidy_state()
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp.name, "cfg"))), ["20261222-000000.txt"])
        self.assertNotIn(SECRET, self.files()["cfg/20261222-000000.txt"])
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o600)
        with mock.patch.object(dragoman, "CFG_HISTORY", 0):
            dragoman.tidy_state()
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "cfg")))

    def test_the_message_log_is_bounded(self):
        with mock.patch.object(dragoman, "MESSAGE_LOG_MAX", 200):
            self.record(10)
        sizes = {n: os.path.getsize(os.path.join(self.tmp.name, n)) for n in os.listdir(self.tmp.name)}
        self.assertEqual(sorted(sizes), ["messages.jsonl", "messages.jsonl.1"])
        self.assertLess(sizes["messages.jsonl"], 400)
        with open(os.path.join(self.tmp.name, "messages.jsonl")) as fh:
            self.assertEqual(json.loads(fh.readline())["cfgversion_before"], "1")


class PauseTest(unittest.TestCase):
    def test_a_long_wait_keeps_the_heartbeat(self):
        # The reviewed failure: an accepted upgrade's silence (DEVICE_UPGRADE_SILENCE) longer than HEARTBEAT_MAX_AGE
        # turned the container unhealthy.
        waits, beats = [], []

        class Clock(threading.Event):
            def wait(self, timeout=None):
                waits.append(timeout)
                return False
        dragoman.pause(95, Clock(), lambda: beats.append(1))
        self.assertEqual(waits, [30, 30, 30, 5])
        self.assertEqual(len(beats), 3)

    def test_an_adoption_ends_the_wait(self):
        ev = threading.Event()
        ev.set()
        beats = []
        dragoman.pause(600, ev, lambda: beats.append(1))
        self.assertEqual(beats, [])


if __name__ == "__main__":
    unittest.main()
