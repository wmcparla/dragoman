"""The Zyxel GS1200 backend (agent/zyxel.py, docs/zyxel.md), against a small web server that answers as a GS1200-8 does:
one login at a time, known by a cookie, system_data.js without one, the login page for anything else asked without one,
and changes that are kept at once."""
import contextlib
import copy
import http.server
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import portcfg
import settings
import zyxel
from tests.test_portcfg import cfg

SYSTEM = ("var Max_port = '8';\nvar model_name = 'GS1200-8';\nvar sys_fmw_ver = 'V2.00(ABME.2)C0';\n"
          "var system_uptime = '23662152';\n")
LINK = ("var portstatus = ['Up','Down','Down','Down','Up','Down','Down','Up'];\n"
        "var speed = ['1000 Mbps Full','0 Mbps','0 Mbps','0 Mbps','1000 Mbps','0 Mbps','0 Mbps','100 Mbps Half'];\n"
        "var Stats = [\n" + ",\n".join(["['65432',2529,1,2,'256','65432',3337,3,4,'256',5]"] * 8) + "];\n")
MESSAGE = '<html><title>Message</title><script>alert("%s");</script></html>'
BUSY = MESSAGE % "If a user is logged in already, other users will not be able to access the webpage."
LOGIN = '<html><form name="login" action="login.cgi" method="post"></form></html>'


def plain(sent):
    """What the switch makes of a scrambled password."""
    n = len(sent) // 2
    return "".join(chr(ord(c) + n) for c in sent[1::2])


class Switch(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.password, self.user, self.seen = "secret123", None, []   # user: None, "agent" or "somebody"
        self.forgets = False     # ends every login at once
        self.pvids, self.vlans, self.lag = [1, 1, 1, 51, 1, 1, 1, 1], {1: (0xF7, 0), 51: (0x88, 0x80)}, 0
        self.writes, self.drop, self.steps = [], 0, []   # drop: the number of the change it ignores, 1 the first

    def data(self):
        rows = "\n, ".join(f"['{v}', '0x{m:X}','0x{t:X}']" for v, (m, t) in sorted(self.vlans.items()))
        return (f"var isTrunkGroupOne = {self.lag};\nvar isTrunkGroupTwo = 0;\nvar pvids = {self.pvids + [0, 0]};\n"
                f"var port_nums = 8;\nvar qvlans = [\n{rows}\n];\n")

    def change(self, page, form):
        self.writes.append(page)
        if len(self.writes) == self.drop:
            return
        if page == "/vlan_new.cgi":
            self.vlans[form["vid"]] = (form["lplist"], form["tpbmp"])
        elif page == "/vlan_del.cgi":
            del self.vlans[form["del_vid"]]
        elif page == "/pvid_set.cgi":
            self.pvids = [form[f"pvid{i}"] for i in range(8)]
        self.steps.append((copy.deepcopy(self.vlans), list(self.pvids)))


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, cookie=None):
        self.send_response(200)
        if cookie:
            self.send_header("Set-Cookie", f"token={cookie};path=/;HttpOnly;")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        s = self.server
        s.seen.append(self.path)
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path != "/login.cgi":
            if s.user != "agent" or self.headers.get("Cookie") != "token=t1":
                return self.answer(BUSY)
            s.change(self.path, {k: int(v[0]) for k, v in form.items()})
            return self.answer("<html></html>")
        if s.user:
            return self.answer(BUSY)
        if plain(form["password"][0]) != s.password:
            return self.answer(MESSAGE % "Incorrect password, please try again.")
        s.user = None if s.forgets else "agent"
        self.answer("<html></html>", "t1")

    def do_GET(self):
        s = self.server
        s.seen.append(self.path)
        if s.user == "somebody" or s.user and self.headers.get("Cookie") != "token=t1" and self.path != "/system_data.js":
            return self.answer(BUSY)
        if self.path == "/system_data.js":
            return self.answer(SYSTEM)
        if s.user is None:
            return self.answer(LOGIN)
        if self.path == "/logout.html":
            s.user = None
        self.answer({"/link_data.js": LINK, "/VLAN_1Q_List_data.js": s.data()}.get(self.path, ""))


