"""The web page (agent/web.py, docs/web.md) as a browser, a stranger on the network and another website meet it: every test goes over HTTP."""
import http.client
import io
import json
import os
import re
import socket
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util
import discover
import envfile
import facts
import live
import polled
import settings
import supervise
import web
import webauth
import wizard

SECRET, PAGE, KEY = "s3cret-switch", "correct horse", "s3cret-controller"
FILE = (f"# mine\nDEVICE_BACKEND=tplink\nDEVICE_MAC=74:83:c2:00:00:31\nDEVICE_HOSTNAME=rack\nINFORM_URL=http://192.0.2.1:8080/inform\nTPLINK_HOST=192.0.2.7\nTPLINK_USER=admin\n"
        f"TPLINK_PW={SECRET}\nTPLINK_UPLINK=8\nTPLINK_PROTECT=7\nTPLINK_APPLY=0\nCONTROLLER_URL=https://192.0.2.1\nCONTROLLER_API_KEY={KEY}\n")
CHEAP = {"n": 1 << 4, "r": 8, "p": 1}


class Case(unittest.TestCase):
    file = FILE
    base = {}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        if self.file:
            self.put("switch.env", self.file)
        for what in (mock.patch.object(webauth, "COST", CHEAP), mock.patch("sys.stdout", io.StringIO()), mock.patch.object(web.check, "reach", lambda *a, **k: None)):
            what.start()
            self.addCleanup(what.stop)
        self.restarts = []
        self.boss = supervise.Supervisor({"STATE_DIR": self.dir, **self.base})
        self.boss.state, self.boss.since = "running", time.time() - 999
        self.boss.restart = lambda once=None: self.restarts.append(once or {})
        self.server = web.start(self.boss, 0, "127.0.0.1")
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.app, self.jar = self.server.RequestHandlerClass.app, None

    def put(self, name, text):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))

    def get(self, name="switch.env"):
        with open(os.path.join(self.dir, name)) as fh:
            return fh.read()

    def raw(self, method, path, body=None, headers=None, drop=()):
        """(status, headers, text), sent as the page would, but for what `headers` and `drop` change."""
        host = f"127.0.0.1:{self.port}"
        out = {"Host": host, **({"Origin": f"http://{host}", "Content-Type": "application/json"} if method == "POST" else {}), **({"Cookie": self.jar} if self.jar else {}), **(headers or {})}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            data = None if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
            if data is not None and "Content-Length" not in out:
                out["Content-Length"] = str(len(data))
            for k, v in out.items():
                if k not in drop:
                    c.putheader(k, v)
            c.endheaders(data)
            r = c.getresponse()
            text = r.read().decode()
            self.assertNotIn("s3cret", text + str(r.getheaders()))            # never, whatever was asked
            return r.status, r.headers, text
        finally:
            c.close()

    def ask(self, path, body=None, **more):
        status, headers, text = self.raw("GET" if body is None else "POST", path, body, **more)
        if set_ := headers.get("Set-Cookie"):
            self.jar = set_.partition(";")[0]
        return status, json.loads(text)

    def login(self):
        self.app.auth.set(PAGE)
        self.assertEqual(self.ask("/api/login", {"password": PAGE})[0], 200)


CHANGING = {"/api/settings": {"values": {"DEVICE_HOSTNAME": "mine"}}, "/api/changes": {"do": "off"}, "/api/restart": {}, "/api/forget": {}}


