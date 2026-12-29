"""Reading with the Horaco backend (agent/horaco.py, docs/horaco.md); writing is in test_horaco_write.py. The fixtures are pages of the vendors' own firmware (V1.9.1,
V200.1.16 and, for hybrid ports, V200.2.5) run in the rtl51 emulator, without their scripts and styles and with made-up
addresses. The switch is a small web server that serves them and asks for a login as each generation does."""
import contextlib
import http.server
import os
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

import tests.util  # noqa: F401  (puts agent/ on the path)
import horaco
import polled
from tests.test_portcfg import cfg

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "horaco")
FILES = {"info.cgi": "info", "port.cgi": "port", horaco.STATS: "stats", horaco.VLANS: "vlans", horaco.PVIDS: "pvids",
         horaco.TRUNKS: "trunks", horaco.MACS: "macs"}
TO_LOGIN = '<script>\nwindow.top.location.replace("/login.cgi");\n</script>'
LOGIN_FORM = '<form name="login" action="login.cgi"><input type="hidden" name="Response" value=""></form>'
TOKEN = "f6fdffe48c908deb0f4c3bd36c032e72"   # MD5 of adminadmin
IN_TRUNK = "in the link aggregation Trunk1, which the agent does not manage"


def text(name):
    with open(os.path.join(HERE, f"{name}.html"), encoding="utf-8") as fh:
        return fh.read()


def page(name):
    return horaco.Page(text(name))


def config(name, total, groups=None):
    return horaco.config(total, horaco.ports_of(page(f"{name}-port")), page(f"{name}-vlans"), page(f"{name}-pvids"),
                         groups or {})


