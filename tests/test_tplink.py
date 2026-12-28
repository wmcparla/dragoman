"""The TP-Link Easy Smart backend (agent/tplink.py, docs/tplink.md), against a small web server that behaves like a
TL-SG108PE v2: page data and answers in its form, a login by address, and a flash that a restart goes back to."""
import contextlib
import copy
import http.client
import http.server
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import backend
import lifecycle
import portcfg
import settings
import tplink
from tests.test_portcfg import cfg

LOGIN = "<script>\nvar logonInfo = new Array(\n%d,\n0,0);\nvar g_Lan = 256;\nvar g_year=2021;\n</script>"
LAGS = "lagIds:[\n%s\n],\nlagMbrs:[\n0,0x0,0x0\n]\n};var tip = \"\";\n</script>"


class Switch(http.server.ThreadingHTTPServer):
    """`drop`: cgi pages that answer but do nothing. `break_on`: the number of the change that gets no answer.
    `mute`: a VLAN change is carried out (unless dropped) and never answered, as on a TL-SG108PE 5.0."""
    daemon_threads = True

    def __init__(self, password="secret&1", drop=(), break_on=None, login_status=200, cookies=False, mute=False):
        super().__init__(("127.0.0.1", 0), Handler)
        self.password, self.drop, self.break_on = password, set(drop), break_on
        self.login_status = login_status   # of its login page: 401 on a TL-SG108E from 2017
        self.cookies, self.cookie = cookies, None     # a TL-SG108PE v5 goes by a cookie, not by the address
        self.run = {"vlans": {1: ["Default", 0xF7, 0], 140: ["VLAN140", 0x8, 0x80]}, "pvids": [1, 1, 1, 140, 1, 1, 1, 1],
                    "state": [1] * 8}
        self.mute, self.closing, self.referers = mute, threading.Event(), {}
        self.stale = False               # a login came with a cookie from before
        self.lags = [0] * 8              # the aggregation of each port
        self.flash = copy.deepcopy(self.run)
        self.enabled, self.open, self.logins, self.changes, self.saves, self.lost = 1, False, 0, [], 0, []
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, status=200, cookie=None):
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", cookie + ";Max-Age=600")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        s, r = self.server, self.server.run
        path, _, query = self.path[1:].partition("?")
        form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()))
        q = dict(urllib.parse.parse_qsl(query))
        if not self.headers.get("Referer"):
            return None
        if path == "logon.cgi":
            s.logins += 1
            s.open = form["password"] == s.password
            s.stale = s.stale or "Cookie" in self.headers
            s.cookie = f"H_P_SSID={s.logins:061}" if s.cookies and s.open else None
            return self.answer(LOGIN % (0 if s.open else 1), 200 if s.open else s.login_status, s.cookie)
        if s.cookies and self.headers.get("Cookie") != s.cookie:
            return self.answer(LOGIN % 0, s.login_status)
        if path == "Logout.htm" or not s.open:
            s.open = False
            return self.answer(LOGIN % 0, s.login_status)
        j = lambda xs: ",\n".join(map(str, xs))
        h = lambda k: j(hex(v[k]) for v in r["vlans"].values())
        if path == "Vlan8021QRpm.htm":
            return self.answer(f"<script>\nvar qvlan_ds = {{\nstate:{s.enabled},\nportNum:8,\nvids:[\n{j(r['vlans'])}\n],\ncount:"
                               f"{len(r['vlans'])},\nmaxVids:32,\nnames:[\n" + j(repr(v[0]) for v in r["vlans"].values())
                               + f"\n],\ntagMbrs:[\n{h(2)}\n],\nuntagMbrs:[\n{h(1)}\n],\n" + LAGS % j(s.lags))
        if path == "Vlan8021QPvidRpm.htm":
            return self.answer(f"<script>\nvar pvid_ds = {{\nstate:1,\nportNum:8,\npvids:[\n{j(r['pvids'])}\n],\n" + LAGS % j(s.lags))
        if path == "PortSettingRpm.htm":
            up = [5, 0, 0, 5, 6, 6, 6, 6]
            return self.answer(f"<script>var max_port_num = 8;\nvar all_info = {{\nstate:[{j(r['state'])},0,0],\ntrunk_info:[0,0,0,0,"
                               f"0,0,0,0,0,0],\nspd_cfg:[1,1,1,1,1,1,3,1,0,0],\nspd_act:[{j(up)},0,0],\nfc_cfg:[0,0,0,0,1,0,0,0,"
                               "0,0],\nfc_act:[0,0,0,0,0,0,0,0,0,0]\n};\nvar tip = \"\";</script>")
        if path == "PortStatisticsRpm.htm":
            return self.answer(f"<script>var all_info = {{\npkts:[{j(range(1, 33))},0,0]\n}};</script>")
        if path == "savingconfig.cgi" and form == {"action_op": "save"}:
            s.saves, s.flash = s.saves + 1, copy.deepcopy(r)
            return self.answer('<script>var tip="Operation successful.";</script>')
        if path not in ("qvlanSet.cgi", "vlanPvidSet.cgi", "port_setting.cgi"):
            return None
        s.changes.append((path, q))
        s.referers[path] = self.headers["Referer"].rpartition("/")[2]
        if len(s.changes) == s.break_on:
            return None                                   # the connection just closes
        if path not in s.drop:
            if "qvlan_del" in q:
                del r["vlans"][int(q["selVlans"])]
            elif path == "qvlanSet.cgi":
                masks = [sum(1 << i for i in range(8) if q[f"selType_{i + 1}"] == kind) for kind in "01"]
                r["vlans"][int(q["vid"])] = [q["vname"], *masks]
                r["vlans"] = dict(sorted(r["vlans"].items()))
            elif path == "vlanPvidSet.cgi":
                r["pvids"] = [int(q["pvid"]) if int(q["pbm"]) >> i & 1 else p for i, p in enumerate(r["pvids"])]
            else:
                r["state"][int(q["portid"]) - 1] = int(q["state"])
            # Ports that are not in the VLAN of their PVID right now.
            s.lost.append([i + 1 for i, p in enumerate(r["pvids"]) if not r["vlans"].get(p, ["", 0, 0])[1] >> i & 1])
        if s.mute and path == "qvlanSet.cgi":
            s.closing.wait(5)
            return None
        return self.answer('<script>var tip = "";</script>')