class Stranger(Case):
    """Somebody on the same network, without the password."""

    def test_sees_how_it_is_doing_and_no_secret(self):
        self.boss.lines.extend([f"logging in with {SECRET}", "DEVICE_PASSWORD=another", f"key {KEY} used", "enable_pw: shown", "port 3: native 30, wanted 1"])
        self.app.auth.set(PAGE)
        status, state = self.ask("/api/state")
        self.assertEqual((status, state["phase"], state["name"], state["known"]), (200, "run", "rack", False))
        lines = self.ask("/api/log")[1]["lines"][1:]
        self.assertEqual(lines, ["logging in with (hidden)", "DEVICE_PASSWORD=(hidden)", "key (hidden) used", "enable_pw: (hidden)", "port 3: native 30, wanted 1"])

    def test_cannot_change_or_read_settings(self):
        self.app.auth.set(PAGE)
        self.put("state.json", {"adopted": True})
        self.assertEqual(self.raw("GET", "/api/settings")[0], 401)
        for path, body in CHANGING.items():
            for cookie in (None, "dragoman_0=x", f"dragoman_{self.port}=", f"dragoman_{self.port}=None"):
                self.jar = cookie
                self.assertEqual(self.raw("POST", path, body)[0], 401, path)
        self.assertEqual((self.get(), self.restarts, os.path.exists(os.path.join(self.dir, "state.json"))), (FILE, [], True))

    def test_cannot_set_up_again(self):
        for body in ({"do": "start", "kind": "tplink"}, {"do": "finish", "password": "stranger danger"}):
            self.assertEqual(self.raw("POST", "/api/setup", body)[0], 409)
        self.assertFalse(self.app.auth.has_password())

    def test_gets_nothing_but_the_four_files(self):
        for path in ("/../switch.env", "/web.py", "/%2e%2e/switch.env", "//etc/passwd", "/state/switch.env", "/index.html", "/api/", "/api/login"):
            self.assertEqual(self.raw("GET", path)[0], 404, path)
        for path in web.FILES:
            self.assertEqual(self.raw("GET", path)[0], 200)

    def test_has_to_wait_after_a_few_wrong_passwords_whoever_asks(self):
        self.app.auth.set(PAGE)
        got = [self.raw("POST", "/api/login", {"password": f"guess {i}"})[0] for i in range(webauth.FREE)]
        self.assertEqual(got, [403] * webauth.FREE)
        status, headers, _ = self.raw("POST", "/api/login", {"password": PAGE})       # the right one has to wait as well: nothing is said of it
        self.assertEqual(status, 429)
        self.assertTrue(int(headers["Retry-After"]) >= 1)
        self.assertEqual(self.raw("POST", "/api/password", {"switch": SECRET, "new": "another one"})[0], 429)     # the other door counts too
        self.app.auth.until = 0
        self.assertEqual(self.raw("POST", "/api/login", {"password": PAGE})[0], 200)
        self.assertEqual(self.app.auth.wrong, 0)

    def test_many_guesses_at_a_time_are_not_more_guesses(self):
        self.app.auth.set(PAGE)
        got = []
        threads = [threading.Thread(target=lambda: got.append(self.raw("POST", "/api/login", {"password": "guess"})[0])) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((got.count(403), got.count(429)), (webauth.FREE, 20 - webauth.FREE))

    def test_odd_passwords(self):
        self.app.auth.set(PAGE)
        for odd in (None, 5, "", [PAGE], {"a": 1}, "x" * 5000, "\ud800", "\0"):
            self.app.auth.wrong = self.app.auth.until = 0
            self.assertEqual(self.raw("POST", "/api/login", {"password": odd})[0], 403, repr(odd)[:20])

    def test_no_password_file_lets_nobody_in(self):
        self.assertEqual(self.raw("POST", "/api/login", {"password": ""})[0], 403)
        self.put("web.json", "{}")
        self.assertEqual(self.raw("POST", "/api/login", {"password": ""})[0], 403)

    def test_odd_requests(self):
        for body in (b"[1", b"[]", b"null", b'"x"', b"\xff", b"[" * 60000):
            self.assertEqual(self.raw("POST", "/api/login", body)[0], 400)
        for headers in ({"Content-Length": "9999999"}, {"Content-Length": "-1"}, {"Content-Length": "70000"}, {"Transfer-Encoding": "chunked"}):
            self.assertEqual(self.raw("POST", "/api/login", b"{}", headers)[0], 413)
        self.assertEqual(self.raw("PUT", "/api/login", b"{}")[0], 501)

    def test_slow_ones_do_not_keep_others_out_for_long(self):
        with mock.patch.object(web.Handler, "timeout", 1):
            open_ = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(web.THREADS + 5)]
            time.sleep(2)
            self.assertEqual(self.raw("GET", "/api/log")[0], 200)
            for s in open_:
                s.close()