class Parsing(unittest.TestCase):
    def test_words(self):
        self.assertEqual([horaco.speed(s) for s in ("2500Full", "100Half", "10GFull", "2500M", "10G", "Link Down")],
                         [(2500, True), (100, False), (10000, True), (2500, True), (10000, True), (0, True)])
        self.assertEqual([horaco.count(s) for s in ("123", "0-5", "2-1")], [123, 5, 2 ** 33 + 1])
        self.assertEqual(horaco.members("1-3,6,Trunk1"), {1, 2, 3, 6, "Trunk1"})
        self.assertEqual(horaco.members("-"), set())
        self.assertEqual(horaco.uptime("1Day2Hour3Minute4Second"), 93784)
        self.assertIsNone(horaco.uptime(None))
        for call in (lambda: horaco.members("1-3,x"), lambda: horaco.on("启用")):
            with self.assertRaises(ValueError):
                call()

    def test_ports(self):
        for name in ("v1", "v200"):
            with self.subTest(name):
                port = horaco.ports_of(page(f"{name}-port"))
                self.assertEqual(set(port), {1, 2, 3, 6, 7, 8, 9, "Trunk1"})
                self.assertEqual(port[1], (True, 2500, True))
                self.assertEqual(port[3][0], False)
                self.assertEqual(horaco.trunks(page(f"{name}-trunks")), {"Trunk1": {4, 5}})
                self.assertEqual(horaco.cages(page(f"{name}-port")), {9})
        self.assertEqual(horaco.cages(page("hybrid-port")), {6})   # port 5 is 10G copper: it also offers 5G

    def test_statistics(self):
        self.assertEqual(horaco.stats_of(page("v1-stats"))[2],
                         (True, {"tx_packets": 221, "tx_errors": 0, "rx_packets": 90, "rx_errors": 0}))
        self.assertEqual(horaco.stats_of(page("v200-stats"))[2],
                         (True, {"tx_packets": 90, "rx_packets": 90, "tx_bytes": 7591, "rx_bytes": 6120}))

    def test_mac_table(self):
        got = horaco.macs_of(page("v1-macs"))
        self.assertEqual((len(got[1]), len(got[2])), (1, 45))
        self.assertEqual(got[2][0], {"mac": "02:00:00:00:01:00", "vlan": 10, "static": False, "age": 0})
        self.assertIsNone(horaco.more_macs(text("v1-macs"), 1))
        self.assertEqual(horaco.more_macs(text("v1-macs").replace("id=next disabled", "id=next"), 1), {"cmd": "nextpage"})
        self.assertEqual(len(horaco.macs_of(page("v200-macs"))[2]), 9)
        self.assertEqual(horaco.more_macs(text("v200-macs"), 1), {"pageidx": 2, "cmd": "goto"})
        self.assertIsNone(horaco.more_macs(text("v200-macs"), 5))

    def test_the_switchs_own_mac_address(self):
        """A GT-ST018M on V200.1.8 lists its own address on port "CPU" (issue #230). Any other unknown port is still an error."""
        head = next(r for r in page("v200-macs").rows if "MAC Address" in r)
        cells = {"MAC Address": "02:00:00:00:00:29", "VLAN ID": "1", "Type": "dynamic"}
        for port, fine in (("CPU", True), ("Slot", False)):
            row = "<tr>" + "".join(f"<td>{dict(cells, Port=port).get(h, '1')}</td>" for h in head) + "</tr>"
            got = horaco.Page(text("v200-macs").replace("</body>", f"<table>{row}</table></body>"))
            if fine:
                self.assertEqual(horaco.macs_of(got), horaco.macs_of(page("v200-macs")))
            else:
                self.assertRaises(ValueError, horaco.macs_of, got)

    def test_a_hostile_page(self):
        # Reported by @NurstarK from an AI scan of the source: a range filled the memory, a page of "/<" held the agent for hours.
        for call in (lambda: horaco.members("1-99999999999"), lambda: horaco.members("65"),
                     lambda: horaco.more._numbers("1-99999999999", {}), lambda: horaco.port_type(1, ["1", "Trunk", "", "1", "1-4095"])):
            with self.assertRaisesRegex(ValueError, "over"):
                call()
        self.assertEqual(len(horaco.port_type(1, ["1", "Trunk", "", "1", "1-4094"])[2]), 4094)
        for piece in ("/<", "/ ", "/<a>", "<input ", "<input id=next ", "/<a", "/1<b>"):
            with self.subTest(piece):
                body = piece * (horaco.PAGE_MAX // len(piece))
                start = time.process_time()
                horaco.more_macs(body, 1)
                self.assertLess(time.process_time() - start, 5)

    def test_a_hostile_table(self):
        """A cell in many pieces, and tables that are all rows, cells or odd tags."""
        for piece in ("a<b>", "a&b", "<tr>", "<td>", "<tr><td>", "a", "<", "<a", "</", "<!", "<!--", "&", "&#", "<a b='", "<input checked "):
            with self.subTest(piece):
                body = "<table><tr><td>" + piece * (horaco.PAGE_MAX // len(piece))
                start = time.process_time()
                horaco.Page(body)
                self.assertLess(time.process_time() - start, 5)

    def test_a_hostile_answer_to_a_form(self):
        calls = {"alertmsg=": horaco.said, "id='tipinfo'": horaco.said, "id='tipinfo'>": horaco.said}
        for piece in ("<input ", '<input name="x" ', "<select ", '<select name="x" ', '<select name="x">', '<select name="x"><option value="1"',
                      '<option value="1" ', 'name="x" '):
            calls[piece] = lambda body: horaco.more._field(body, "x")
        for piece, call in calls.items():
            with self.subTest(piece):
                body = '<select name="x">' + piece * (horaco.PAGE_MAX // len(piece))
                start = time.process_time()
                with contextlib.suppress(ValueError):
                    call(body)
                self.assertLess(time.process_time() - start, 5)

    def test_config_v1(self):
        got = config("v1", 9, {"Trunk1": {4, 5}})
        p = got.ports
        self.assertEqual(got.vlans, {1, 10, 20})
        self.assertEqual((p[1].native, p[1].tagged, p[1].odd), (1, {20}, ""))
        self.assertEqual((p[2].native, p[2].tagged, p[2].odd), (10, {20}, "also untagged in VLAN [1]"))
        self.assertEqual((p[3].enabled, p[4].enabled), (False, True))
        self.assertEqual((p[4].native, p[4].odd, p[5].odd), (1, IN_TRUNK, IN_TRUNK))
        self.assertEqual((p[9].native, p[9].tagged), (1, {10, 20}))

    def test_config_v200(self):
        got = config("v200", 9, {"Trunk1": {4, 5}})
        p = got.ports
        self.assertEqual(got.vlans, {1, 10, 20})
        self.assertEqual((p[2].native, p[2].tagged, p[2].odd), (10, set(), ""))
        self.assertEqual((p[3].enabled, p[5].odd), (False, IN_TRUNK))
        self.assertEqual((p[9].native, p[9].tagged, p[9].odd), (1, {10, 20}, ""))
        p = config("hybrid", 6).ports
        self.assertEqual((p[1].native, p[1].tagged, p[1].odd), (1, {20}, ""))

    def test_frame_types(self):
        port = {1: (True, 0, True)}

        def one(static, pvids):
            return horaco.config(1, port, static, horaco.Page(pvids), {}).ports[1]
        old = horaco.Page("<table><tr><th>VLAN<th>VLAN Name<th>Member Ports<th>Tagged Ports<th>Untagged Ports"
                          "<tr><td>1<td><td>1<td>-<td>1<td><tr><td>7<td><td>1<td>1<td>-<td></table>")
        head = "<table><tr><th>Port<th>PVID<th>Accepted Frame Type<tr><td>Port 1<td>"
        self.assertEqual(one(old, head + "1<td>All")[2:4], (1, {7}))
        tag_only = one(old, head + "1<td>Tag-only")
        self.assertEqual((tag_only.native, tag_only.tagged), (None, {7}))
        self.assertIn("untagged frames only", one(old, head + "1<td>Untag-only").odd)
        self.assertIn("PVID 9", one(old, head + "9<td>All").odd)
        new = page("v200-vlans")
        head = ("<table><tr><th>Port<th>Port vlan type<th>Access VLAN<th>Native VLAN<th>Trunk vlan"
                "<tr><td>Port 1<td>{}<td>-<td>{}<td>{}</table>")
        got = one(new, head.format("Hybrid:Tag Only", 1, "Tagged VLAN: 10,20"))
        self.assertEqual((got.native, got.tagged, got.odd), (None, {10, 20}, ""))
        self.assertIn("native VLAN 1", one(new, head.format("Trunk", 1, "10,20")).odd)
        for kind, vlans in (("Private", "1"), ("Hybrid:All", "All of them")):
            with self.subTest(kind), self.assertRaises(ValueError):
                one(new, head.format(kind, 1, vlans))

    def test_vlans_switched_off(self):
        off = horaco.Page(text("v200-vlans").replace(" checked", ""))
        with self.assertRaisesRegex(ValueError, "switched off"):
            horaco.config(9, horaco.ports_of(page("v200-port")), off, page("v200-pvids"), {})

    def test_another_switch(self):
        other = horaco.Page("<html><table><tr><td>Welcome</table></html>")
        for f in (horaco.ports_of, horaco.stats_of, horaco.macs_of):
            with self.subTest(f.__name__), self.assertRaises(ValueError):
                f(other)
        with self.assertRaises(ValueError):
            horaco.config(1, {1: (True, 0, True)}, other, other, {})


class Switch(http.server.HTTPServer):
    """Serves one firmware's pages. V1.x answers a wrong password as it does a right one."""

    def __init__(self, name):
        super().__init__(("127.0.0.1", 0), Handler)
        self.name, self.let_in, self.posts, self.logins, self.broken = name, False, [], 0, set()
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, status=200):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        s, path = self.server, self.path[1:]
        if not s.let_in or self.headers["Cookie"] != f"admin={TOKEN}":
            return self.answer(TO_LOGIN)
        if path not in FILES or path in s.broken or not self.headers["Referer"]:
            return self.answer("", 404)
        self.answer(text(f"{s.name}-{FILES[path]}"))

    def do_POST(self):
        s, path = self.server, self.path[1:]
        form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        if path == "login.cgi":
            s.logins += 1
            s.let_in = (form["username"], form["password"], form["Response"]) == ("admin", "admin", TOKEN)
            return self.answer("<script>window.top.location.replace(\"/\");</script>" if s.let_in or s.name == "v1" else LOGIN_FORM)
        s.posts.append((path, form))
        self.answer(text(f"{s.name}-macs2").replace("/5", "/2") if form.get("cmd") == "goto" else "")


class Backend(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def make(self, name, **env):
        switch = Switch(name)
        self.addCleanup(switch.server_close)
        self.addCleanup(switch.shutdown)
        p = mock.patch.dict(os.environ, {"HORACO_HOST": "127.0.0.1", "HORACO_PORT": str(switch.server_port),
                                         "HORACO_USER": "admin", "HORACO_PW": "admin", **env})
        p.start()
        self.addCleanup(p.stop)
        return switch, horaco.HoracoBackend(self.dir)

    def test_the_port_table(self):
        for name in ("v1", "v200"):
            with self.subTest(name):
                switch, b = self.make(name, HORACO_UPLINK="1")
                with self.assertLogs("dragoman", "INFO") as logs:
                    b.tick()
                rows = b.table()
                self.assertIn("9 ports, SFP+: [9]", "\n".join(logs.output))
                self.assertEqual([(r["up"], r["speed"]) for r in rows[:3]], [(True, 2500), (True, 2500), (False, 0)])
                self.assertEqual((rows[0]["is_uplink"], rows[2]["enable"], rows[8]["media"]), (True, False, "SFP+"))
                self.assertIn("rx_packets", rows[3])       # the aggregation's lowest port has its counters
                self.assertNotIn("rx_packets", rows[4])
                self.assertEqual(switch.logins, 1)

    def test_every_page_of_the_mac_table(self):
        switch, b = self.make("v200")
        b.tick()
        self.assertEqual(b.table()[1]["mac_table_count"], 9 + 4 * 10)   # the server repeats page 2
        self.assertEqual([f for _, f in switch.posts], [{"pageidx": str(n), "cmd": "goto"} for n in (2, 3, 4, 5)])
        with mock.patch.object(horaco, "MAC_PAGES", 2), self.assertLogs("dragoman", "INFO") as logs:
            b._macs()
        self.assertIn("more than 2 pages", logs.output[0])

    def test_read_only_writes_nothing(self):
        for name in ("v1", "v200"):
            with self.subTest(name):
                switch, b = self.make(name, HORACO_READ_ONLY="1")
                b.tick()
                switch.posts.clear()
                with self.assertLogs("dragoman", "INFO") as logs:
                    self.assertTrue(b.apply(cfg({1: {"status": "disabled"}})))
                self.assertIn("port 1", "\n".join(logs.output))
                self.assertEqual(switch.posts, [])
                self.assertFalse(b.apply_enabled)
                self.assertEqual(b.features, {"device-ssh"})

    def test_a_wrong_password(self):
        for name in ("v1", "v200"):
            with self.subTest(name):
                switch, b = self.make(name, HORACO_PW="wrong")
                for _ in range(2):
                    with self.assertRaisesRegex(PermissionError, "refused the login"):
                        b.read_state()
                self.assertEqual(switch.logins, 1)          # not tried again at once
                self.assertIsInstance(PermissionError(), polled.ERRORS)

    def test_a_login_that_ended(self):
        switch, b = self.make("v1")
        b.tick()
        switch.let_in = False
        b.read_config()
        self.assertEqual(switch.logins, 2)

    def test_a_page_that_is_not_there(self):
        switch, b = self.make("v1")
        switch.broken.add(horaco.STATS)
        with self.assertRaisesRegex(OSError, "stats: HTTP 404"):
            b.read_state()

    def test_an_uplink_the_switch_does_not_have(self):
        _, b = self.make("v1", HORACO_UPLINK="10")
        with self.assertRaisesRegex(ValueError, "HORACO_UPLINK=10: the switch has 9 ports"):
            b.read_state()


if __name__ == "__main__":
    unittest.main()