class Zyxel(unittest.TestCase):
    def setUp(self):
        self.switch = Switch()
        threading.Thread(target=self.switch.serve_forever, daemon=True).start()
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        self.backend = self.make()

    def make(self, **more):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"ZYXEL_HOST": "127.0.0.1", "ZYXEL_PORT": str(self.switch.server_port), "ZYXEL_PW": "secret123",
               "ZYXEL_UPLINK": "8", **{f"ZYXEL_{k}": v for k, v in more.items()}}
        with mock.patch.dict(os.environ, env):
            return zyxel.ZyxelBackend(tmp.name)

    def test_port_table(self):
        self.backend.tick()
        rows = self.backend.table()
        self.assertEqual([r["up"] for r in rows], [True, False, False, False, True, False, False, True])
        self.assertEqual([rows[i]["speed"] for i in (0, 1, 4, 7)], [1000, 0, 1000, 100])
        self.assertEqual([rows[i]["full_duplex"] for i in (0, 4, 7)], [True, True, False])
        self.assertEqual((rows[0]["tx_packets"], rows[0]["rx_packets"]), (2532, 3349))
        self.assertNotIn("tx_bytes", rows[0])
        self.assertTrue(rows[7]["is_uplink"])
        self.assertEqual(self.backend.system(), {"uptime": 23662152})

    def test_vlans(self):
        ports = self.backend.read_config().ports
        self.assertEqual((ports[1].native, ports[1].tagged, ports[1].odd), (1, frozenset(), ""))
        self.assertEqual((ports[4].native, ports[4].tagged, ports[4].odd), (51, frozenset(), ""))
        self.assertEqual((ports[8].native, ports[8].tagged, ports[8].odd), (1, frozenset({51}), ""))

    def test_logs_out(self):
        self.backend.read_state()
        self.assertEqual(self.switch.seen, ["/system_data.js", "/login.cgi", "/link_data.js", "/logout.html"])
        self.assertIsNone(self.switch.user)

    def test_logs_out_when_the_visit_fails(self):
        with self.assertRaises(ValueError), self.backend.web.visit():
            raise ValueError
        self.assertIsNone(self.switch.user)

    def test_a_login_the_switch_ended(self):
        self.switch.forgets = True
        with self.assertRaisesRegex(OSError, "ended the login"):
            self.backend.read_state()

    def test_leaves_somebody_else_logged_in(self):
        self.switch.user = "somebody"
        with self.assertRaises(zyxel.Busy):
            self.backend.read_state()
        with self.assertRaises(zyxel.Busy), self.backend.web.visit():
            pass
        self.assertEqual((self.switch.user, self.switch.seen), ("somebody", ["/system_data.js", "/login.cgi"]))
        self.switch.user = None
        self.assertEqual(len(self.backend.read_state()[0]), 8)   # and is not held back by it

    def test_wrong_password_is_not_tried_again_soon(self):
        self.switch.password = "another12"
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.backend.read_state()
        self.assertEqual(self.switch.seen.count("/login.cgi"), 1)

    def test_sends_nothing_else(self):
        for method, path in (("POST", "/port_state_set.cgi"), ("POST", "/vlan_new.cgi"), ("GET", "/link_data.js?x=1"), ("POST", "/link_data.js")):
            with self.assertRaises(AssertionError):
                self.backend.web._request(method, path)
        with self.assertRaises(AssertionError):
            self.backend.push(None, None)
        self.assertEqual(self.switch.seen, [])

    def test_a_password_the_page_cannot_send(self):
        with self.assertRaises(ValueError):
            zyxel.scramble("!" * 40)

    def test_a_hostile_page(self):
        """Its time grew with the square of its size."""
        for piece in ("var pvids = [", "var pvids = ['", "var pvids = [1]", "var pvids = '", "var pvids ", "var ", "[", "] "):
            for start in ("", "var pvids = ["):
                with self.subTest(piece, start=start):
                    page = start + piece * (zyxel.PAGE_MAX // len(piece))
                    began = time.process_time()
                    with contextlib.suppress(ValueError):
                        zyxel.value(page, "pvids")
                    self.assertLess(time.process_time() - began, 5)

    def test_a_list_nested_too_deep(self):
        for deep in ("-" * 200000 + "1", "[" * 5000 + "]" * 5000):
            with self.assertRaisesRegex(ValueError, "not readable"):
                zyxel.value(f"var pvids = [{deep}];", "pvids")

    # --- changing VLANs ---------------------------------------------------------------------------------------
    NETS = [(1, "untagged"), (51, "exclude"), (60, "exclude")]
    SAME = {4: {"pvid": "51", "@1": "exclude"}, 8: {"@2": "tagged"}}      # what the switch runs

    def ready(self, **more):
        """A backend that applies, past the first push."""
        b = self.make(APPLY="1", **more)
        self.assertIs(b.apply(cfg(self.SAME, self.NETS)), True)
        self.assertFalse(b.first.held)
        self.assertEqual(self.switch.writes, [])
        return b

    def test_moves_a_port_to_a_new_vlan(self):
        b = self.ready()
        self.assertIs(b.apply(cfg({**self.SAME, 7: {"pvid": "60", "@1": "exclude", "@2": "tagged"}}, self.NETS)), True)
        self.assertEqual(self.switch.pvids, [1, 1, 1, 51, 1, 1, 60, 1])
        self.assertEqual(self.switch.vlans, {1: (0xB7, 0), 51: (0xC8, 0xC0), 60: (0x40, 0)})
        self.assertIsNone(self.switch.user)
        for vlans, pvids in self.switch.steps:      # at every step each port is in the VLAN of its PVID
            self.assertTrue(all(vlans[p][0] >> i & 1 for i, p in enumerate(pvids)))
            self.assertEqual((pvids[7], vlans[1][0] >> 7, vlans[51][1] >> 7), (1, 1, 1))   # and the uplink is untouched
        self.assertIs(b.apply(cfg(self.SAME, self.NETS)), True)      # and back: VLAN 60 is deleted
        self.assertEqual((self.switch.pvids, self.switch.vlans), ([1, 1, 1, 51, 1, 1, 1, 1], {1: (0xF7, 0), 51: (0x88, 0x80)}))

    def test_a_tagged_vlan_becomes_the_untagged_one(self):
        self.switch.vlans[51] = (0xC8, 0xC0)
        self.SAME = {**self.SAME, 7: {"@2": "tagged"}}
        b = self.ready()
        self.assertIs(b.apply(cfg({**self.SAME, 7: {"pvid": "51", "@1": "tagged"}}, self.NETS)), True)
        self.assertEqual((self.switch.pvids[6], self.switch.vlans), (51, {1: (0xF7, 0x40), 51: (0xC8, 0x80)}))

    def refuses(self, b, ports, words):
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.apply(cfg(ports, self.NETS)), False)
        self.assertRegex("\n".join(logs.output), f"NOT SENT.*{words}")
        self.assertEqual(self.switch.writes, [])

    def test_never_cuts_the_uplink(self):
        b = self.ready()
        self.refuses(b, {**self.SAME, 8: {"pvid": "60", "@1": "exclude", "@2": "tagged"}}, "untagged VLAN would change")
        self.refuses(b, {4: self.SAME[4]}, r"would leave VLAN \[51\]")
        self.refuses(b, {**self.SAME, 1: {"@1": "exclude"}}, "no port without an untagged VLAN")

    def test_never_changes_a_protected_port(self):
        self.refuses(self.ready(PROTECT="1-6,8"), {**self.SAME, 3: {"@2": "tagged"}, 7: {"@2": "tagged"}}, "port 3 is in ZYXEL_PROTECT")

    def test_not_with_the_wrong_uplink_or_an_aggregation(self):
        self.refuses(self.ready(UPLINK="7"), {**self.SAME, 1: {"@2": "tagged"}}, "port 7 .* has no link")
        b = self.ready()
        self.switch.lag = 1
        self.refuses(b, {**self.SAME, 7: {"@2": "tagged"}}, "link aggregation")

    def test_undoes_what_did_not_work(self):
        before = (copy.deepcopy(self.switch.vlans), list(self.switch.pvids))
        want = cfg({**self.SAME, 7: {"pvid": "60", "@1": "exclude"}}, self.NETS)
        for drop in (1, 2, 3):
            with self.subTest(drop=drop), mock.patch.object(zyxel, "CONFIRM", 1):
                b = self.ready()
                self.switch.drop = drop
                self.assertIs(b.apply(want), False)
                self.assertEqual((self.switch.vlans, self.switch.pvids), before)
                self.switch.writes, self.switch.drop = [], 0

    def test_undoes_when_the_answer_after_a_change_is_odd(self):
        b = self.ready()
        before = (copy.deepcopy(self.switch.vlans), list(self.switch.pvids))
        with mock.patch.object(b, "differs", side_effect=IndexError("odd")):
            self.assertIs(b.apply(cfg({**self.SAME, 7: {"@2": "tagged"}}, self.NETS)), False)
        self.assertTrue(self.switch.writes)
        self.assertEqual((self.switch.vlans, self.switch.pvids), before)

    def test_undoes_when_a_value_after_a_change_has_another_type(self):
        b = self.ready()
        before, real = (copy.deepcopy(self.switch.vlans), list(self.switch.pvids)), zyxel.value
        odd = [True]      # the first read of the PVIDs after the change

        def value(page, name):
            if name == "pvids" and self.switch.writes and odd:
                return [None] * odd.pop() * 8
            return real(page, name)
        with mock.patch.object(zyxel, "value", value):
            self.assertIs(b.apply(cfg({**self.SAME, 7: {"@2": "tagged"}}, self.NETS)), False)
        self.assertEqual((odd, len(self.switch.writes)), ([], 2))
        self.assertEqual((self.switch.vlans, self.switch.pvids), before)

    def test_an_uplink_untagged_in_a_second_vlan(self):
        b = self.ready()
        self.switch.vlans[70] = (0x80, 0)
        self.refuses(b, self.SAME, r"also untagged in VLAN \[70\]")
        self.NETS = [*self.NETS, (70, "exclude")]
        self.refuses(b, {**self.SAME, 8: {"@2": "tagged", "@4": "tagged"}}, r"also untagged in VLAN \[70\]")

    def test_first_config_is_held_until_it_matches(self):
        b = self.make(APPLY="1")
        b.apply(cfg({}, self.NETS))
        self.assertTrue(b.first.held)
        self.assertEqual(self.switch.writes, [])

    def test_a_dry_run_only_logs(self):
        b = self.make()
        self.assertIs(b.apply(cfg(self.SAME, self.NETS)), True)
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(b.apply(cfg({**self.SAME, 7: {"@2": "tagged"}}, self.NETS)), True)
        self.assertIn("would send vlan_new.cgi vid=51&lplist=200&tpbmp=192", "\n".join(logs.output))
        self.assertEqual(self.switch.writes, [])

    def test_a_port_switched_off_stays_as_it_is(self):
        b = self.ready()
        self.assertIs(b.apply(cfg({**self.SAME, 4: {"status": "disabled", "@1": "exclude"}}, self.NETS)), True)
        self.assertEqual(self.switch.writes, [])

    def test_read_only(self):
        b = self.make(READ_ONLY="1", APPLY="1")
        self.assertNotIn("vlan-access", b.features)
        self.assertIs(b.apply(cfg({7: {"@2": "tagged"}}, self.NETS)), True)
        self.assertEqual(self.switch.writes, [])

    def test_too_many_vlans(self):
        live = zyxel.config(raw := zyxel.Raw(self.switch.data(), LINK, 8))
        ports = {**live.ports, 7: portcfg.Port(tagged=frozenset(range(100, 131)))}
        self.assertIn("more than 32 VLANs", zyxel.refusals(portcfg.Config(ports), live, raw, 8))

    def test_settings(self):
        env = {"DEVICE_BACKEND": "zyxel", "DEVICE_MAC": "74:83:c2:00:00:31", "ZYXEL_HOST": "192.0.2.3", "ZYXEL_PW": "p", "ZYXEL_APPLY": "1"}
        self.assertIn("ZYXEL_UPLINK: required", "\n".join(settings.validate(env)[0]))
        self.assertIn("not possible with ZYXEL_READ_ONLY=1", "\n".join(settings.validate({**env, "ZYXEL_READ_ONLY": "1"})[0]))


if __name__ == "__main__":
    unittest.main()