class OtherSites(Case):
    """A page from elsewhere, open in the browser of somebody who is logged in here."""

    def test_a_request_that_does_not_come_from_the_page(self):
        self.login()
        for headers, drop in (({"Origin": "http://evil.example"}, ()), ({"Origin": "null"}, ()), ({}, ("Origin",)), ({"Origin": f"http://127.0.0.1:{self.port + 1}"}, ()),
                              ({"Origin": f"http://127.0.0.1:{self.port}.evil.example"}, ()), ({"Sec-Fetch-Site": "cross-site"}, ()), ({"Sec-Fetch-Site": "same-site"}, ())):
            for path, body in {**CHANGING, "/api/login": {"password": PAGE}, "/api/setup": {"do": "start"}, "/api/test": {"do": "stop"}}.items():
                self.assertEqual(self.raw("POST", path, body, headers, drop)[0], 403, (path, headers))
        self.assertEqual((self.get(), self.restarts), (FILE, []))

    def test_a_form_cannot_be_sent_here(self):
        self.login()
        for kind in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", ""):
            self.assertEqual(self.raw("POST", "/api/restart", b"{}", {"Content-Type": kind})[0], 415)

    def test_their_name_for_this_computer(self):
        """DNS rebinding: to the browser their page and this one are then the same."""
        self.login()
        for host in ("evil.example", f"evil.example:{self.port}", "127.0.0.1.evil.example", "", "a b", "x@127.0.0.1", "evil.lan.example", "[::1", "1.2.3.4.5"):
            for path in ("/", "/api/state", "/api/settings"):
                self.assertEqual(self.raw("GET", path, headers={"Host": host})[0], 403, (host, path))
            self.assertEqual(self.raw("POST", "/api/restart", {}, {"Host": host, "Origin": f"http://{host}"})[0], 403, host)
        self.assertEqual(self.restarts, [])

    def test_two_names_or_none(self):
        for lines in ("", "Host: 127.0.0.1\r\nHost: evil.example\r\n"):
            with socket.create_connection(("127.0.0.1", self.port), 5) as s:
                s.sendall(f"GET /api/state HTTP/1.1\r\n{lines}\r\n".encode())
                self.assertIn(b" 403 ", s.recv(4096).split(b"\r\n")[0])

    def test_names_that_are_this_networks_own(self):
        for host in ("192.168.1.5:8480", "nas", "nas:8480", "nas.local", "tower.lan:8480", "localhost:8480", "[fd00::5]:8480", "nas.home.arpa", "NAS.Local"):
            self.assertEqual(self.raw("GET", "/api/state", headers={"Host": host})[0], 200, host)

    def test_what_the_browser_is_told(self):
        for path in ("/", "/app.js", "/api/state", "/nothing"):
            headers = self.raw("GET", path)[1]
            policy = headers["Content-Security-Policy"]
            self.assertIn("default-src 'none'", policy)
            self.assertIn("frame-ancestors 'none'", policy)
            self.assertNotIn("unsafe", policy)
            self.assertEqual((headers["X-Content-Type-Options"], headers["Cache-Control"]), ("nosniff", "no-store"))
            self.assertIsNone(headers["Access-Control-Allow-Origin"])
        self.assertIsNone(self.raw("GET", "/", headers={"Origin": "http://evil.example"})[1]["Access-Control-Allow-Origin"])

    def test_the_cookie_is_for_this_page_alone(self):
        self.app.auth.set(PAGE)
        cookie = self.raw("POST", "/api/login", {"password": PAGE})[1]["Set-Cookie"]
        for words in (f"dragoman_{self.port}=", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(words, cookie)


class ByName(Case):
    base = {"WEB_HOSTS": "switch.example.com"}

    def test_a_name_for_a_reverse_proxy(self):
        self.assertEqual(self.raw("GET", "/api/state", headers={"Host": "switch.example.com"})[0], 200)
        self.assertEqual(self.raw("POST", "/api/test", {"do": "stop"}, {"Host": "switch.example.com", "Origin": "https://switch.example.com"})[0], 200)
        self.assertEqual(self.raw("GET", "/api/state", headers={"Host": "x.switch.example.com"})[0], 403)


class Owner(Case):
    def test_the_session_ends(self):
        self.login()
        self.assertEqual(self.ask("/api/state")[1]["known"], True)
        old = self.jar
        self.ask("/api/logout", {})
        self.jar = old
        self.assertEqual(self.raw("POST", "/api/restart", {})[0], 401)
        self.login()
        self.app.auth.sessions = {t: time.monotonic() - 1 for t in self.app.auth.sessions}
        self.assertEqual(self.raw("POST", "/api/restart", {})[0], 401)

    def test_a_new_password_ends_the_sessions_of_the_old(self):
        self.login()
        old = self.jar
        self.assertEqual(self.ask("/api/password", {"switch": SECRET, "new": "another one"})[0], 200)
        self.assertEqual(self.raw("POST", "/api/restart", {})[0], 200)
        self.jar = old
        self.assertEqual(self.raw("POST", "/api/restart", {})[0], 401)

    def test_how_the_password_is_kept(self):
        self.login()
        self.assertNotIn(PAGE, self.get("web.json"))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "web.json")).st_mode), 0o600)
        one = self.get("web.json")
        self.app.auth.set(PAGE)
        self.assertNotEqual(one, self.get("web.json"))       # salted

    def test_settings_are_shown_without_secrets_and_saved(self):
        self.login()
        rows = {r["name"]: r for r in self.ask("/api/settings")[1]["rows"]}
        self.assertEqual((rows["TPLINK_PW"]["set"], rows["TPLINK_PW"]["value"], rows["TPLINK_HOST"]["value"], rows["TPLINK_APPLY"]["choices"]), (True, None, "192.0.2.7", ["0", "1"]))
        for name in ("CISCO_PW", "STATE_DIR", "WEB_PORT", "DEVICE_BACKEND", "SWITCH_HOST"):
            self.assertNotIn(name, rows)
        self.assertEqual(self.ask("/api/settings", {"values": {"DEVICE_HOSTNAME": "attic", "TPLINK_PW": "s3cret-new", "CONTROLLER_API_KEY": None, "CONTROLLER_URL": None}}), (200, {}))
        env = envfile.parse(self.get())[0]
        self.assertEqual((env["DEVICE_HOSTNAME"], env["TPLINK_PW"], "CONTROLLER_API_KEY" in env, "CONTROLLER_URL" in env), ("attic", "s3cret-new", False, False))
        self.assertTrue(self.get().startswith("# mine\n"))
        self.assertEqual((self.restarts, stat.S_IMODE(os.stat(os.path.join(self.dir, "switch.env")).st_mode)), ([{}], 0o600))

    def test_settings_that_are_refused(self):
        self.login()
        for values, word in (({"TPLINK_UPLINK": "eight"}, "TPLINK_UPLINK"), ({"DEVICE_BACKEND": "sim"}, "not a setting"), ({"CISCO_PW": "x"}, "not a setting"), ({"STATE_DIR": "/"}, "not a setting"),
                             ({"DEVICE_HOSTNAME": "a\nTPLINK_APPLY=1"}, "line break"), ({"DEVICE_HOSTNAME": 5}, "not a setting"), ({}, "Nothing"), ({"TPLINK_PW": None}, "TPLINK_PW"),
                             ({"TPLINK_UPLINK": None, "TPLINK_APPLY": "1"}, "TPLINK_UPLINK")):
            status, got = self.ask("/api/settings", {"values": values})
            self.assertEqual(status, 400, values)
            self.assertIn(word, got["error"])
        self.assertEqual((self.get(), self.restarts), (FILE, []))

    def test_a_saved_password_goes_to_no_other_address(self):
        self.login()
        for values, word in (({"TPLINK_HOST": "192.0.2.66"}, "TPLINK_PW"), ({"CONTROLLER_URL": "https://192.0.2.66"}, "CONTROLLER_API_KEY")):
            status, got = self.ask("/api/settings", {"values": values})
            self.assertEqual(status, 400)
            self.assertIn(f"enter {word} again", got["error"])
        self.assertEqual(self.ask("/api/settings", {"values": {"TPLINK_HOST": "192.0.2.66", "TPLINK_PW": "s3cret-again"}})[0], 200)

    def test_restart_and_a_new_certificate(self):
        self.put("switch.env", "DEVICE_BACKEND=edgeswitch\nEDGESWITCH_HOST=192.0.2.7\nEDGESWITCH_USER=u\nEDGESWITCH_PW=s3cret\n")
        self.login()
        self.ask("/api/restart", {})
        self.ask("/api/restart", {"repin": True})
        self.assertEqual(self.restarts, [{}, {"EDGESWITCH_REPIN": "1"}])

    def test_the_adoption_started_over(self):
        self.login()
        self.put("state.json", {"adopted": True})
        for _ in range(2):
            self.assertEqual(self.ask("/api/forget", {})[0], 200)
        self.assertEqual((os.path.exists(os.path.join(self.dir, "state.json")), len(self.restarts)), (False, 2))


