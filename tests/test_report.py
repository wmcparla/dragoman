"""The facts kept for a hardware report (agent/facts.py) and the report itself (agent/report.py)."""

import io
import json
import os
import re
import tempfile
import unittest
import urllib.parse
from unittest import mock

import tests.util  # noqa: F401
import backend
import dragoman
import facts
import polled
import portcfg
import report

ENV = {"DEVICE_BACKEND": "tplink", "DRAGOMAN_VERSION": "0.26.0", "TPLINK_APPLY": "1", "TPLINK_PW": "s3cret-value", "TPLINK_HOST": "192.0.2.7"}
SECRETS = ("s3cret", "192.0.2", "02:00:00", "Living", "lab-", "FOC1234")


class Switch(polled.PolledBackend):
    """Two ports; push() does as `works` says."""
    label, docs, features = "test", "docs/test.md", frozenset({"vlan-access", "vlan-tagging"})

    def __init__(self, state_dir, works=True):
        super().__init__(state_dir, None, "192.0.2.7", ["a", "b"], 1, True, False, "X")
        self.works, self._hardware = works, ("TL-SG108PE", "1.0.0")
        self.first.release()
        self._rows = [polled.row(1, "Living room", True, 1000, False, macs=[{"mac": "02:00:00:00:00:01"}], counters={"rx_bytes": 5}),
                      polled.row(2, "b", False, 0, True)]
        self.live = portcfg.Config({1: portcfg.Port(), 2: portcfg.Port()}, frozenset({1}))

    def read_state(self):
        return self._rows, {"uptime": 7}, [], {}

    def read_config(self):
        return self.live

    def push(self, want, live):
        return self.works


CFG = "\n".join(["switch.vlan.1.id=30", "switch.vlan.1.status=enabled", "switch.port.1.pvid=1", "switch.port.2.pvid=30",
                 "switch.port.2.name=Living room lamp"])


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def body(self, ports):
        state = {"adopted": True, "authkey": "0" * 32, "cfgversion": "1", "inform_url": "http://192.0.2.1:8080/inform"}
        with mock.patch.object(dragoman, "HOSTNAME", "lab-FOC1234"):
            return dragoman.payload(state, ports, "192.0.2.9")

    def saved(self):
        with open(os.path.join(self.dir, facts.NAME)) as fh:
            return json.load(fh)


class Facts(Case):
    def test_a_change_counts_only_when_it_was_read_back(self):
        for works, want in ((True, True), (False, False), (None, False)):
            s = Switch(self.dir, works)
            s.apply(CFG)
            self.assertEqual(bool(s.proven), want)
        s = Switch(self.dir)
        s.apply(CFG)
        self.assertIn("VLAN created", s.proven)
        self.assertIn("VLANs of a port, without a link", s.proven)
        self.assertFalse([k for k in s.proven if "Living" in k or "30" in k])

    def test_a_port_that_is_switched_off_had_a_link(self):
        want = portcfg.Config({1: portcfg.Port(enabled=False)})
        self.assertEqual(portcfg.kinds(want, portcfg.Config({1: portcfg.Port()}), {1}), {"port on or off, with a link"})

    def test_every_field_of_a_port_has_a_kind(self):
        self.assertEqual(set(portcfg.Port._fields) - set(portcfg.KINDS), {"odd"})

    def test_what_is_kept_and_that_nothing_private_is_in_it(self):
        s, f = Switch(self.dir), facts.Facts(self.dir, ENV, "USL8LP")
        s.apply(CFG)
        f.seen(s, self.body(s), now=0)
        d = self.saved()
        self.assertEqual((d["switch"], d["version"], d["backend"], d["shown_as"], d["options"], d["adopted"]),
                         (["TL-SG108PE", "1.0.0"], "0.26.0", "tplink", "USL8LP", ["TPLINK_APPLY"], True))
        self.assertEqual(d["ports"], [["GE", 1000, 1], ["SFP+", 0, 1]])
        self.assertTrue(d["readings"]["clients"] and d["readings"]["traffic"] and not d["readings"]["temperature"])
        self.assertEqual(os.stat(f.path).st_mode & 0o777, 0o600)
        for text in (json.dumps(d), *report.write(d, {})):
            for secret in SECRETS:
                self.assertNotIn(secret, text)

    def test_counts_and_time_survive_a_restart_and_not_new_firmware(self):
        s = Switch(self.dir)
        for start in (0, 5000):
            f = facts.Facts(self.dir, ENV, "USL8LP")
            s.apply(CFG)
            f.seen(s, self.body(s), now=start)
            f.seen(s, self.body(s), now=start + 60)
            f.seen(s, self.body(s), now=start + 60 + facts.SAVE_EVERY)   # a long gap counts as STEP_MAX
        self.assertEqual((self.saved()["changes"]["VLAN created"], self.saved()["clean"]), (2, 2 * (60 + facts.STEP_MAX)))
        s._hardware = "TL-SG108PE", "1.0.1"
        f.seen(s, self.body(s), now=9000)
        self.assertEqual((f.kept["changes"], f.kept["switch"]), ({}, ["TL-SG108PE", "1.0.1"]))
        s._hardware = "", ""     # not said this time: still the same switch
        f.seen(s, self.body(s), now=9001)
        self.assertEqual(f.kept["switch"], ["TL-SG108PE", "1.0.1"])

    def test_a_problem_starts_the_time_again_and_counts_once(self):
        s, f = Switch(self.dir), facts.Facts(self.dir, ENV, "USL8LP")
        f.seen(s, self.body(s), now=0)
        f.seen(s, self.body(s), now=50)
        f.trouble()
        f.trouble()
        self.assertEqual((f.kept["clean"], f.kept["problems"]), (0, 1))

    def test_the_log_says_it_once(self):
        s, f = Switch(self.dir), facts.Facts(self.dir, ENV, "USL8LP")
        with self.assertLogs("dragoman.report", "INFO") as logs:
            for t in range(0, facts.REMIND_AFTER + 1000, 100):
                f.seen(s, {"port_table": []}, now=t)
            facts.Facts(self.dir, ENV, "USL8LP").seen(s, {"port_table": []}, now=0)
        self.assertEqual(len(logs.output), 1)

    def test_it_never_stops_the_agent_and_a_simulated_switch_has_none(self):
        s, f = Switch(self.dir), facts.Facts(self.dir, ENV, "USL8LP")
        with self.assertLogs("dragoman.report", "INFO") as logs:
            for _ in range(3):
                f.seen(s, {"port_table": [{"up": True, "speed": "fast"}]}, now=0)
        self.assertEqual(len(logs.output), 1)
        with open(f.path, "w") as fh:
            fh.write('{"switch": 5}')
        self.assertEqual(facts.Facts(self.dir, ENV, "USL8LP").kept, f.fresh(["", ""]))
        os.remove(f.path)
        facts.Facts(self.dir, {}, "US24PRO").seen(s, self.body(s))
        self.assertFalse(os.path.exists(f.path))

    def test_words_from_the_switch_are_made_safe(self):
        self.assertEqual(facts.clean("A\x1b[2J`x` @someone <b> [l](http://e)\n"), "A2Jx someone b l(http//e)")
        self.assertEqual(len(facts.clean("x" * 500)), 60)
        self.assertEqual(facts.clean(None), "")

    def test_a_backend_without_a_count_says_so(self):
        self.assertFalse(backend.Backend.counts_changes)
        self.assertTrue(polled.PolledBackend.counts_changes)


