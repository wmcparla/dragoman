"""The Netgear GS308Ev4 backend (agent/netgear_web.py, docs/netgear_web.md), against a small web server that answers as the switch
does: a login with the page's number mixed in, a session cookie, a page that leads to the login for anything asked without one, and a
logout that closes the connection. The pages are from a real GS308Ev4 on V1.0.1.3, cut down to the lines with data."""
import http.server
import os
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

import tests.util
import netgear_web
import portcfg
import seed
import settings
from tests.test_portcfg import cfg

PAGES = {}
for name in ("dashboard", "portStatistics", "vlan"):
    with open(os.path.join(tests.util.ROOT, "tests", "fixtures", "netgear_web", f"{name}.cgi")) as page:
        PAGES[f"/{name}.cgi"] = page.read()
LOGIN = ("<form action='/login.cgi'><div class='pwdErrStyle'>%s</div><input type=hidden id='rand' value='1297427084' disabled></form>"
         "<p>If logging in for the first time, use the password on the label.</p>")
LOCKED = "Your account is temporarily locked. Try again in @5@ minutes."
FULL = "The maximum number of sessions has been reached. Wait a few minutes and then try again."
OUT = '<html><script>\n\ttop.location.href = "/login.cgi";\n</script></html>'
ENV = {"DEVICE_BACKEND": "netgear_web", "DEVICE_MAC": "74:83:c2:00:00:33", "NETGEAR_WEB_HOST": "192.0.2.9", "NETGEAR_WEB_PW": "s3cret",
       "NETGEAR_WEB_UPLINK": "8"}


class Switch(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.pages, self.notice, self.seen, self.users = dict(PAGES), "", [], 0
        self.wanted = netgear_web.digest("secret123", "1297427084")
        self.forgets = False      # ends every login at once
        self.full, self.login = False, LOGIN      # too many users; the login page


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, cookie=None):
        self.send_response(200)
        if cookie:
            self.send_header("Set-Cookie", f"SID={cookie};PATH=/;HttpOnly")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):
        s, form = self.server, urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        s.seen.append(f"POST {self.path}")
        if self.path == "/logout.cgi":
            s.users -= self.headers.get("Cookie") == "SID=abc`\\d"
            self.close_connection = True      # no answer, as the switch does
            return
        if s.full or form["password"] != [s.wanted]:      # said in this answer only, not on the page read after it
            return self.answer(LOGIN % (FULL if s.full else "Invalid Password"))
        s.users += 1
        self.answer("<html></html>", "abc`\\d")

    def do_GET(self):
        s = self.server
        s.seen.append(f"GET {self.path}")
        if self.path == "/login.cgi":
            return self.answer(s.login % s.notice)
        inside = s.users and not s.forgets and self.headers.get("Cookie") == "SID=abc`\\d"
        body = s.pages.get(self.path) if inside else OUT
        if body is None:
            self.close_connection = True
            return None
        return self.answer(body)