class Forgotten(Case):
    """The switch's password stands in for a forgotten one, or for the first one of a container set up before it had a page."""

    def test_with_the_switchs_password(self):
        state = self.ask("/api/state")[1]
        self.assertEqual((state["password"], state["proof"]), (False, True))
        self.assertEqual(self.ask("/api/password", {"switch": "wrong", "new": "another one"})[0], 403)
        self.assertEqual(self.ask("/api/password", {"switch": SECRET, "new": "short"})[0], 400)
        self.assertFalse(self.app.auth.has_password())
        self.assertEqual(self.ask("/api/password", {"switch": SECRET, "new": "another one"})[0], 200)
        self.assertEqual(self.ask("/api/restart", {})[0], 200)

    def test_cisco_read_community_is_hidden_but_not_proof(self):
        self.put("switch.env", f"DEVICE_BACKEND=cisco\nCISCO_HOST=192.0.2.7\nCISCO_USER=admin\nCISCO_PW={SECRET}\n"
                               "CISCO_READ=snmp\nCISCO_SNMP_COMMUNITY=s3cret-reader\nCISCO_PORTS=Gi1/0/1-24\n")
        self.assertEqual(self.ask("/api/password", {"switch": "s3cret-reader", "new": PAGE})[0], 403)
        self.assertEqual(self.ask("/api/password", {"switch": SECRET, "new": PAGE})[0], 200)
        rows = {r["name"]: r for r in self.ask("/api/settings")[1]["rows"]}
        self.assertIsNone(rows["CISCO_SNMP_COMMUNITY"]["value"])
        status, got = self.ask("/api/settings", {"values": {"CISCO_HOST": "192.0.2.8", "CISCO_PW": "s3cret-new"}})
        self.assertEqual(status, 400)
        self.assertIn("CISCO_SNMP_COMMUNITY", got["error"])

    def test_what_proves_nothing(self):
        """An open community, or none: only somebody who can delete web.json gets to choose a new password."""
        for file in ("DEVICE_BACKEND=snmp\nSNMP_HOST=192.0.2.7\nSNMP_COMMUNITY=public\n", "DEVICE_BACKEND=swos_full\nSWOS_HOST=192.0.2.7\nSWOS_USER=admin\nSWOS_PW=\n"):
            self.put("switch.env", file)
            self.app.auth.set(PAGE)
            self.assertFalse(self.ask("/api/state")[1]["proof"])
            for given in ("public", "", None):
                status, got = self.ask("/api/password", {"switch": given, "new": "another one"})
                self.assertEqual(status, 400)
                self.assertIn("web.json", got["error"])
            os.remove(os.path.join(self.dir, "web.json"))
            self.assertEqual(self.ask("/api/password", {"new": "another one"})[0], 200)


class OnTheContainer(Case):
    """As Unraid does it: the switch is named on the container, and there is no settings file."""
    file = None
    base = {"SWITCH_TYPE": "tplink", "SWITCH_HOST": "192.0.2.7", "SWITCH_USER": "admin", "SWITCH_PASSWORD": SECRET, "SWITCH_UPLINK": "8", "DEVICE_MAC": "74:83:c2:00:00:31", "INFORM_URL": "http://192.0.2.1:8080/inform"}

    def test_it_is_set_up_and_what_the_container_sets_stays(self):
        self.assertEqual(self.ask("/api/state")[1]["phase"], "run")
        self.assertEqual(self.ask("/api/password", {"switch": SECRET, "new": PAGE})[0], 200)
        rows = {r["name"]: r["from"] for r in self.ask("/api/settings")[1]["rows"]}
        self.assertEqual((rows["TPLINK_HOST"], rows["INFORM_URL"], rows["TPLINK_APPLY"]), ("container", "container", ""))
        status, got = self.ask("/api/settings", {"values": {"TPLINK_UPLINK": "3"}})
        self.assertEqual(status, 400)
        self.assertIn("on the container itself", got["error"])
        self.put("state.json", {"adopted": True})
        self.put(polled.PENDING, {"time": time.time(), "held": False, "differs": [], "refused": []})
        self.assertEqual(self.ask("/api/changes", {"do": "on", "through_uplink": True, "backup": True}), (200, {}))
        self.assertEqual(self.get(), "TPLINK_APPLY=1\n")
        env = {**self.base, "STATE_DIR": self.dir}
        settings.check_or_exit(env, out=io.StringIO())
        self.assertEqual((env["TPLINK_APPLY"], env["TPLINK_PW"]), ("1", SECRET))


