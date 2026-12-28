"""The agent's own defences: replies not sealed with its key, or played back, set-adopt on an adopted device, values a
controller (or someone forging one) can send, the state file, redaction, and the SSH server's limits."""
import asyncio
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

import asyncssh

from tests import replay
from tests.test_cmdssh import Loop, ipv4_port
import controller_api
import devauth
import dragoman
import inform
import sshd
import lifecycle
import webread
from redact import redact, redact_text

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


class UnsealedAnswerTest(unittest.TestCase):
    """The packet's flags are the sender's word: an answer that says it is not encrypted needs no key to make."""

    def test_adopted_device_ignores_answers_not_sealed_with_gcm(self):
        steps = [{"inform": {"_type": "setdefault"}, "sealed": "none"},
                 {"inform": {"_type": "setparam", "cfgversion": "f", "system_cfg": "users.1.name=x\n"}, "sealed": "none"},
                 {"inform": {"_type": "setparam", "mgmt_cfg": "mgmt.servers.1.url=http://198.51.100.7:8080/inform\n"},
                  "sealed": "none"},
                 {"inform": {"_type": "setdefault"}, "sealed": "cbc"},
                 {"inform": {"_type": "noop", "interval": 10}}]
        r = replay.replay(None, self, (ADOPTED, steps))
        self.assertEqual(r.state["authkey"], KEY)
        self.assertEqual(r.state["cfgversion"], ADOPTED["start"]["cfgversion"])
        self.assertEqual(r.state["inform_url"], dragoman.INFORM_URL)
        self.assertEqual(r.logs.count("answer not readable"), 4)

    def test_only_encrypted_gcm_flags_pass(self):
        for flags in range(16):
            want = flags & 0x09 == 0x09
            packet = inform.encode(b"{}", "02:00:00:00:00:01", KEY, flags)
            if want:
                self.assertEqual(inform.decode_answer(packet, KEY)[1], b"{}", flags)
            else:
                with self.assertRaises(inform.InformError):
                    inform.decode_answer(packet, KEY)
        with self.assertRaises(inform.InformError):
            inform.decode_answer(b"TNBU", KEY)


class SavedConfigTest(unittest.TestCase):
    def test_a_carriage_return_in_a_name_starts_no_line(self):
        text = "switch.port.1.name=a\rusers.1.name=evil\nswitch.port.2.name=b\n"
        with mock.patch.object(lifecycle, "outdated", lambda *a: False):
            r = replay.replay(None, self, ({"start": {**ADOPTED["start"], "system_cfg": text}}, [{"inform": {"_type": "noop"}}]))
        self.assertEqual(r.backend.applied, [text])