class Report(Case):
    def run_it(self, answers=None):
        out, left = io.StringIO(), iter(answers or [])
        with mock.patch.dict(os.environ, {"STATE_DIR": self.dir}), mock.patch("sys.stdout", out), \
                mock.patch("sys.stdin.isatty", return_value=answers is not None), mock.patch("builtins.input", lambda _: next(left)):
            code = report.main()
        return code, out.getvalue()

    def keep(self, hardware=("TL-SG108PE", "1.0.0")):
        s, f = Switch(self.dir), facts.Facts(self.dir, ENV, "USL8LP")
        s._hardware = hardware
        s.apply(CFG)
        f.seen(s, self.body(s), now=0)

    def test_the_link_holds_the_report_that_is_shown(self):
        self.keep()
        code, out = self.run_it(["10.6.109 on a UDM Pro", "yes & more", ""])
        self.assertEqual(code, 0)
        url = re.search(r"^https://\S+$", out, re.M)[0]
        sent = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(sent["title"], ["Hardware report: TL-SG108PE on 1.0.0, tplink backend"])
        self.assertIn(sent["body"][0], out)
        for words in ("10.6.109 on a UDM Pro", "yes & more", "1 x copper at 1000 Mbit/s, 1 x SFP+ without a link",
                      "VLANs of a port, without a link: 1 time, read back", "**Anything else:** (not answered)"):
            self.assertIn(words, sent["body"][0])

    def test_what_the_switch_does_not_say_is_asked(self):
        self.keep(("", ""))
        self.assertIn("**Switch:** T1500G-8T, firmware 2.0", self.run_it(["T1500G-8T", "2.0", "", "", ""])[1])
        self.assertIn("(model?)", self.run_it()[1])     # without a terminal nothing is asked

    def test_a_long_one_is_to_be_copied(self):
        self.keep()
        code, out = self.run_it(["é" * 900] * 3)
        self.assertEqual(code, 0)
        self.assertNotIn("issues/new?", out)
        self.assertIn("too long for a link", out)

    def test_nothing_yet_or_a_broken_file(self):
        self.assertEqual(self.run_it()[0], 1)
        for text in ("[]", "{}", "x"):
            with open(os.path.join(self.dir, facts.NAME), "w") as fh:
                fh.write(text)
            code, out = self.run_it()
            self.assertEqual((code, "Traceback" in out), (1, False))

    def test_it_opens_no_connection(self):
        with open(report.__file__) as fh:
            self.assertFalse(re.search(r"import (socket|http|urllib\.request|subprocess|asyncio)", fh.read()))


if __name__ == "__main__":
    unittest.main()