class Changes(Case):
    ON = {"do": "on", "through_uplink": True, "agreed": True, "backup": True, "differs": []}

    def setUp(self):
        super().setUp()
        self.login()
        self.put("state.json", {"adopted": True})
        self.pending()

    def pending(self, *differs, **more):
        self.put(polled.PENDING, {"time": time.time(), "held": False, "differs": differs, "refused": [], **more})

    def refused(self, body, word):
        status, got = self.ask("/api/changes", body)
        self.assertEqual(status, 400, got)
        self.assertIn(word, got["error"])
        self.assertEqual((self.get(), self.restarts), (FILE, []))

    def test_on_and_off(self):
        self.assertEqual(self.ask("/api/changes", self.ON), (200, {}))
        self.assertIn("TPLINK_APPLY=1\n", self.get())
        self.assertTrue(self.ask("/api/state")[1]["changes"]["on"])
        self.assertEqual(self.ask("/api/changes", {"do": "off"}), (200, {}))
        self.assertEqual((self.get(), len(self.restarts)), (FILE, 2))

    def test_it_says_when_the_switch_does_not_save(self):
        self.assertEqual(self.ask("/api/state")[1]["changes"]["unsaved"], "")
        self.put("switch.env", "DEVICE_BACKEND=edgeswitch\nEDGESWITCH_HOST=192.0.2.7\nEDGESWITCH_USER=u\nEDGESWITCH_PW=s3cret\nEDGESWITCH_SAVE=0\n")
        self.assertEqual(self.ask("/api/state")[1]["changes"]["unsaved"], "EDGESWITCH_SAVE")

    def test_this_computers_own_port_is_protected(self):
        self.refused({**self.ON, "through_uplink": False}, "plugged into")
        self.refused({**self.ON, "through_uplink": False, "port": "3"}, "plugged into")
        self.assertEqual(self.ask("/api/changes", {**self.ON, "through_uplink": False, "port": 3})[0], 200)
        self.assertEqual(envfile.parse(self.get())[0]["TPLINK_PROTECT"], "7,3")

    def test_what_was_agreed_to_is_what_happens(self):
        self.pending("port 3: native 30, wanted 1")
        differs = self.ask("/api/state")[1]["changes"]["pending"]["differs"]
        self.assertEqual(differs, ["port 3: untagged VLAN 30; UniFi wants 1"])
        self.refused({**self.ON, "agreed": False, "differs": differs}, "not confirmed")
        self.refused(self.ON, "not confirmed")
        self.pending("port 3: native 30, wanted 1", "port 4: enabled True, wanted False")          # since the page was opened
        self.refused({**self.ON, "differs": differs}, "not confirmed")
        self.assertEqual(self.ask("/api/changes", {**self.ON, "differs": self.ask("/api/state")[1]["changes"]["pending"]["differs"]})[0], 200)

    def test_what_is_not_known_has_to_be_accepted(self):
        self.pending(time=1)
        self.refused({**self.ON, "agreed": False, "differs": None}, "not confirmed")
        self.assertEqual(self.ask("/api/changes", {**self.ON, "differs": None})[0], 200)

    def test_what_has_to_come_first(self):
        self.refused({**self.ON, "backup": False}, "backup")
        self.refused({"do": "everything"}, "no such step")
        self.put("state.json", {"adopted": False})
        self.refused(self.ON, "hasn't adopted")

    def test_only_shown_goes_to_a_dry_run_first(self):
        self.put("switch.env", FILE + "TPLINK_READ_ONLY=1\n")
        self.assertEqual(self.ask("/api/changes", self.ON)[0], 400)
        self.assertEqual(self.ask("/api/changes", {"do": "dry"})[0], 200)
        self.assertIn("TPLINK_READ_ONLY=0\n", self.get())

    def test_a_switch_that_cannot_be_changed(self):
        self.put("switch.env", "DEVICE_BACKEND=snmp\nSNMP_HOST=192.0.2.7\nSNMP_COMMUNITY=s3cret\n")
        self.assertFalse(self.ask("/api/state")[1]["changes"]["can"])
        self.assertEqual(self.ask("/api/changes", self.ON)[0], 400)