class NetgearWeb(unittest.TestCase):
    def setUp(self):
        self.switch = Switch()
        threading.Thread(target=self.switch.serve_forever, daemon=True).start()
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        self.backend = self.make()

    def make(self, **more):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {**ENV, "NETGEAR_WEB_HOST": "127.0.0.1", "NETGEAR_WEB_PORT": str(self.switch.server_port), "NETGEAR_WEB_PW": "secret123", **more}
        with mock.patch.dict(os.environ, env):
            return netgear_web.NetgearWebBackend(tmp.name)

    def change(self, page, old, new):
        self.assertIn(old, self.switch.pages[page])
        self.switch.pages[page] = self.switch.pages[page].replace(old, new, 1)

    def test_digest(self):
        self.assertEqual(netgear_web.digest("ab", "1234"), netgear_web.hashlib.md5(b"a1b234").hexdigest())
        self.assertEqual(netgear_web.digest("abcd", "12"), netgear_web.hashlib.md5(b"a1b2cd").hexdigest())

    def test_port_table(self):
        with self.assertLogs("dragoman.netgear_web", "INFO") as log:
            self.backend.tick()
        self.assertIn("is a GS308Ev4 on firmware V1.0.1.3 with 8 ports", log.output[0])
        rows = self.backend.table()
        self.assertEqual([r["up"] for r in rows], [False, True, False, False, False, True, True, True])
        self.assertEqual([r["speed"] for r in rows], [0, 1000, 0, 0, 0, 1000, 1000, 1000])
        self.assertEqual([r["name"] for r in rows], ["Port 1", "Port 2", "Port 3", "Port 4", "Port 5", "server1", "server2", "Uplink"])
        self.assertTrue(all(r["enable"] and r["full_duplex"] for r in rows))
        self.assertEqual([r["port_idx"] for r in rows if r["is_uplink"]], [8])
        # Over 4 GB: the upper half counts too.
        self.assertEqual((rows[1]["rx_bytes"], rows[1]["tx_bytes"], rows[1]["rx_errors"]), ((8 << 32) + 4115373121, (8 << 32) + 886836743, 0))
        self.assertNotIn("rx_packets", rows[1])
        self.assertEqual((self.backend.system(), self.backend.lldp()), ({}, []))
        self.assertFalse(self.backend.offline())

    def test_a_port_that_is_off_or_slow(self):
        page = netgear_web.Page('<li class="list_item index_li"><span>AVAILABLE</span><input class="port" value="1">'
                                '<input class="portName" value="disabled"><span>Auto</span><input class="LinkedSpeed" value="100M half"></li>'
                                '<li class="list_item index_li"><span>DISABLED</span><input class="port" value="2">'
                                '<input class="LinkedSpeed" value="No Speed"></li>')
        rows = netgear_web.table(netgear_web.ports_of(page), [{}, {}])
        self.assertEqual([(r["enable"], r["up"], r["speed"], r["full_duplex"]) for r in rows], [(True, True, 100, False), (False, False, 0, True)])

    def test_vlans(self):
        live = self.backend.read_config()
        self.assertEqual({i: p.native for i, p in live.ports.items()}, {1: 30, 2: 20, 3: 30, 4: 30, 5: 30, 6: None, 7: None, 8: None})
        self.assertEqual({i for i, p in live.ports.items() if p.tagged == portcfg.ALL}, {6, 7, 8})
        self.assertEqual(live.vlans, {1, 10, 20, 30, 40, 50})
        self.assertEqual((live.ports[1].name, live.ports[6].name), (None, "server1"))

    def test_other_vlan_modes(self):
        self.change("/vlan.cgi", "id='vlanMod' value=\"3\"", "id='vlanMod' value=\"0\"")
        live = self.backend.read_config()
        self.assertEqual((live.ports[8].native, live.ports[8].tagged, live.vlans), (1, frozenset(), {1}))
        self.change("/vlan.cgi", "id='vlanMod' value=\"0\"", "id='vlanMod' value=\"4\"")
        with self.assertRaisesRegex(ValueError, "Advanced 802.1Q VLAN"):
            self.backend.read_config()

    def test_vlans_are_claimed_only_when_asked_for(self):
        nets = {1: "n1", 10: "n10", 20: "n20", 30: "n30", 40: "n40", 50: "n50"}
        for on, caps, seeded in (("0", 0, {1, 2, 3, 4, 5}), ("1", 6, set(range(1, 9)))):
            with self.subTest(on):
                backend, self.switch.seen = self.make(NETGEAR_WEB_SHOW_VLANS=on), []
                self.assertEqual(backend.capabilities()["switch_caps"]["vlan_caps"], caps)
                backend.seeder, puts = seed.Seeder(mock.Mock(), "74:83:c2:00:00:33"), []
                backend.seeder.c.device.return_value = {"_id": "d1", "adopted": True}
                backend.seeder.c.networks.return_value = nets
                backend.seeder.c.update_device.side_effect = lambda _, body: puts.append(body)
                self.assertIs(backend.apply(cfg()), True)
                ports = {o["port_idx"]: o for o in puts[0]["port_overrides"]}
                self.assertEqual(set(ports), seeded)
                self.assertEqual((ports[1]["native_networkconf_id"], ports[1]["tagged_vlan_mgmt"]), ("n30", "block_all"))
                if on == "1":
                    self.assertEqual((ports[8]["forward"], ports[8]["native_networkconf_id"], ports[8]["tagged_vlan_mgmt"]), ("customize", "", "auto"))
                self.assertEqual({p for p in self.switch.seen if p.startswith("POST")}, {"POST /login.cgi", "POST /logout.cgi"})
        self.assertEqual(netgear_web.NetgearWebBackend.features, {"device-ssh"})

    def test_a_config_is_only_compared(self):
        for mode in ("3", "4"):       # 4 is a mode that is not read
            self.switch.pages["/vlan.cgi"] = PAGES["/vlan.cgi"].replace("id='vlanMod' value=\"3\"", f"id='vlanMod' value=\"{mode}\"")
            backend, self.switch.seen = self.make(), []
            self.assertIs(backend.apply(cfg()), True)
            self.assertEqual({p for p in self.switch.seen if p.startswith("POST")}, {"POST /login.cgi", "POST /logout.cgi"})
        with self.assertLogs("dragoman.switch", "INFO") as log:
            self.make().apply(cfg())
        self.assertIn("note about 127.0.0.1: the switch is in the VLAN mode Advanced 802.1Q VLAN", "".join(log.output))
        with self.assertRaises(AssertionError):
            backend.push(None, None)

    def test_only_reads(self):
        for method, path in (("POST", "/dashboard.cgi"), ("POST", "/vlan.cgi"), ("GET", "/device_reboot.cgi"), ("POST", "/switch_name.cgi")):
            with self.assertRaises(AssertionError):
                self.backend.web._request(method, path)
        self.assertEqual(self.switch.seen, [])

    def test_logs_out(self):
        self.backend.read_state()
        self.assertEqual(self.switch.seen, ["GET /login.cgi", "POST /login.cgi", "GET /dashboard.cgi", "GET /portStatistics.cgi", "POST /logout.cgi"])
        self.assertEqual((self.switch.users, self.backend.web.cookie), (0, None))
        del self.switch.pages["/portStatistics.cgi"]      # no answer: it still logs out
        with self.assertRaises(OSError):
            self.backend.read_state()
        self.assertEqual(self.switch.users, 0)

    def refused(self, words, sent):
        """One visit that fails with these words, and whether it sent the password."""
        self.switch.seen = []
        with self.assertRaisesRegex(PermissionError, words):
            self.backend.read_state()
        self.assertEqual(self.switch.seen, ["GET /login.cgi"] + ["POST /login.cgi"] * sent)

    def later(self, seconds):
        """The clock `seconds` on, for the wait after a login."""
        self.backend.web.until -= seconds

    def test_a_refused_login_is_not_repeated_at_once(self):
        self.switch.wanted = "another"
        self.refused("Invalid Password", sent=True)
        self.later(netgear_web.REFUSED - 5)
        self.switch.seen = []
        with self.assertRaisesRegex(PermissionError, "tried again"):
            self.backend.read_state()
        self.assertEqual(self.switch.seen, [])

    def test_a_locked_login_gets_no_password(self):
        self.switch.notice = LOCKED
        self.refused("temporarily locked", sent=False)
        self.later(netgear_web.REFUSED)
        self.refused("temporarily locked", sent=False)
        self.switch.notice = ""
        self.later(netgear_web.REFUSED)
        self.assertEqual(len(self.backend.read_state()[0]), 8)

    def test_somebody_elses_wrong_password_does_not_stop_the_agent(self):
        self.switch.notice = "Invalid Password"
        self.assertEqual(len(self.backend.read_state()[0]), 8)

    def test_too_many_users_is_tried_again_soon(self):
        self.switch.full = True
        self.refused("maximum number of sessions", sent=True)
        self.later(netgear_web.FULL)
        with mock.patch.object(self.switch, "login", "<div class='pwdErrStyle'>%s</div>"):      # the page without its form
            self.switch.notice = FULL
            self.refused("maximum number of sessions", sent=False)
        self.switch.full = False           # the notice still there, with the form: it tries
        self.later(netgear_web.FULL)
        self.assertEqual(len(self.backend.read_state()[0]), 8)
        self.assertLess(netgear_web.FULL, netgear_web.REFUSED)

    def test_a_login_the_switch_ends(self):
        self.switch.forgets = True
        with self.assertRaisesRegex(OSError, "ended the login"):
            self.backend.read_state()

    def test_pages_of_another_shape(self):
        for page, old, new in (("/portStatistics.cgi", '<input type="hidden" value="0">', ""), ("/portStatistics.cgi", 'value="8"', 'value="x"'),
                               ("/dashboard.cgi", 'class="port" value="3"', 'class="port" value="4"'),
                               ("/dashboard.cgi", 'value="1000M full"', 'value="fast"'), ("/dashboard.cgi", 'id="prctName"', 'id="other"')):
            with self.subTest(new=new):
                self.switch.pages = dict(PAGES)
                self.change(page, old, new)
                with self.assertRaises(ValueError):
                    self.make().read_state()
        for old, new in (("<li pot-mod='Access' name-3='port0'", "<li name-3='port0'"), (">30 - MGMT<", ">MGMT<"), ("pot-mod='Trunk'", "pot-mod='Other'")):
            with self.subTest(new=new):
                self.switch.pages = dict(PAGES)
                self.change("/vlan.cgi", old, new)
                with self.assertRaises(ValueError):
                    self.backend.read_config()

    def test_an_uplink_the_switch_does_not_have(self):
        with self.assertRaisesRegex(ValueError, "NETGEAR_WEB_UPLINK names port 9"):
            self.make(NETGEAR_WEB_UPLINK="9").read_state()

    def test_settings(self):
        self.assertEqual(settings.validate(ENV), ([], []))
        for name in ("NETGEAR_WEB_HOST", "NETGEAR_WEB_PW", "NETGEAR_WEB_UPLINK"):
            errors = settings.validate({k: v for k, v in ENV.items() if k != name})[0]
            self.assertEqual(len(errors), 1, errors)
            self.assertIn(name, errors[0])


if __name__ == "__main__":
    unittest.main()
