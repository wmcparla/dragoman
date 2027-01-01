"""What the image starts (agent/supervise.py): the agent alone as ever, or the agent as a child beside the web page."""
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

import tests.util
import healthcheck
import settings
import supervise

AGENT = os.path.join(tests.util.ROOT, "agent")
SUPERVISE = os.path.join(AGENT, "supervise.py")
CLEAN = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME") or k.startswith("PYTHON")}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(what, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if got := what():
            return got
        time.sleep(0.05)
    raise AssertionError("it did not happen in time")


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name


class AsEver(Case):
    """Without WEB_PORT: what it prints, its exit code and its signals are the agent's own."""

    def both(self, **env):
        out = []
        for script in ("dragoman.py", "supervise.py"):
            done = subprocess.run([sys.executable, os.path.join(AGENT, script)], env={**CLEAN, "STATE_DIR": self.dir, **env}, capture_output=True, timeout=60)
            out.append((done.returncode, done.stdout, done.stderr))
        return out

    def test_a_wrong_setting(self):
        agent, here = self.both(DEVICE_BACKEND="cisco", CISCO_APPLY="yes")
        self.assertEqual(agent, here)
        self.assertEqual(here[0], settings.EX_CONFIG)
        self.assertIn(b"CISCO_APPLY='yes'", here[2])

    def test_no_settings_at_all_still_ends(self):
        agent, here = self.both()
        self.assertEqual(agent, here)
        self.assertEqual(here[0], settings.EX_CONFIG)

    def test_it_is_the_same_process(self):
        with mock.patch.object(os, "execv", side_effect=SystemExit) as became, mock.patch.dict(os.environ, clear=True), self.assertRaises(SystemExit):
            supervise.main()
        became.assert_called_once_with(sys.executable, [sys.executable, os.path.join(AGENT, "dragoman.py")])