class Looking(Case):
    def beat(self, **more):
        self.put("heartbeat", {"time": time.time(), "inform": "HTTP 200", "last_answered": 1, "problem": None, "switch": None, **more})

    def state(self):
        self.app._look = None
        return self.ask("/api/state")[1]

    def test_what_to_do_is_for_the_page(self):
        """Nobody here has a terminal."""
        self.put("state.json", {"adopted": True})

        def wrong():
            self.put("switch.env", FILE.replace("TPLINK_APPLY=0", "TPLINK_APPLY=maybe"))
        ways = [lambda: self.beat(), wrong, lambda: self.beat(switch="login refused"), lambda: self.beat(problem="pin REFUSED: x", switch="certificate"), lambda: self.beat(inform="no answer"),
                lambda: self.beat(inform="HTTP 400"), lambda: self.beat(time=5), lambda: self.put("state.json", "{}"), lambda: self.put("switch.env", FILE + "TPLINK_READ_ONLY=1\n"),
                lambda: self.put(polled.PENDING, {"time": time.time(), "held": False, "differs": ["port 3: native 30, wanted 1"]})]
        for state in ("running", "waiting", "stopped"):
            self.boss.state = state
            for way in ways:
                self.put("switch.env", FILE)
                self.beat()
                way()
                got = self.state()["check"]
                self.assertTrue(got["lines"])
                self.assertNotRegex(json.dumps([got, self.ask("/api/state")[1]["test"]]), r"docker|compose|python |\.py\b|terminal|\.json|INFORM_URL")
        self.assertNotRegex(" ".join(web.check.PAGE.values()), r"docker|compose|python |\.py\b|_REPIN")

    def test_an_agent_that_ended_says_why(self):
        self.boss.state, self.boss.errors = "waiting", [f"the switch refused {SECRET}"]
        lines = self.state()["check"]["lines"]
        self.assertEqual(lines[0], ["bad", "the switch refused (hidden)"])
        self.assertIn("try again by itself", lines[1][1])

    def test_it_is_starting(self):
        self.boss.since = time.time()
        self.assertEqual([k for k, _ in self.state()["check"]["lines"]], ["note"])

    def test_the_switch_is_not_asked_by_every_look(self):
        self.beat()
        with mock.patch.object(web.check, "reach", side_effect=lambda *a, **k: None) as reach:
            for _ in range(5):
                self.ask("/api/state")
        self.assertLessEqual(reach.call_count, 2)

    def test_broken_files(self):
        for name in ("heartbeat", "state.json", polled.PENDING, "device.json", live.PORTS, live.CONFIG, "guided.json", facts.NAME):
            for text in ("[1", "[]", "5", '{"time": "x"}'):
                self.put(name, text)
                self.assertEqual(self.ask("/api/state")[0], 200, (name, text))

    def test_the_report(self):
        self.assertEqual(self.ask("/api/report", {})[0], 400)
        self.put(facts.NAME, {"switch": ["TL-SG108PE", "1.0"], "version": "0.30.0", "backend": "tplink", "shown_as": "USL8LP", "options": [], "adopted": True, "ports": [["GE", 1000, 1]],
                              "readings": {"traffic": True}, "clean": 9000, "problems": 0, "changes": {"VLANs of a port, without a link": 1}, "applies": True, "counts": True})
        self.put("guided.json", {"switch": ["TL-SG108PE", "1.0"], "name": "worked", "vlan": "worked", "back": "no"})
        status, got = self.ask("/api/report", {"controller": "10.6.109", "right": "yes <b>", "odd": ""})
        self.assertEqual(status, 200)
        for words in ("10.6.109", "yes <b>", "the port's name: read back from the switch as right", "both put back: did not arrive"):
            self.assertIn(words, got["text"])
        self.assertTrue(got["link"].startswith("https://github.com/wmcparla/dragoman/issues/new?"))
        self.put("guided.json", {"switch": ["TL-SG108PE", "1.1"], "name": "worked"})            # on other firmware
        self.assertNotIn("Guided test", self.ask("/api/report", {})[1]["text"])