class PlayedBackAnswerTest(unittest.TestCase):
    def test_an_older_or_repeated_answer_is_ignored(self):
        def cfg(version, at):
            return {"inform": {"_type": "setparam", "cfgversion": version, "server_time_in_utc": at,
                               "system_cfg": "switch.port.1.name=" + version}}
        steps = [cfg("v1", "1000"), cfg("v2", "2000"), cfg("v1", "1000"), cfg("v2", "2000"),
                 {"inform": {"_type": "setdefault"}, "refused": True},   # no time, from a controller that sends one
                 {"inform": {"_type": "noop", "interval": 10}}, cfg("v3", "3000")]
        r = replay.replay(None, self, (ADOPTED, steps))
        self.assertEqual((r.state["cfgversion"], r.state["adopted"], r.state["last_answer"]), ("v3", True, 3000))
        self.assertEqual(r.logs.count("not newer than the last one"), 3)

    def test_mark(self):
        state = {}
        self.assertFalse(lifecycle.replayed(state, {}))                      # a controller that sends no time
        self.assertFalse(lifecycle.replayed(state, {"server_time_in_utc": "5"}))
        self.assertEqual(state["last_answer"], 5)
        self.assertTrue(lifecycle.replayed(state, {"server_time_in_utc": "x"}))

    def test_our_clock_behind_lets_no_recording_in(self):
        for synced in (False, True):
            with self.subTest(synced=synced):
                week, state = 7 * 86400 * 1000, {}

                def taken(at):
                    return not lifecycle.replayed(state, {"server_time_in_utc": str(at)}, now=1000, synced=lambda: synced)
                self.assertEqual([taken(week + at) for at in (1, 2, 1, 2, 3)], [True, True, False, False, True])

    def test_a_controllers_clock_that_went_back(self):
        now, ahead = 10 ** 9, 10 ** 12 + 10 ** 9
        for sent, synced, want in ((now * 1000 + 7, True, True), (now * 1000 + 7, False, False),
                                   (now * 1000 - 10 ** 6, True, False),   # recorded before
                                   (ahead - 1, True, False)):
            with self.subTest(sent=sent, synced=synced):
                state = {"last_answer": ahead}
                self.assertIs(not lifecycle.replayed(state, {"server_time_in_utc": sent}, now, lambda: synced), want)
                self.assertEqual(state["last_answer"], sent if want else ahead)

    def test_a_mark_an_older_agent_set_too_low_is_put_right(self):
        state = {"last_answer": 1000 * 1000 + lifecycle.CLOCK_LEAD}
        self.assertFalse(lifecycle.replayed(state, {"server_time_in_utc": 10 ** 12}, now=1000))
        self.assertEqual(state["last_answer"], 10 ** 12)

    def test_a_new_adoption_starts_a_new_mark(self):
        state = {"last_answer": 5, "cfgversion": "v"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(dragoman, "STATE_DIR", d):
            dragoman.adopted(object(), state)
        self.assertNotIn("last_answer", state)

    def test_an_answer_to_the_default_key_does_not_outlive_the_adoption(self):
        # Sealed with the public key and held back until the controller has adopted the device over SSH.
        steps = [{"inform": {"_type": "setdefault"}, "sealed": "default"},
                 {"ssh": "/usr/bin/syswrapper.sh set-adopt http://192.0.2.1:8080/inform " + KEY},
                 {"inform": {"_type": "noop", "interval": 10}}]
        r = replay.replay(None, self, ({}, steps))
        self.assertEqual((r.state["authkey"], r.state["adopted"]), (KEY, True))
        self.assertIn("before the adoption ignored", r.logs)


class UnbuiltInformTest(unittest.TestCase):
    """A reading that breaks the inform: the agent goes on, says why once, and informs again when it can."""

    def test_the_loop_goes_on(self):
        table, reads, beats = dragoman.Ports.table, [], []

        def broken(ports):
            reads.append(1)
            rows = table(ports)
            if 2 <= len(reads) <= 6:
                rows[0]["rx_bytes"] = 1 << 1100
            return rows
        noop = {"inform": {"_type": "noop", "interval": 10}}
        with mock.patch.object(replay.Backend, "table", broken), \
                mock.patch.object(dragoman, "beat", lambda *a: beats.append(a)):
            r = replay.replay(None, self, (ADOPTED, [noop, noop, noop]))
        self.assertEqual(len(r.informs), 3)
        self.assertEqual(r.logs.count("the inform cannot be built: OverflowError"), 1)
        self.assertEqual(r.logs.count("the inform can be built again"), 1)
        bad = [b for b in beats if b[2]]
        self.assertEqual({b[0] for b in bad}, {"not informing: the inform cannot be built"})
        self.assertIn("rates.py:", bad[0][2])
        self.assertIsNone(beats[-1][2])

    def test_it_is_said_again_after_an_hour_or_for_another_reason(self):
        def fail(unbuilt, exc):
            try:
                raise exc
            except Exception as e:
                unbuilt.failed(e)
        unbuilt = dragoman.Unbuilt()
        with mock.patch.object(dragoman.time, "monotonic") as now, self.assertLogs("dragoman", "INFO") as logs:
            for now.return_value, exc in ((5, ValueError("a")), (10, ValueError("b\nforged")), (20, TypeError("c")),
                                          (3000, TypeError("c")), (3700, TypeError("c\nforged"))):
                fail(unbuilt, exc)
        said = [r.getMessage() for r in logs.records]
        self.assertEqual(len(said), 3)
        self.assertNotIn("\n", "".join(said))


class PostTest(unittest.TestCase):
    """post() against a server that is not a controller: whatever it sends, the loop gets an OSError in time."""

    def serve(self, talk):
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)

        def run():
            conn, _ = srv.accept()
            with conn:
                conn.recv(65536)
                try:
                    talk(conn)
                except OSError:
                    pass
        threading.Thread(target=run, daemon=True).start()
        return f"http://127.0.0.1:{srv.getsockname()[1]}/inform"

    def test_an_answer_that_is_not_http(self):
        for junk in (b"GARBAGE\r\n\r\n", b"HTTP/1.1 200 OK\r\n" + b"a: b\r\n" * 200 + b"\r\n", b"\x00" * 70000,
                     b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
                     b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-5\r\nx",
                     b"HTTP/1.1 404 X\r\nTransfer-Encoding: chunked\r\n\r\n-5\r\nx",
                     b"HTTP/1.1 302 Found\r\nLocation: http://[\r\nContent-Length: 0\r\n\r\n"):
            with self.subTest(junk[:80]), self.assertRaisesRegex(OSError, "bad HTTP answer"):
                dragoman.post(self.serve(lambda c: c.sendall(junk)), b"x")

    def test_a_trickled_answer_is_cut_off(self):
        def drip(head):
            def talk(conn):
                conn.sendall(head)
                while True:
                    conn.sendall(b"a")
                    time.sleep(0.05)
            return talk
        for head in (b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n", b"HTTP/1.1 200 OK\r\nX: ",
                     b"HTTP/1.1 404 X\r\nContent-Length: 100000\r\n\r\n"):
            with self.subTest(head), mock.patch.object(dragoman, "ANSWER_DEADLINE", 0.4):
                start = time.monotonic()
                with self.assertRaises(OSError) as caught:
                    dragoman.post(self.serve(drip(head)), b"x")
                self.assertNotIsInstance(caught.exception, urllib.error.HTTPError)
                self.assertLess(time.monotonic() - start, 3)

    def test_a_normal_answer(self):
        url = self.serve(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"))
        self.assertEqual(dragoman.post(url, b"x"), (200, b"ok"))

    def test_an_http_error_keeps_its_status_and_body(self):
        for code, body in ((400, b""), (400, b"why"), (404, b"")):    # an empty 400 may be a Forget, one with a body is not
            answer = b"HTTP/1.1 %d X\r\nContent-Length: %d\r\n\r\n%s" % (code, len(body), body)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                dragoman.post(self.serve(lambda c: c.sendall(answer)), b"x")
            self.assertEqual((caught.exception.code, caught.exception.read()), (code, body))

    def test_a_stop_during_the_exchange_is_not_held_back(self):
        for stop in (SystemExit, KeyboardInterrupt):
            with mock.patch.object(dragoman, "_post", side_effect=stop), self.assertRaises(stop):
                dragoman.post("http://127.0.0.1/inform", b"x")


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
        self.assertFalse(r.state.get("adopted"))   # nothing taken, so no state is written
        self.assertEqual(r.state.get("authkey", inform.DEFAULT_KEY), inform.DEFAULT_KEY)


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


    def test_text_and_long_lines(self):
        self.assertEqual(redact_text("a.name=x\nx.Password=y=z\n\nkey\nb=key"), "a.name=x\nx.Password=<redacted>\n\nkey\nb=key")
        start = time.monotonic()
        redact_text("key " * 500_000 + "\n=")   # 2 MB: took time with the square of the length
        self.assertLess(time.monotonic() - start, 5)


class ControllerURLTest(unittest.TestCase):
    def test_https_only(self):
        with self.assertRaises(ValueError):
            controller_api.Controller("http://192.0.2.1:8443", "default", api_key="k")
        controller_api.Controller("https://192.0.2.1:8443", "default", api_key="k")

    def test_redirects_are_not_followed(self):
        c = controller_api.Controller("https://192.0.2.1:8443", "default", api_key="k")
        self.assertTrue(any(isinstance(h, webread.NoRedirect) for h in c.opener.handlers))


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

    def test_a_command_cannot_write_log_lines(self):
        with self.assertLogs("dragoman.ssh", "INFO") as logs:
            self.run_cmd("echo caf\u00e9\n2026-01-01 00:00:00,000 forged\r\x1b[2J\x85\u2028" + KEY + "\n" + KEY)
        line = next(m for r in logs.records if "ssh command" in (m := r.getMessage()))
        self.assertEqual(line, "ssh command: echo caf\u00e9\\n2026-01-01 00:00:00,000 forged\\r\\x1b[2J\\x85\\u2028<key>\\n<key>")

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

    def test_guesses_over_several_connections_take_turns(self):
        async def guess():
            with self.assertRaises(asyncssh.PermissionDenied):
                await asyncssh.connect("127.0.0.1", self.port, username="ubnt", password="wrong",
                                       known_hosts=None, client_keys=None, preferred_auth="password")

        async def go():
            start = time.monotonic()
            await asyncio.gather(*(guess() for _ in range(4)))
            return time.monotonic() - start
        with mock.patch.object(sshd, "FAIL_DELAY", 0.3):
            self.assertGreaterEqual(asyncio.run(go()), 1.2)

    def test_idle_connections_do_not_keep_a_login_out(self):
        idle = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(150)]
        try:
            time.sleep(0.5)
            self.assertEqual(self.run_cmd("true"), 0)
        finally:
            for s in idle:
                s.close()


if __name__ == "__main__":
    unittest.main()
