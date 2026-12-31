"""Inform lifecycle (lifecycle.py, mactimes.py, rates.py and their hooks in dragoman.py): cfgversion only after a
successful apply, the mgmt_cfg authkey gate, the missed Forget, URL checks, redirects, size caps, MAC learn times
and port rates."""
import http.server
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import zlib
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import cisco
import devauth
import dragoman
import inform
import lifecycle
import mactimes
import oneoff
import rates

KEY = "0" * 32
CFG = "switch.port.1.name=a\n"


class AgentCase(unittest.TestCase):
    def test_a_config_from_before_the_backend_offered_vlans_is_outdated(self):
        writes, reads = {"device-ssh", "vlan-access"}, {"device-ssh"}
        vlans = "switch.vlan.1.id=1\n"
        for text, offers, had, want in (("switch.port.1.name=a\n", writes, None, True), ("switch.port.1.name=a\n", reads, None, False),
                                        (vlans, writes, None, False), (vlans, writes | {"stp"}, None, True),
                                        (vlans + "switch.stp.status=enabled\n", writes | {"stp"}, None, False),
                                        (vlans, writes | {"poe"}, None, True), (vlans, writes | {"lacp"}, writes, True),
                                        (vlans, writes, writes | {"lacp"}, False)):
            with self.subTest(text, offers=offers, had=had):
                self.assertIs(lifecycle.outdated(text, offers, had), want)

    """dragoman with its state in a temporary directory and fresh module-level trackers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patches = [mock.patch.object(dragoman, "STATE_DIR", self.tmp.name),
                   mock.patch.object(dragoman, "STATE_FILE", os.path.join(self.tmp.name, "state.json")),
                   mock.patch.object(dragoman, "AUTH", devauth.DeviceAuth()),
                   mock.patch.object(dragoman, "DEVICE", oneoff.Device("8.0.8.17876")),
                   mock.patch.object(dragoman, "LEARN", mactimes.LearnTimes()),
                   mock.patch.object(dragoman, "RATES", rates.Rates()),
                   mock.patch.object(dragoman, "REJECTED", lifecycle.RejectedKey())]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.state = {"authkey": KEY, "cfgversion": "v1", "adopted": True, "inform_url": "http://192.0.2.1:8080/inform"}
        self.ports = dragoman.Ports()

    def tearDown(self):
        self.tmp.cleanup()

    def inform(self):
        return dragoman.payload(self.state, self.ports, "192.0.2.10")

    def push(self, version, backend=None, cfg=CFG):
        return dragoman.handle({"_type": "setparam", "cfgversion": version, "system_cfg": cfg,
                                  "mgmt_cfg": f"cfgversion={version}\n"}, self.state, backend or self.ports)


class Backend:
    offers = frozenset({"vlan-access"})

    """A backend whose apply() answers from a list; counts the calls."""

    def keep(self, text):
        return text

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def apply(self, cfg):
        self.calls += 1
        r = self.results.pop(0) if self.results else True
        if isinstance(r, Exception):
            raise r
        return r


def ConfigApplyClaimed():
    """State after claim("v2"): cfgversion says v2, but only v1 was applied."""
    c = lifecycle.ConfigApply({"cfgversion": "v1", "applied_cfg": "v1"})
    c.claim("v2")
    return c


class CfgversionTest(AgentCase):
    def test_applied_config_is_reported(self):
        self.assertEqual(self.push("v2"), 2)
        msg = self.inform()
        self.assertEqual((msg["cfgversion"], msg["cfgversion_effective"], msg["cfgversion_saved"]), ("v2",) * 3)
        self.assertNotIn("commit_errors", msg)

    def test_failed_config_keeps_the_old_version_and_says_why(self):
        for result, why in ((False, "refused"), (None, "broke off"), (RuntimeError("boom"), "boom")):
            with self.subTest(result=result):
                self.state.pop("pending_cfg", None)
                self.assertEqual(self.push("v2", Backend(result)), 10)
                msg = self.inform()
                self.assertEqual(msg["cfgversion"], "v1")
                self.assertIn("v2", msg["commit_errors"])
                self.assertIn(why, msg["commit_errors"])
                self.assertEqual(dragoman.load_state()["pending_cfg"]["cfgversion"], "v2")

    def test_the_same_failed_config_waits_for_its_pause(self):
        b = Backend(False, False, True)
        with mock.patch("time.time", return_value=1000.0):
            self.push("v2", b)
            for _ in range(5):
                self.assertEqual(self.push("v2", b), 10)   # the controller sends it again with every answer
        self.assertEqual(b.calls, 1)
        with open(os.path.join(self.tmp.name, "messages.jsonl")) as fh:
            self.assertEqual(len(fh.readlines()), 1)       # kept once, not once per answer
        self.assertEqual(self.state["pending_cfg"]["next_try"], 1000.0 + lifecycle.RETRY_FIRST)
        with mock.patch("time.time", return_value=1000.0 + lifecycle.RETRY_FIRST):
            self.push("v2", b)
        self.assertEqual(b.calls, 2)
        self.assertEqual(self.state["pending_cfg"]["tries"], 2)   # pause doubles
        self.assertEqual(self.state["pending_cfg"]["next_try"], 1030.0 + 2 * lifecycle.RETRY_FIRST)
        with mock.patch("time.time", return_value=5000.0):
            self.push("v2", b)
        self.assertEqual((b.calls, self.state["cfgversion"]), (3, "v2"))
        self.assertNotIn("pending_cfg", self.state)

    def test_a_new_config_is_applied_at_once(self):
        b = Backend(False, True)
        with mock.patch("time.time", return_value=1000.0):
            self.push("v2", b)
            self.push("v3", b)
        self.assertEqual((b.calls, self.state["cfgversion"]), (2, "v3"))
        self.assertNotIn("commit_errors", self.inform())

    def test_an_applied_version_is_not_applied_again(self):
        b = Backend(True)
        self.push("v2", b)
        for _ in range(4):
            self.assertEqual(self.push("v2", b), 2)    # the controller repeats the config it has not seen confirmed
        self.assertEqual((b.calls, self.state["cfgversion"], self.state["applied_cfg"]), (1, "v2", "v2"))

    def test_back_to_the_applied_version_while_another_is_owed_applies_it_again(self):
        """v2 is refused and some of its lines may be on the device: v1 is applied again to put them back."""
        b = Backend(True, False, True)
        with mock.patch("time.time", return_value=1000.0):
            self.assertEqual(self.push("v1", b), 2)     # v1 was applied once, here
            self.assertEqual(self.push("v2", b), 10)
            self.assertEqual(self.push("v1", b), 2)
        self.assertEqual(b.calls, 3)                    # v1, v2 (refused), v1 again
        self.assertEqual((self.state["cfgversion"], self.state["applied_cfg"]), ("v1", "v1"))
        self.assertNotIn("pending_cfg", self.state)
        self.assertNotIn("commit_errors", self.inform())

    def test_a_version_that_was_only_claimed_is_still_applied(self):
        """A mgmt_cfg without a config (adoption over inform) sets cfgversion; the system_cfg with the same version
        must still be applied, not skipped as already applied."""
        b = Backend(True)
        dragoman.handle({"_type": "setparam", "cfgversion": "v2", "mgmt_cfg": "cfgversion=v2\n"}, self.state, b)
        self.assertEqual(self.state["cfgversion"], "v2")
        self.assertEqual(b.calls, 0)
        self.assertEqual(self.push("v2", b), 2)
        self.assertEqual(b.calls, 1)
        self.assertEqual(self.state["applied_cfg"], "v2")

    def test_a_config_from_before_a_forget_or_an_adoption_is_applied_again(self):
        """The version was applied once, but not since: a mgmt_cfg that claims it must not have its config skipped."""
        for what in ("forget", "adoption"):
            with self.subTest(what):
                b = Backend(True, True)
                b.forgotten = lambda: None
                self.state.update(authkey=KEY, adopted=True)
                self.push(f"v2-{what}", b)
                if what == "forget":
                    dragoman.handle({"_type": "setdefault"}, self.state, b)
                    self.state.update(authkey=KEY, adopted=True)
                else:
                    dragoman.adopted(b, self.state)
                dragoman.handle({"_type": "setparam", "mgmt_cfg": f"cfgversion=v2-{what}\n"}, self.state, b)
                self.push(f"v2-{what}", b)
                self.assertEqual(b.calls, 2)

    def test_going_back_to_the_applied_version_restores_what_the_backend_works_towards(self):
        """Refuse a port rename (v2), go back to v1, and let the drift check run for 20 minutes: the port keeps v1's
        name. With v1 skipped, the backend still worked towards v2 and renamed the port at 600 s while the agent
        reported v1."""
        from tests.test_portcfg import Fake, cfg
        from portcfg import Config, Port
        v1 = Config({1: Port(tagged=frozenset({20, 30})), 2: Port(tagged=frozenset({20, 30}))}, None, True, 32768)
        with mock.patch.dict(os.environ, {"FIRST_PUSH": "apply"}):
            b = Fake(self.tmp.name, v1)
        self.assertEqual(self.push("v1", b, cfg()), 2)
        b.result = False
        self.assertEqual(self.push("v2", b, cfg({1: {"name": "RENAMED"}})), 10)
        self.assertEqual(b.pushed[-1].ports[1].name, "RENAMED")
        b.live = b.live._replace(ports={**b.live.ports, 1: v1.ports[1]._replace(name="RENAMED")})   # a line of v2 went in
        b.result = True
        self.assertEqual(self.push("v1", b, cfg()), 2)
        self.assertIsNone(b.live.ports[1].name)         # v1 again put it back
        self.assertNotIn("pending_cfg", self.state)
        for second in range(60, 1260, 60):
            with mock.patch("time.time", return_value=time.time() + second):
                b.tick()
        self.assertIsNone(b.live.ports[1].name)

    def test_due_is_false_only_for_a_version_applied_and_nothing_owed(self):
        c = lifecycle.ConfigApply({"cfgversion": "v1", "applied_cfg": "v1"})
        self.assertFalse(c.due("v1"))
        self.assertTrue(c.due("v2"))
        c.done("v2", False, now=1000.0)
        self.assertTrue(c.due("v1"))                    # v2 is owed: v1 goes on again
        self.assertFalse(c.due("v2", now=1000.0))       # v2 waits for its pause
        self.assertTrue(ConfigApplyClaimed().due("v2"))

    def test_pause_is_capped(self):
        c = lifecycle.ConfigApply({"cfgversion": "v1"})
        for _ in range(12):
            c.done("v2", False, now=0)
        self.assertEqual(c.pending["next_try"], lifecycle.RETRY_MAX)

    def test_cfgversion_without_a_config(self):
        dragoman.handle({"_type": "setparam", "mgmt_cfg": "cfgversion=v9\n"}, self.state, self.ports)
        self.assertEqual(self.state["cfgversion"], "v9")
        # ... but not the version of a config that failed
        self.push("v10", Backend(False))
        dragoman.handle({"_type": "setparam", "mgmt_cfg": "cfgversion=v10\n"}, self.state, self.ports)
        self.assertEqual(self.state["cfgversion"], "v9")

    def test_setdefault_drops_what_is_owed(self):
        self.push("v2", Backend(False))
        with mock.patch.object(self.ports, "forgotten") as forgotten:
            dragoman.handle({"_type": "setdefault"}, self.state, self.ports)
        forgotten.assert_called_once_with()
        self.assertNotIn("pending_cfg", self.state)
        self.assertNotIn("commit_errors", self.inform())

    def test_device_login_follows_even_a_failed_config(self):
        from tests.test_cmdssh import site_cfg, SITE_USER, SITE_PW
        self.push("v2", Backend(False), cfg=site_cfg())
        self.assertEqual(dragoman.AUTH.check(SITE_USER, SITE_PW), "site")

    def test_simulated_backend_reports_success(self):
        self.assertIs(dragoman.Ports().apply(CFG), True)


class AuthkeyTest(AgentCase):
    NEW = "1" * 32

    def mgmt(self, backend=None, extra=""):
        return dragoman.handle({"_type": "setparam", "mgmt_cfg": f"authkey={self.NEW}\ncfgversion=c1\n{extra}"},
                                 self.state, backend or self.ports)

    def test_adopted_device_ignores_another_key(self):
        self.mgmt()
        self.assertEqual(self.state["authkey"], KEY)

    def test_device_on_the_default_key_takes_it(self):
        self.state.update(authkey=inform.DEFAULT_KEY, adopted=False)
        self.mgmt()
        self.assertEqual((self.state["authkey"], self.state["adopted"], self.state["cfgversion"]),
                         (self.NEW, True, "c1"))

    def test_gate(self):
        self.assertTrue(lifecycle.accept_authkey({"authkey": inform.DEFAULT_KEY}, self.NEW))
        self.assertFalse(lifecycle.accept_authkey({"authkey": inform.DEFAULT_KEY}, inform.DEFAULT_KEY))
        self.assertFalse(lifecycle.accept_authkey({"authkey": KEY}, self.NEW))
        self.assertFalse(lifecycle.accept_authkey({"authkey": inform.DEFAULT_KEY}, ""))

    def test_backend_can_refuse_an_adoption_over_inform(self):
        self.state.update(authkey=inform.DEFAULT_KEY, adopted=False, cfgversion="?")
        guard = mock.Mock(**{"adopt_guard.return_value": "applying"})
        self.assertEqual(self.mgmt(guard), 10)
        guard.adopt_guard.assert_called_with("inform", self.state["inform_url"])
        self.assertEqual((self.state["authkey"], self.state["adopted"], self.state["cfgversion"]),
                         (inform.DEFAULT_KEY, False, "?"))

    def test_the_guard_judges_the_url_the_same_message_sets(self):
        self.state.update(authkey=inform.DEFAULT_KEY, adopted=False, cfgversion="?")
        before = self.state["inform_url"]
        guard = mock.Mock(**{"adopt_guard.return_value": "another controller"})
        self.mgmt(guard, extra="mgmt.servers.1.url=http://198.51.100.7:8080/inform\n")
        guard.adopt_guard.assert_called_with("inform", "http://198.51.100.7:8080/inform")
        self.assertEqual((self.state["adopted"], self.state["inform_url"]), (False, before))

    def test_catalyst_refuses_inform_adoption_while_applying(self):
        env = {"CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te1/0/1-12",
               "CISCO_APPLY": "1"}
        with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as d:
            b = cisco.CiscoBackend(d)
        self.assertIn("CISCO_APPLY", b.adopt_guard("inform", "http://192.0.2.5:8080/inform"))
        b.apply_enabled = False
        self.assertIsNone(b.adopt_guard("inform"))

    def test_catalyst_lets_a_held_inform_adoption_on_its_own_controller_through(self):
        # With the first push held (seed.py) the controller's default port settings never reach the switch, so an
        # adoption over inform by the controller in INFORM_URL is let through while applying; another is not.
        env = {"CISCO_HOST": "192.0.2.10", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Te1/0/1-12",
               "CISCO_APPLY": "1", "INFORM_URL": "http://192.0.2.5:8080/inform", "FIRST_PUSH": "hold"}
        with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as d:
            b = cisco.CiscoBackend(d)
            self.assertIsNone(b.adopt_guard("inform", "http://192.0.2.5:8080/inform"))
            self.assertIn("INFORM_URL", b.adopt_guard("inform", "http://198.51.100.7:8080/inform"))
            with mock.patch.dict(os.environ, {"FIRST_PUSH": "apply"}):
                b.first = cisco.seed.FirstPush(d, False)
                self.assertIn("FIRST_PUSH", b.adopt_guard("inform", "http://192.0.2.5:8080/inform"))

    def test_inform_url_from_mgmt_cfg_is_checked(self):
        self.mgmt(extra="mgmt.servers.1.url=http://unifi.example:8080/inform\n")
        self.assertEqual(self.state["inform_url"], "http://192.0.2.1:8080/inform")
        self.mgmt(extra="mgmt.servers.1.url=http://192.0.2.9:8080/inform\n")
        self.assertEqual(self.state["inform_url"], "http://192.0.2.9:8080/inform")


class UrlTest(unittest.TestCase):
    def test_accepted(self):
        for url in ("http://192.0.2.1:8080/inform", "https://192.0.2.1/inform", "http://[2001:db8::1]:8080/inform",
                    "http://192.0.2.1:8080"):
            self.assertIsNone(lifecycle.url_problem(url), url)

    def test_refused(self):
        for url, why in (("ftp://192.0.2.1/inform", "scheme"), ("http://unifi.example:8080/inform", "IP address"),
                         ("http://192.0.2.1:99999/inform", "not a URL"), ("http://192.0.2.1:0/inform", "port 0"),
                         ("http://u:p@192.0.2.1:8080/inform", "credentials"),
                         ("http://192.0.2.1:8080/inform?x=1", "query"), ("http://192.0.2.1/in form", "whitespace"),
                         ("http://192.0.2.1/\x9b2J", "control"),
                         ("http://192.0.2.1/" + "a" * 2100, "too long"), ("", "empty"), (None, "empty"),
                         ("http://192.0.2.1:port/inform", "not a URL")):
            self.assertIn(why, lifecycle.url_problem(url) or "", url)

    def test_reported_url_carries_an_ip_literal(self):
        self.assertEqual(lifecycle.ip_literal("http://192.0.2.1:8080/inform"), "http://192.0.2.1:8080/inform")
        self.assertEqual(lifecycle.ip_literal("http://localhost:8080/inform"), "http://127.0.0.1:8080/inform")
        self.assertEqual(lifecycle.ip_literal("http://no-such-host.invalid:8080/inform"),
                         "http://no-such-host.invalid:8080/inform")

    def test_payload_reports_the_resolved_url(self):
        state = {"authkey": KEY, "cfgversion": "v1", "adopted": True, "inform_url": "http://localhost:8080/inform"}
        self.assertEqual(dragoman.payload(state, dragoman.Ports(), "192.0.2.10")["inform_url"],
                         "http://127.0.0.1:8080/inform")


class RejectedKeyTest(unittest.TestCase):
    def test_run_of_empty_400s_over_two_minutes(self):
        r = lifecycle.RejectedKey(act=True)
        self.assertFalse(r.note(400, 0, True, now=0))
        self.assertFalse(r.note(400, 0, True, now=10))
        self.assertFalse(r.note(400, 0, True, now=20))      # three, but within 20 s (a fast start-up cadence)
        self.assertTrue(r.note(400, 0, True, now=120))
        self.assertFalse(r.note(400, 0, True, now=130))     # a new run starts

    def test_what_breaks_or_does_not_count(self):
        r = lifecycle.RejectedKey(act=True)
        r.note(400, 0, True, now=0)
        r.note(400, 0, True, now=60)
        self.assertFalse(r.note(200, 120, True, now=100))   # an answer ends the run
        self.assertFalse(r.note(400, 0, True, now=130))
        self.assertFalse(r.note(400, 0, True, now=200))
        self.assertFalse(r.note(400, 0, True, now=240))     # the new run counts from 130: 110 s so far
        self.assertTrue(r.note(400, 0, True, now=250))
        r2 = lifecycle.RejectedKey(act=True)
        for t in range(0, 400, 10):
            self.assertFalse(r2.note(400, 12, True, now=t))  # a 400 with a body is about the inform
            self.assertFalse(r2.note(400, 0, False, now=t))  # the default key: a pending or just forgotten device

    def test_warn_only(self):
        r = lifecycle.RejectedKey(act=False)
        with self.assertLogs("dragoman", "INFO") as logs:
            for t in range(0, 300, 10):
                self.assertFalse(r.note(400, 0, True, now=t))
        self.assertEqual(sum("WARNING" in line for line in logs.output), 1)


class RefusedSetparamTest(AgentCase):
    def test_nothing_of_it_is_kept(self):
        # Reported by @NurstarK from an AI scan of the source: the refused messages pushed the real ones and the configs out.
        self.state.update(authkey=inform.DEFAULT_KEY, adopted=False)
        before = dict(self.state)
        with mock.patch.object(dragoman, "CFG_HISTORY", 2), self.assertLogs("dragoman", "INFO") as logs:
            wait = dragoman.handle({"_type": "setparam", "cfgversion": "v9", "system_cfg": "a=b\n", "x\nforged": 1}, self.state, self.ports)
        self.assertEqual((wait, self.state), (10, before))
        self.assertEqual([n for n in ("messages.jsonl", "cfg") if os.path.exists(os.path.join(self.tmp.name, n))], [])
        self.assertNotIn("forged", "\n".join(logs.output))


class MissedForgetAgentTest(AgentCase):
    def test_by_default_a_run_of_400s_changes_nothing(self):
        # Anyone on the path can send an empty 400: it must not cost the device its key.
        self.assertFalse(dragoman.FORGET_ON_REJECT)
        self.push("v2")
        with mock.patch("time.time", side_effect=[0, 60, 120] + [130] * 20):
            for _ in range(3):
                dragoman.answered(400, 0, KEY, self.state, self.ports)
        self.assertEqual((self.state["authkey"], self.state["adopted"]), (KEY, True))

    def test_run_resets_the_device(self):
        from tests.test_cmdssh import site_cfg, SITE_USER, SITE_PW
        self.push("v2", cfg=site_cfg())
        with mock.patch("time.time", side_effect=[0, 60, 120] + [130] * 20), \
                mock.patch.object(dragoman, "REJECTED", lifecycle.RejectedKey(act=True)):
            for _ in range(3):
                dragoman.answered(400, 0, KEY, self.state, self.ports)
        self.assertEqual((self.state["authkey"], self.state["adopted"]), (inform.DEFAULT_KEY, False))
        self.assertEqual(dragoman.AUTH.check("ubnt", "ubnt"), "factory")
        with open(os.path.join(self.tmp.name, "messages.jsonl")) as fh:
            self.assertIn("missed Forget", fh.read())


class RedirectTest(unittest.TestCase):
    def test_redirect_is_not_followed(self):
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.send_response(302 if self.path == "/inform" else 200)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            dragoman.post(f"http://127.0.0.1:{srv.server_port}/inform", b"x")
        self.assertEqual(cm.exception.code, 302)
        self.assertEqual(hits, ["/inform"])


class SizeCapTest(unittest.TestCase):
    def test_zlib_bomb_is_refused(self):
        bomb = inform.encode(b"\0" * (inform.MAX_PAYLOAD + 1), "02:00:00:00:00:01", KEY)
        self.assertLess(len(bomb), 100_000)
        with self.assertRaisesRegex(inform.InformError, "expands"):
            inform.decode(bomb, KEY)

    def test_round_trip_under_the_cap(self):
        body = json.dumps({"x": "y" * 100_000}).encode()
        for flags in (inform.ENCRYPTED | inform.GCM | inform.ZLIB, inform.ENCRYPTED | inform.ZLIB, inform.ENCRYPTED):
            pkt = inform.encode(body, "02:00:00:00:00:01", KEY, flags)
            self.assertEqual(inform.decode(pkt, KEY)[1], body)

    def test_truncated_or_bad_zlib(self):
        with self.assertRaisesRegex(inform.InformError, "truncated"):
            inform.inflate(zlib.compress(b"a" * 1000)[:-6])
        with self.assertRaisesRegex(inform.InformError, "bad zlib"):
            inform.inflate(b"not zlib")

    def test_oversized_packet(self):
        with self.assertRaisesRegex(inform.InformError, "packet over"):
            inform.decode(b"TNBU" + b"\0" * inform.MAX_PACKET, KEY)

    def test_snappy_length_is_read_before_expanding(self):
        self.assertEqual(inform.snappy_length(bytes([0xFE, 0xFF, 0x7F])), 2097150)
        self.assertEqual(inform.snappy_length(bytes([5, 0, 0])), 5)
        with self.assertRaises(inform.InformError):
            inform.snappy_length(b"\xff" * 6)


class LearnTimesTest(unittest.TestCase):
    def rows(self, *entries):
        return [{"port_idx": p, "mac_table": [dict(e) for e in es]} for p, es in entries]

    def test_uptime_counts_from_first_sight(self):
        lt = mactimes.LearnTimes()
        a = {"mac": "02:00:00:00:00:0A", "vlan": 1, "age": 0}
        self.assertEqual(lt.apply(self.rows((1, [a])), now=1000)[0]["mac_table"][0]["uptime"], 0)
        out = lt.apply(self.rows((1, [a])), now=1300)[0]["mac_table"][0]
        self.assertEqual((out["uptime"], out["age"]), (300, 0))

    def test_moved_or_aged_out_address_starts_again(self):
        lt = mactimes.LearnTimes()
        a = {"mac": "02:00:00:00:00:0a", "vlan": 1}
        lt.apply(self.rows((1, [a])), now=1000)
        self.assertEqual(lt.apply(self.rows((2, [a])), now=1100)[0]["mac_table"][0]["uptime"], 0)   # moved
        lt.apply(self.rows((2, [])), now=1200)                                                       # aged out
        self.assertEqual(lt.apply(self.rows((2, [a])), now=1300)[0]["mac_table"][0]["uptime"], 0)

    def test_backend_times_are_kept_and_age_never_exceeds_uptime(self):
        lt = mactimes.LearnTimes()
        rows = self.rows((1, [{"mac": "02:00:00:00:00:0b", "vlan": 1, "uptime": 50, "age": 80}]))
        out = lt.apply(rows, now=1000)[0]["mac_table"][0]
        self.assertEqual((out["uptime"], out["age"]), (50, 50))
        self.assertEqual(lt.learned, {})

    def test_rows_passed_in_are_not_changed(self):
        rows = self.rows((1, [{"mac": "02:00:00:00:00:0a", "vlan": 1}]))
        mactimes.LearnTimes().apply(rows, now=1000)
        self.assertNotIn("uptime", rows[0]["mac_table"][0])

    def test_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mac-learned.json")
            lt = mactimes.LearnTimes(path)
            a = {"mac": "02:00:00:00:00:0a", "vlan": 1}
            lt.apply(self.rows((1, [a])), now=1000)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            mtime = os.stat(path).st_mtime_ns
            os.utime(path, ns=(0, 0))
            lt.apply(self.rows((1, [a])), now=1100)           # the same set: not rewritten
            self.assertEqual(os.stat(path).st_mtime_ns, 0)
            again = mactimes.LearnTimes(path)                  # a restarted agent continues
            self.assertEqual(again.apply(self.rows((1, [a])), now=1500)[0]["mac_table"][0]["uptime"], 500)
            self.assertNotEqual(mtime, 0)
            with open(path, "w") as fh:
                fh.write("{broken")
            with self.assertLogs("dragoman", "INFO"):
                self.assertEqual(mactimes.LearnTimes(path).learned, {})

    def test_simulated_clients_reach_the_inform(self):
        with mock.patch.object(dragoman, "CLIENTS", 3), mock.patch.object(dragoman, "LEARN",
                                                                             mactimes.LearnTimes()):
            ports = dragoman.Ports()
            state = {"authkey": KEY, "cfgversion": "v1", "adopted": True, "inform_url": "http://192.0.2.1/inform"}
            with mock.patch("time.time", return_value=1000.0):
                dragoman.payload(state, ports, "192.0.2.10")
            with mock.patch("time.time", return_value=1060.0):
                msg = dragoman.payload(state, ports, "192.0.2.10")
        entries = [e for p in msg["port_table"] for e in p["mac_table"]]
        self.assertEqual(len(entries), 3)
        self.assertTrue(all(e["uptime"] == 60 and e["age"] <= 60 for e in entries))


class CiscoMacTableTest(unittest.TestCase):
    def test_failed_read_keeps_the_last_table(self):
        env = {"CISCO_HOST": "x", "CISCO_USER": "u", "CISCO_PW": "p", "CISCO_PORTS": "Gi1/0/1-2"}
        with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as d:
            b = cisco.CiscoBackend(d)
        reply = {"Cisco-IOS-XE-matm-oper:matm-oper-data": {"matm-table": [{"vlan-id-number": 1, "matm-mac-entry": [
            {"mac": "02:00:00:00:00:0A", "port": "Gi1/0/1", "mat-addr-type": "dynamic"}]}]}}
        b.rc.get = lambda path: reply
        first = b._macs()
        self.assertEqual(first["GigabitEthernet1/0/1"], [{"mac": "02:00:00:00:00:0a", "vlan": 1, "static": False,
                                                          "age": 0}])

        def down(path):
            raise OSError("timeout")
        b.rc.get = down
        with self.assertLogs("dragoman.cisco", "INFO"):
            self.assertEqual(b._macs(), first)


class RatesTest(unittest.TestCase):
    def rows(self, rx, tx):
        return [{"port_idx": 1, "rx_bytes": rx, "tx_bytes": tx}, {"port_idx": 2}]

    def test_rates(self):
        r = rates.Rates()
        first = r.apply(self.rows(1000, 500), now=100)
        self.assertEqual((first[0]["rx_bytes-r"], first[0]["bytes-r"]), (0.0, 0.0))
        out = r.apply(self.rows(3000, 1500), now=110)[0]
        self.assertEqual((out["rx_bytes-r"], out["tx_bytes-r"], out["bytes-r"]), (200.0, 100.0, 300.0))
        self.assertEqual(r.apply(self.rows(10, 10), now=120)[0]["bytes-r"], 0.0)       # counters cleared
        self.assertEqual(r.apply(self.rows(10, 10), now=130)[1]["bytes-r"], 0.0)       # no counters

    def test_stale_reading_repeats_the_last_rates(self):
        r = rates.Rates()
        r.apply(self.rows(0, 0), now=100)
        r.apply(self.rows(1000, 0), now=110)
        self.assertEqual(r.apply(self.rows(1000, 0), now=120, stale=True)[0]["rx_bytes-r"], 100.0)
        self.assertEqual(r.apply(self.rows(3000, 0), now=130)[0]["rx_bytes-r"], 100.0)  # over 20 s, from 110

    def test_a_port_without_a_link_has_no_rate(self):
        r = rates.Rates()
        up, down = {"port_idx": 1, "up": True, "tx_bytes": 0}, {"port_idx": 1, "up": False}   # a backend may leave the counters out
        r.apply([dict(up, rx_bytes=0)], now=100)
        self.assertEqual(r.apply([dict(up, rx_bytes=1000)], now=110)[0]["bytes-r"], 100.0)
        self.assertEqual(r.apply([down], now=120)[0]["bytes-r"], 0.0)
        self.assertEqual(r.apply([down], now=130, stale=True)[0]["bytes-r"], 0.0)
        self.assertEqual(r.apply([dict(up, rx_bytes=9000)], now=140)[0]["bytes-r"], 0.0)      # a first reading again
        self.assertEqual(r.apply([dict(up, rx_bytes=9500)], now=150)[0]["bytes-r"], 50.0)

    def test_inform_carries_them(self):
        state = {"authkey": KEY, "cfgversion": "v1", "adopted": True, "inform_url": "http://192.0.2.1/inform"}
        with mock.patch.object(dragoman, "RATES", rates.Rates()):
            msg = dragoman.payload(state, dragoman.Ports(), "192.0.2.10")
        self.assertTrue(all(isinstance(p["bytes-r"], float) for p in msg["port_table"]))


if __name__ == "__main__":
    unittest.main()