class Setup(Case):
    """Setup over HTTP, with what the switch and the controller say made up (webprobe.py is in test_wizard.py)."""
    file = None
    kind = "tplink"

    def setUp(self):
        super().setUp()
        self.said, self.asked = {}, []
        ports = [{"n": n, "name": f"Port {n}", "speed": 1000 if n < 3 else 0, "up": n < 3, "clients": 1} for n in range(1, 9)]
        self.answers = {"read": {"uplink": 1, "model": "US-8", "list": "", "ports": ports}, "controller": {"unifi": True, "web": {"url": "https://192.0.2.1", "console": True, "name": "Home", "pin": "ab" * 32}}}

        def probe(ask):
            self.asked.append(json.loads(json.dumps(ask)))
            got = self.said.pop(ask["do"], None) or dict(self.answers.get(ask["do"]) or {})
            if "error" in got:
                return got
            if ask["do"] == "read":
                wizard.onboard.credentials(ask["env"], ask["user"], ask["password"], ask["enable"])
                with open(os.path.join(ask["folder"], discover.NAME), "w") as fh:
                    json.dump({"host": "192.0.2.7", "kind": self.kind, "switch": "", "settings": {"DEVICE_MAC": "74:83:c2:00:00:31", "DEVICE_MODEL": "US8", "DEVICE_MODEL_DISPLAY": "US-8", "DEVICE_SYSID": "1"}}, fh)
                got["env"] = {**ask["env"], "DEVICE_HOSTNAME": "tplink"}
            if ask["do"] == "copy" and "sites" not in got:
                got = {"given": ask["given"], "missing": [30]}
            return got
        p = mock.patch.object(wizard, "probe", probe)
        p.start()
        self.addCleanup(p.stop)
        self.id = None

    def step(self, what, **more):
        status, got = self.ask("/api/setup", {"do": what, "id": self.id, **more})
        self.id = got.get("id", self.id)
        return status, got

    def all_but_the_last(self, copy=True):
        for what, more in (("start", {"kind": self.kind}), ("address", {"host": "192.0.2.7"}), ("login", {"user": "admin", "password": SECRET}), ("uplink", {"port": 1}), ("controller", {"address": "192.0.2.1"}),
                           *([("copy", {"key": KEY})] if copy else [])):
            status, got = self.step(what, **more)
            self.assertEqual((status, got.get("error")), (200, None), what)

    def test_from_nothing_to_a_container_that_starts(self):
        self.assertEqual(self.ask("/api/state")[1]["phase"], "setup")
        self.all_but_the_last()
        self.assertEqual(os.listdir(self.dir), [os.path.basename(self.app.wizard.dir)])       # nothing is kept yet
        status, got = self.step("finish", password=PAGE, copy=True)
        self.assertEqual((status, got), (200, {}))
        self.assertEqual(sorted(os.listdir(self.dir)), ["device.json", "switch.env", "web.json"])
        for name in ("switch.env", "web.json"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, name)).st_mode), 0o600, name)
        env = {"STATE_DIR": self.dir}
        settings.check_or_exit(env, out=io.StringIO())
        self.assertEqual((env["TPLINK_PW"], env["TPLINK_UPLINK"], env["TPLINK_APPLY"], env["INFORM_URL"], env["CONTROLLER_API_KEY"]), (SECRET, "1", "0", "http://192.0.2.1:8080/inform", KEY))
        self.assertEqual(self.restarts, [{}])
        self.assertTrue(self.ask("/api/state")[1]["known"])            # who set it up is logged in
        self.assertEqual(self.step("start", kind=self.kind)[0], 409)

    def test_the_port_a_controller_beside_it_logs_in_on(self):
        """On one Docker network the controller adopts over SSH on port 22; where the container may not listen there, on another."""
        for can, set_, want in ((True, None, False), (False, None, True), (False, "2022", False)):
            self.setUp()
            self.app.wizard.container = {"DEVICE_SSH_PORT": set_} if set_ else {}
            with mock.patch.object(wizard, "port_22", lambda: can):
                self.all_but_the_last()
                self.assertEqual(self.step("finish", password=PAGE)[0], 200)
            self.assertEqual("DEVICE_SSH_PORT=2222\n" in self.get(), want)

    def test_nothing_is_copied_without_a_yes(self):
        self.all_but_the_last()
        self.step("finish", password=PAGE, copy=False)
        self.assertNotIn("CONTROLLER_", self.get())

    def test_the_steps_in_order(self):
        self.assertEqual(self.step("login", user="a", password="b")[0], 400)
        self.step("start", kind=self.kind)
        for what, more in (("login", {"user": "a", "password": "b"}), ("uplink", {"port": 1}), ("controller", {"address": "192.0.2.1"}), ("copy", {"key": "k"}), ("finish", {"password": PAGE})):
            self.assertEqual(self.step(what, **more)[0], 400, what)
        self.assertEqual(os.path.exists(os.path.join(self.dir, "switch.env")), False)

    def test_only_who_began_goes_on(self):
        self.all_but_the_last()
        mine, self.id = self.id, "guess"
        self.assertEqual(self.step("finish", password="stranger danger")[0], 400)
        self.assertEqual(self.ask("/api/setup", {"do": "finish", "password": "stranger danger"})[0], 400)
        self.step("start", kind=self.kind)                  # somebody else begins again: the first one is told, and its passwords are gone
        self.id = mine
        self.assertIn("has ended", self.step("finish", password=PAGE)[1]["error"])
        self.assertIsNone(self.app.wizard.env)

    def test_one_that_nobody_finishes_is_forgotten(self):
        self.all_but_the_last()
        self.app.wizard.begun -= wizard.LASTS + 1
        self.assertIn("has ended", self.step("finish", password=PAGE)[1]["error"])
        self.ask("/api/state")
        self.assertEqual((self.app.wizard.env, self.app.wizard.copied, os.listdir(self.dir)), (None, {}, []))

    def test_wrong_answers(self):
        self.step("start", kind=self.kind)
        for what, more in (("address", {"host": "-oProxyCommand=x"}), ("address", {"host": "192.0.2.300"}), ("address", {"host": 5}), ("address", {})):
            self.assertEqual(self.step(what, **more)[0], 400)
        self.step("address", host="192.0.2.7")
        for more in ({"user": "", "password": "x"}, {"user": "a", "password": ""}, {"user": "a", "password": " x"}, {"user": "a", "password": "x\nTPLINK_APPLY=1"}):
            self.assertEqual(self.step("login", **more)[0], 400)
        self.step("login", user="a", password=SECRET)
        for port in (0, 9, "1", None, True):
            self.assertEqual(self.step("uplink", port=port)[0], 400)
        self.assertEqual(self.step("ports", ports="1-4")[0], 400)           # this kind has no such list
        self.assertEqual(self.ask("/api/setup", {"do": "start", "kind": "sim"})[0], 400)

    def test_a_refused_login_can_be_given_again_and_is_not_repeated(self):
        self.step("start", kind=self.kind)
        self.step("address", host="192.0.2.7")
        self.said["read"] = {"error": f"the switch refuses {SECRET}"}
        status, got = self.step("login", user="a", password=SECRET)
        self.assertEqual((status, got["error"]), (200, "the switch refuses (hidden)"))
        self.assertEqual(self.step("uplink", port=1)[0], 400)
        self.assertIn("ports", self.step("login", user="a", password="other")[1])

    def test_a_controller_that_does_not_answer_yet(self):
        self.step("start", kind=self.kind), self.step("address", host="192.0.2.7"), self.step("login", user="a", password=SECRET), self.step("uplink", port=1)
        for said, word in (({"error": "no route"}, "Nothing answers"), ({"unifi": False, "web": None}, "does not look like")):
            self.said["controller"] = dict(said)
            self.assertIn(word, self.step("controller", address="192.0.2.1")[1]["error"])
            self.said["controller"] = dict(said)
            self.assertNotIn("error", self.step("controller", address="192.0.2.1", anyway=True)[1])

    def test_several_sites(self):
        self.all_but_the_last(copy=False)
        self.said["copy"] = {"sites": [["default", "Home"], ["abc", "Shop"]]}
        self.assertEqual(len(self.step("copy", key=KEY)[1]["sites"]), 2)
        self.assertEqual(self.app.wizard.copied, {})
        self.assertEqual(self.step("copy", key=KEY, site="abc")[1]["missing"], [30])
        self.step("finish", password=PAGE, copy=True)
        self.assertIn("CONTROLLER_SITE=abc\n", self.get())

    def test_a_weak_password_for_the_page(self):
        self.all_but_the_last()
        self.assertEqual(self.step("finish", password="short")[0], 400)
        self.assertEqual(self.step("finish")[0], 400)
        self.assertFalse(self.boss.chosen())

    def test_an_earlier_switch_keeps_its_mac(self):
        """UniFi knows the switch by it."""
        self.put("device.json", {"host": "h", "kind": "tplink", "switch": "", "settings": {"DEVICE_MAC": "74:83:c2:11:11:11"}})
        self.step("start", kind=self.kind)
        self.step("address", host="192.0.2.7")
        self.assertEqual(os.listdir(self.app.wizard.dir), ["device.json"])

    def test_what_a_stopped_setup_left_is_cleared(self):
        os.mkdir(os.path.join(self.dir, ".setup-old"))
        wizard.Wizard(self.dir, {})
        self.assertEqual(os.listdir(self.dir), [])