NETS = [(1, "untagged"), (120, "tagged"), (140, "tagged")]


def access(network):
    return {f"@{n}": "untagged" if n == network else "exclude" for n in (1, 2, 3)} | {"pvid": NETS[network - 1][0]}


def same():
    """The controller's config that matches the switch."""
    return {i: access(1) for i in range(1, 8)} | {4: access(3), 8: {"@2": "exclude"}}


class TplinkTest(unittest.TestCase):
    def start(self, apply="1", first="apply", protect="", read_only="0", **kw):
        self.switch = Switch(**kw)
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        self.addCleanup(self.switch.closing.set)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"TPLINK_HOST": "127.0.0.1", "TPLINK_PORT": str(self.switch.server_address[1]), "TPLINK_USER": "admin",
               "TPLINK_PW": "secret&1", "TPLINK_UPLINK": "8", "TPLINK_PROTECT": protect,
               "TPLINK_APPLY": apply, "TPLINK_READ_ONLY": read_only, "FIRST_PUSH": first}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(tplink, "CONFIRM", 0.3),
                  mock.patch.object(tplink.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self.b = tplink.TplinkBackend(tmp.name)
        return self.b

    def apply(self, ports):
        return self.b.apply(cfg(ports, nets=NETS))

    # --- reading
    def test_port_table(self):
        b = self.start()
        b.tick()
        rows = b.table()
        self.assertEqual([r["speed"] for r in rows], [100, 0, 0, 100, 1000, 1000, 1000, 1000])
        self.assertEqual([r["up"] for r in rows], [True, False, False, True, True, True, True, True])
        self.assertEqual([rows[1][k] for k in ("tx_packets", "tx_errors", "rx_packets", "rx_errors")], [5, 6, 7, 8])
        self.assertNotIn("rx_bytes", rows[0])
        self.assertEqual([r["port_idx"] for r in rows if r["is_uplink"]], [8])
        self.assertFalse(self.switch.open)               # logged out again

    def test_config_is_read(self):
        c = self.start().read_config()
        self.assertEqual(c.ports[4], portcfg.Port(native=140))
        self.assertEqual(c.ports[8], portcfg.Port(tagged=frozenset({140})))
        self.assertEqual({c.ports[i] for i in (1, 2, 3, 5, 6, 7)}, {portcfg.Port()})

    def test_a_hostile_page(self):
        """Its time grew with the square of its size, long after the limit for reading it had ended."""
        for piece in ("state:[", "state: [", "state:['", "state:[''", "state:['a',", "state:[1,", "state:['\\", "state:", "state: ", "['", "state:[0x"):
            for read in (tplink.numbers, tplink.number, tplink.strings):
                with self.subTest(piece, read=read.__name__):
                    page = piece * (tplink.PAGE_MAX // len(piece))
                    start = time.process_time()
                    with contextlib.suppress(ValueError):
                        read(page, "state")
                    self.assertLess(time.process_time() - start, 5)

    def test_brackets_in_a_vlan_name(self):
        self.assertEqual(tplink.strings("names:[\n'a[1]',\n'b'\n],", "names"), ["a[1]", "b"])

    def test_more_ports_than_there_are(self):
        b = self.start()
        with mock.patch.object(b.web, "_page", return_value="portNum:999999999,"), self.assertRaisesRegex(ValueError, "999999999 ports"):
            b.read_state()

    def test_a_refused_login_is_not_repeated(self):
        b = self.start(password="other")
        self.assertRaisesRegex(PermissionError, "TPLINK_PW", b.read_config)
        self.assertRaises(PermissionError, b.read_config)
        b.tick()
        self.assertEqual((self.switch.logins, b.offline()), (1, True))

    def test_a_login_page_with_status_401(self):
        b = self.start(login_status=401)
        b.tick()
        self.assertEqual((len(b.table()), self.switch.open), (8, False))
        b = self.start(login_status=401, password="other")
        self.assertRaisesRegex(PermissionError, "refused the login", b.read_config)
        self.assertRaisesRegex(PermissionError, "tried again", b.read_config)
        self.assertEqual(self.switch.logins, 1)

    def test_a_login_by_cookie(self):
        b = self.start(cookies=True)
        for _ in range(2):                           # each visit has its own
            b._read_t = 0
            b.read_state()
            self.assertIsNone(b.web.cookie)
            self.assertFalse(self.switch.open)       # logged out, which takes the cookie too
        self.assertEqual((self.switch.logins, self.switch.stale), (2, False))
        self.assertIs(self.apply({**same(), 2: access(3)}), True)
        self.assertEqual((self.switch.run["pvids"][1], self.switch.saves), (140, 1))

    def test_other_pages_are_a_failed_read(self):
        self.start()
        self.switch.enabled = 0
        self.assertRaisesRegex(ValueError, "802.1Q VLAN is off", self.b.read_config)
        self.assertIsNone(self.apply(same()))
        self.assertRaises(ValueError, tplink.numbers, "<html></html>", "vids")
        self.assertEqual(self.switch.changes, [])

    # --- writing
    def test_a_config_that_matches_sends_nothing(self):
        self.start()
        self.assertIs(self.apply(same()), True)
        self.assertEqual((self.switch.changes, self.switch.saves), ([], 0))

    def test_dry_run_and_hold_send_nothing(self):
        for apply, first, result in (("0", "apply", True), ("1", "hold", lifecycle.HELD)):
            self.start(apply=apply, first=first)
            self.assertIs(self.apply({**same(), 3: access(3)}), result)
            self.assertEqual((self.switch.changes, self.switch.saves), ([], 0))

    def test_a_port_moves_to_a_vlan_that_exists_and_back(self):
        self.start()
        before = copy.deepcopy(self.switch.run)
        self.assertIs(self.apply({**same(), 3: access(3)}), True)
        self.assertEqual([p for p, _ in self.switch.changes], ["qvlanSet.cgi", "vlanPvidSet.cgi", "qvlanSet.cgi"])
        self.assertEqual(self.switch.lost, [[], [], []])
        self.assertEqual(self.switch.run["vlans"], {1: ["Default", 0xF3, 0], 140: ["VLAN140", 0xC, 0x80]})
        self.assertEqual((self.switch.saves, self.switch.flash), (1, self.switch.run))
        self.assertIs(self.apply(same()), True)
        self.assertEqual((self.switch.run, self.switch.flash), (before, before))
        self.assertFalse(self.switch.open)

    def test_a_vlan_is_made_and_deleted(self):
        self.start()
        self.assertIs(self.apply({**same(), 3: access(2), 8: {}}), True)
        self.assertEqual(self.switch.run["vlans"][120], ["VLAN120", 0x4, 0x80])
        self.assertIs(self.apply(same()), True)
        self.assertEqual(self.switch.changes[-2:], [
            ("qvlanSet.cgi", {"vid": "1", "vname": "Default", "qvlan_add": "Add/Modify", **{
                f"selType_{i}": "2" if i == 4 else "0" for i in range(1, 9)}}),
            ("vlanPvidSet.cgi", {"pbm": "4", "pvid": "1"}),
            ("qvlanSet.cgi", {"selVlans": "120", "qvlan_del": "Delete"})][1:])
        self.assertTrue(all(x == [] for x in self.switch.lost))

    def test_native_and_tagged_swap(self):
        self.start()
        self.assertIs(self.apply({**same(), 2: {"@1": "tagged", "@2": "exclude", "@3": "untagged", "pvid": 140}}), True)
        self.assertEqual(self.b.read_config().ports[2], portcfg.Port(native=140, tagged=frozenset({1})))

    def test_disabling_keeps_speed_and_flow_control(self):
        self.start()
        want = same()
        for i in (5, 7):
            want[i] = {**want[i], "status": "disabled", "name": "TV"}
        self.assertIs(self.apply(want), True)
        self.assertEqual([q for _, q in self.switch.changes], [
            {"portid": "5", "state": "0", "speed": "1", "flowcontrol": "1", "apply": "Apply"},
            {"portid": "7", "state": "0", "speed": "3", "apply": "Apply"}])
        self.assertIs(self.apply(same()), True)
        self.assertEqual(self.switch.run["state"], [1] * 8)

    # What UniFi sends for a port that is switched off, and then for the same port switched on again.
    OFF = {"status": "disabled", "pvid": "", "@1": "exclude", "@2": "exclude", "@3": "exclude"}
    EVERY = {}

    def vlans(self, port):
        r, i = self.switch.run, port - 1
        return [{v for v, m in r["vlans"].items() if m[k] >> i & 1} for k in (1, 2)], r["pvids"][i], r["state"][i]

    def test_a_port_switched_off_and_on(self):
        """Off, it keeps its VLANs on the switch. On again, it gets what UniFi asks for: every VLAN, unless one was chosen."""
        self.start()
        before = self.vlans(4)
        self.assertIs(self.apply({**same(), 4: self.OFF}), True)
        self.assertEqual(self.vlans(4), (*before[:2], 0))
        self.assertEqual([p for p, _ in self.switch.changes], ["port_setting.cgi"])
        self.assertIs(self.apply({**same(), 4: self.EVERY}), True)
        self.assertEqual(self.vlans(4), ([{1}, {120, 140}], 1, 1))
        self.assertIs(self.apply({**same(), 4: self.OFF}), True)
        self.assertIs(self.apply(same()), True)
        self.assertEqual(self.vlans(4), before)

    # --- safety
    def test_the_uplink_is_never_cut(self):
        for port in (access(3), {"status": "disabled"}, {"@1": "exclude"}):
            with self.subTest(port):
                self.start()
                self.assertIs(self.apply({**same(), 8: port}), False)
                self.assertEqual(self.switch.changes, [])

    def test_an_uplink_without_a_link_is_the_wrong_port(self):
        self.start()
        self.b.uplink = 2
        with self.assertLogs("dragoman.tplink", "INFO") as logs:
            self.assertIs(self.apply({**same(), 3: access(3)}), False)
        self.assertIn("port 2 (TPLINK_UPLINK) has no link", "\n".join(logs.output))
        self.assertEqual(self.switch.changes, [])

    def test_a_protected_port_is_never_changed(self):
        for change in ({3: access(3)}, {3: {**access(1), "status": "disabled"}}, {8: {}}):
            with self.subTest(change):
                self.start(protect="3,8")
                with self.assertLogs("dragoman.tplink", "INFO") as logs:
                    self.assertIs(self.apply({**same(), 2: access(3), **change}), False)
                self.assertIn("is in TPLINK_PROTECT and would change", "\n".join(logs.output))
                self.assertEqual(self.switch.changes, [])   # port 2 neither
        self.start(protect="3,8")
        self.assertIs(self.apply({**same(), 2: access(3)}), True)   # the other ports still change
        self.assertEqual(self.b.read_config().ports[2].native, 140)
        self.start(protect="49")
        self.assertIsNone(self.apply({**same(), 2: access(3)}))
        self.assertEqual(self.switch.changes, [])

    def test_a_dry_run_says_what_would_be_refused(self):
        self.start(apply="0", protect="3")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.apply({**same(), 3: access(3)}), True)
        self.assertIn("would be REFUSED: port 3 is in TPLINK_PROTECT", "\n".join(logs.output))
        self.assertEqual(self.switch.changes, [])

    def test_a_link_aggregation_on_the_switch_is_refused(self):
        self.start()
        self.switch.lags = [0, 0, 0, 0, 1, 1, 0, 0]
        with self.assertLogs("dragoman.tplink", "INFO") as logs:
            self.assertIs(self.apply({**same(), 2: access(3)}), False)
        self.assertIn("ports [5, 6] are in a link aggregation: take them out on the switch first", "\n".join(logs.output))
        self.assertEqual(self.switch.changes, [])

    def test_a_port_without_an_untagged_vlan_is_refused(self):
        self.start()
        self.assertIs(self.apply({**same(), 2: {"@1": "exclude"}}), False)
        self.assertEqual(self.switch.changes, [])

    def test_a_change_that_does_not_stick_is_undone_and_not_saved(self):
        self.start(drop={"vlanPvidSet.cgi"})
        before = copy.deepcopy(self.switch.run)
        self.assertIs(self.apply({**same(), 3: access(3)}), False)
        self.assertEqual((self.switch.run, self.switch.saves), (before, 0))

    def test_a_push_that_breaks_off_is_undone_and_not_saved(self):
        for n in (1, 2, 3):
            with self.subTest(n):
                self.start(break_on=n)
                before = copy.deepcopy(self.switch.run)
                self.assertIs(self.apply({**same(), 3: access(2), 8: {}}), False)
                self.assertEqual((self.switch.run, self.switch.saves), (before, 0))
                self.assertFalse(self.switch.open)

    def test_a_vlan_change_without_an_answer_is_looked_up(self):
        self.start(mute=True, cookies=True)
        with mock.patch.object(tplink, "TIMEOUT", 0.3):
            self.assertIs(self.apply({**same(), 3: access(2), 8: {}}), True)     # makes VLAN 120
            self.assertEqual((self.switch.run["vlans"][120][1], self.switch.run["pvids"][2]), (0x4, 120))
            self.assertEqual((self.switch.run, self.switch.saves), (self.switch.flash, 1))
            self.assertIs(self.apply(same()), True)                              # and deletes it
        self.assertNotIn(120, self.switch.run["vlans"])
        self.assertEqual((self.switch.run, self.switch.saves), (self.switch.flash, 2))
        self.assertTrue(all(not ports for ports in self.switch.lost), self.switch.lost)
        self.assertEqual(len(self.switch.changes), len({str(c) for c in self.switch.changes}))   # nothing sent twice
        self.assertEqual(self.switch.referers, {"qvlanSet.cgi": "Vlan8021QRpm.htm", "vlanPvidSet.cgi": "Vlan8021QPvidRpm.htm"})

    def test_only_the_first_vlan_change_without_an_answer_is_waited_for_long(self):
        self.start(mute=True)
        waits = []

        class Connection(http.client.HTTPConnection):
            def request(self, method, url, *args, **kw):
                waits.append((url[1:].partition("?")[0], self.timeout))
                super().request(method, url, *args, **kw)

        with mock.patch.object(tplink, "TIMEOUT", 0.6), mock.patch.object(tplink, "SILENT", 0.2), \
                mock.patch.object(tplink.http.client, "HTTPConnection", Connection):
            self.assertIs(self.apply({**same(), 3: access(2), 8: {}}), True)
            self.assertIs(self.apply(same()), True)
        vlans = [t for page, t in waits if page == "qvlanSet.cgi"]
        self.assertGreater(len(vlans), 2)
        self.assertEqual(vlans, [0.6] + [0.2] * (len(vlans) - 1))                    # the next push remembers it too
        self.assertEqual({t for page, t in waits if page != "qvlanSet.cgi"}, {0.6})
        self.assertEqual((self.switch.run, self.switch.saves), (self.switch.flash, 2))

    def test_a_change_that_is_lost_is_undone_after_the_short_wait_too(self):
        self.start(mute=True)
        with mock.patch.object(tplink, "TIMEOUT", 0.3), mock.patch.object(tplink, "SILENT", 0.2):
            self.assertIs(self.apply({**same(), 3: access(2)}), True)
            before = copy.deepcopy(self.switch.run)
            self.switch.drop.add("qvlanSet.cgi")
            self.assertIs(self.apply(same()), False)
        self.assertEqual((self.switch.run, self.switch.flash, self.switch.saves), (before, before, 1))

    def test_no_answer_and_no_change_is_undone_and_not_saved(self):
        self.start(mute=True, drop={"qvlanSet.cgi"})
        before = copy.deepcopy(self.switch.run)
        with mock.patch.object(tplink, "TIMEOUT", 0.3):
            self.assertIs(self.apply({**same(), 3: access(3)}), False)
        self.assertEqual((self.switch.run, self.switch.saves, len(self.switch.changes)), (before, 0, 1))

    def test_no_answer_and_a_later_failure_is_undone(self):
        self.start(mute=True, drop={"vlanPvidSet.cgi"})
        before = copy.deepcopy(self.switch.run)
        with mock.patch.object(tplink, "TIMEOUT", 0.3):
            self.assertIs(self.apply({**same(), 3: access(3)}), False)
        self.assertEqual((self.switch.run, self.switch.saves), (before, 0))

    def test_a_failed_save_is_tried_again(self):
        self.start()
        real = self.b.web._request
        self.b.web._request = lambda m, p, f=None: "" if p == "/savingconfig.cgi" else real(m, p, f)
        self.assertIsNone(self.apply({**same(), 3: access(3)}))
        self.assertNotEqual(self.switch.run, self.switch.flash)
        self.b.web._request = real
        self.assertIs(self.apply({**same(), 3: access(3)}), True)
        self.assertEqual(self.switch.run, self.switch.flash)

    # --- read-only
    def read_only(self, **kw):
        b = self.start(read_only="1", **kw)
        asked, real = [], tplink.Web._request

        def spy(web, method, path, form=None):
            asked.append((method, path))
            return real(web, method, path, form)
        p = mock.patch.object(tplink.Web, "_request", spy)
        p.start()
        self.addCleanup(p.stop)
        return b, asked

    def test_read_only_never_changes_the_switch(self):
        for first in ("hold", "apply"):
            with self.subTest(first):
                b, asked = self.read_only(first=first)   # TPLINK_APPLY=1: refused by the settings check, ignored here
                before = copy.deepcopy(self.switch.run)
                b.tick()
                self.assertEqual(len(b.table()), 8)
                b.adopted()
                for want in (same(), {i: {**access(3), "status": "disabled"} for i in range(1, 9)}):
                    self.assertIs(self.apply(want), True)
                    b._check_t = b._read_t = 0
                    b.tick()   # the drift check
                for cmd in backend.COMMANDS:
                    b.command({"cmd": cmd, "port": 1, "mac": "02:00:00:00:00:01"})
                self.assertRaises(AssertionError, b.push, None, None)
                self.assertEqual((self.switch.changes, self.switch.saves, self.switch.run), ([], 0, before))
                self.assertLessEqual(set(asked), tplink.READING)
                self.assertEqual(b.capabilities()["switch_caps"]["vlan_caps"], 0)

    def test_read_only_refuses_what_a_write_would_send(self):
        b, asked = self.read_only()
        with b.web.visit() as get:
            for page, query in (("qvlanSet.cgi", {"vid": 5}), ("vlanPvidSet.cgi", {"pbm": 1, "pvid": 5}),
                                ("port_setting.cgi", {"portid": 1}), ("PortSettingRpm.htm", {"state": 0})):
                self.assertRaisesRegex(AssertionError, "READ_ONLY", get, page, **query)
            self.assertRaisesRegex(AssertionError, "READ_ONLY", get, "savingconfig.cgi", {"action_op": "save"})
        self.assertEqual(asked, [("POST", "/logon.cgi"), ("GET", "/Logout.htm")])
        self.assertEqual(self.switch.changes, [])

    def test_read_only_answers_the_controller_when_the_switch_does_not(self):
        b, _ = self.read_only(password="other")
        self.assertIs(self.apply(same()), True)

    def test_settings(self):
        env = {"DEVICE_BACKEND": "tplink", "DEVICE_MAC": "02:00:00:00:00:01", "TPLINK_HOST": "192.0.2.1",
               "TPLINK_USER": "admin", "TPLINK_PW": "x", "STATE_DIR": tempfile.gettempdir()}
        self.assertIn("TPLINK_UPLINK", settings.validate(env)[0][0])
        self.assertEqual(settings.validate({**env, "TPLINK_UPLINK": "8"})[0], [])
        self.assertEqual(settings.validate({**env, "TPLINK_UPLINK": "8", "TPLINK_PROTECT": "3,5-7"})[0], [])
        self.assertIn("TPLINK_PROTECT", settings.validate({**env, "TPLINK_UPLINK": "8", "TPLINK_PROTECT": "7-3"})[0][0])

        self.assertIn("TPLINK_READ_ONLY", settings.validate({**env, "TPLINK_UPLINK": "8", "TPLINK_READ_ONLY": "1", "TPLINK_APPLY": "1"})[0][0])
        self.assertEqual(settings.validate({**env, "TPLINK_UPLINK": "8", "TPLINK_READ_ONLY": "1"})[0], [])

if __name__ == "__main__":
    unittest.main()