class WithThePage(Case):
    def start(self, **env):
        port = free_port()
        child = subprocess.Popen([sys.executable, SUPERVISE], env={**CLEAN, "PYTHONUNBUFFERED": "1", "STATE_DIR": self.dir, "WEB_PORT": str(port), **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)

        def state():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                    return json.load(r)
            except OSError:
                return None
        until(state)
        return child, port, state

    def test_it_waits_for_setup_and_stops_when_told(self):
        child, port, state = self.start()
        self.assertEqual(state()["phase"], "setup")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"STATE_DIR": self.dir, "WEB_PORT": str(port)}, clear=True), mock.patch("sys.stdout", out):
            self.assertEqual(healthcheck.main(), 0)
            self.assertIn("waiting for setup", out.getvalue())
        child.send_signal(signal.SIGTERM)
        self.assertEqual(child.wait(15), 0)
        with mock.patch.dict(os.environ, {"STATE_DIR": self.dir, "WEB_PORT": str(port)}, clear=True), mock.patch("sys.stdout", out):
            self.assertEqual(healthcheck.main(), 1)

    def test_the_real_agent_as_a_child(self):
        child, _, state = self.start(DEVICE_BACKEND="sim", DEVICE_MAC="74:83:c2:00:00:31", INFORM_URL="http://127.0.0.1:9/inform", DEVICE_SSH_PORT=str(free_port()))
        until(lambda: state()["ports"])
        self.assertEqual(len(state()["ports"]), 26)
        child.send_signal(signal.SIGTERM)
        self.assertEqual(child.wait(15), 0)
        self.assertIn(b"inform failed", child.stdout.read())        # what the agent prints is still in the container's log

    def test_a_wrong_port_or_name(self):
        for env, word in (({"WEB_PORT": "http"}, b"WEB_PORT"), ({"WEB_PORT": "99999"}, b"WEB_PORT"), ({"WEB_PORT": "8480", "WEB_HOSTS": "a b"}, b"WEB_HOSTS")):
            done = subprocess.run([sys.executable, SUPERVISE], env={**CLEAN, "STATE_DIR": self.dir, **env}, capture_output=True, timeout=60)
            self.assertEqual(done.returncode, settings.EX_CONFIG)
            self.assertIn(word, done.stderr)

    def test_a_port_that_is_taken_does_not_stop_the_agent(self):
        with socket.socket() as s:
            s.bind(("0.0.0.0", 0))
            s.listen()
            env = {**CLEAN, "STATE_DIR": self.dir, "WEB_PORT": str(s.getsockname()[1])}
            self.assertEqual(subprocess.run([sys.executable, SUPERVISE], env=env, capture_output=True, timeout=60).returncode, 1)       # nothing else to do
            env.update(DEVICE_BACKEND="sim", DEVICE_MAC="74:83:c2:00:00:31", INFORM_URL="http://127.0.0.1:9/inform", DEVICE_SSH_PORT=str(free_port()))
            child = subprocess.Popen([sys.executable, SUPERVISE], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.addCleanup(child.stdout.close)
            until(lambda: os.path.exists(os.path.join(self.dir, "heartbeat")))
            child.terminate()
            self.assertEqual(child.wait(15), 0)
            self.assertIn(b"no web page", child.stdout.read())


class Loop(Case):
    """The loop with a small script for an agent."""

    def boss(self, script, **base):
        b = supervise.Supervisor({**CLEAN, "STATE_DIR": self.dir, "DEVICE_BACKEND": "sim", **base}, [sys.executable, "-u", "-c", script], tick=0.01)
        out = mock.patch("sys.stdout", io.StringIO())
        out.start()
        self.addCleanup(out.stop)
        self.codes = []
        thread = threading.Thread(target=lambda: self.codes.append(b.run()), daemon=True)

        def end():
            b.stop()
            thread.join(15)
        self.addCleanup(end)
        thread.start()
        self.end = end
        return b

    def runs(self, b, word="run"):
        return sum(word in line for line in list(b.lines))

    def test_a_restart_with_a_setting_for_once(self):
        b = self.boss("import os, time; print('run', os.environ.get('X_REPIN')); time.sleep(60)")
        until(lambda: self.runs(b) == 1)
        b.restart({"X_REPIN": "1"})
        until(lambda: self.runs(b) == 2)
        b.restart()
        until(lambda: self.runs(b) == 3)
        self.assertEqual([line for line in b.lines if "run" in line], ["run None", "run 1", "run None"])
        self.end()
        self.assertEqual(self.codes, [0])

    def test_wrong_settings_are_tried_a_few_times_and_then_wait(self):
        """A switch may lock a login that is refused again and again."""
        with mock.patch.object(supervise, "FIRST", 0), mock.patch.object(supervise, "MOST", 0):
            b = self.boss("print('settings: error: the login is refused'); raise SystemExit(78)")
            until(lambda: b.state == "stopped")
            self.assertEqual((self.runs(b, "refused"), b.errors, b.code), (supervise.TRIES, ["the login is refused"], 78))
            b.restart()
            until(lambda: self.runs(b, "refused") == 2 * supervise.TRIES and b.state == "stopped")

    def test_another_end_is_tried_again_for_ever(self):
        with mock.patch.object(supervise, "FIRST", 0), mock.patch.object(supervise, "MOST", 0):
            b = self.boss("raise SystemExit(1)")
            until(lambda: self.runs(b, "exit code 1") > supervise.TRIES + 3)

    def test_one_that_does_not_stop_is_ended(self):
        with mock.patch.object(supervise, "GRACE", 0.3):
            b = self.boss("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('run'); time.sleep(60)")
            until(lambda: self.runs(b) == 1)
            b.restart()
            until(lambda: self.runs(b) == 2)

    def test_the_log_is_bounded_and_survives_odd_bytes(self):
        b = self.boss("import sys, time; sys.stdout.buffer.write(b'\\xff\\xfe odd\\n' + b'x' * 200000 + b'\\n' + b'l\\n' * 5000); sys.stdout.flush(); time.sleep(60)")
        until(lambda: len(b.lines) == supervise.KEEP)
        self.assertLessEqual(max(map(len, b.lines)), supervise.LINE_MAX)


if __name__ == "__main__":
    unittest.main()