class SetupBesideTheContainersOwn(Setup):
    """Some settings are on the container already."""
    base = {"INFORM_URL": "http://192.0.2.9:8080/inform", "SWITCH_TYPE": "file"}

    def test_from_nothing_to_a_container_that_starts(self):
        self.all_but_the_last()
        status, got = self.step("finish", password=PAGE)
        self.assertEqual(status, 400)
        self.assertIn("INFORM_URL", got["error"])
        self.assertFalse(self.app.auth.has_password())
        self.step("controller", address="192.0.2.9")
        self.assertEqual(self.step("finish", password=PAGE)[0], 200)

    test_nothing_is_copied_without_a_yes = test_several_sites = test_the_port_a_controller_beside_it_logs_in_on = None


class Files(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(tests.util.ROOT, "agent", "web", name)) as fh:
            return fh.read()

    def test_text_is_never_html(self):
        self.assertNotRegex(self.read("app.js"), r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function|DOMParser|srcdoc")

    def test_words_can_be_read_on_their_colour(self):
        """4.5 to 1 (WCAG AA), for every pair of text and background in style.css."""
        colour = dict(re.findall(r"--([a-z-]+): (#[0-9a-f]{6})", self.read("style.css")), white="#ffffff")

        def light(name):
            parts = [int(colour[name][i:i + 2], 16) / 255 for i in (1, 3, 5)]
            return sum(w * (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4) for w, c in zip((0.2126, 0.7152, 0.0722), parts))
        for text, back in (("ink", "page"), ("ink", "card"), ("ink", "blue-pale"), ("ink", "todo-pale"), ("quiet", "page"), ("quiet", "card"), ("quiet", "line"), ("blue-text", "card"), ("blue-text", "page"),
                           ("blue-text", "blue-pale"), ("todo", "card"), ("white", "blue-text"), ("white", "navy"), ("on-navy", "navy"), ("white", "hole")):
            a, b = sorted((light(text), light(back)))
            self.assertGreaterEqual((b + 0.05) / (a + 0.05), 4.5, (text, back))

    def test_it_says_whose_it_is_not(self):
        self.assertIn("not affiliated with or endorsed by Ubiquiti", self.read("index.html"))

    def test_nothing_from_elsewhere(self):
        html = self.read("index.html")
        self.assertEqual(re.findall(r'(?:src|href)="([^"]+)"', html), ["/icon.svg", "/style.css", "/app.js"])
        self.assertNotRegex(html, r"<style|style=|<script>|onclick")
        self.assertNotRegex(self.read("style.css"), r"url\(|@import")
        self.assertEqual(set(re.findall(r"https?://[a-z.]+", self.read("app.js"))) - {"https://github.com"}, set())

    def test_the_image_has_every_file(self):
        with open(os.path.join(tests.util.ROOT, "agent", "Dockerfile")) as fh:
            docker = fh.read()
        for name in os.listdir(os.path.join(tests.util.ROOT, "agent", "web")):
            self.assertIn(f"web/{name}", docker)
            self.assertIn(f"/{name}" if name != "index.html" else "/", web.FILES)
        self.assertIn('CMD ["python", "supervise.py"]', docker)


if __name__ == "__main__":
    unittest.main()
