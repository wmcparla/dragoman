"""An eight-port SG200 over HTTP (docs/sg200.md). Only the fields that matter from the English 1.0.8.3 pages."""

import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
import urllib.parse

from tests import replay, util
import backend
import dragoman
import polled
import settings
import sg200
import sg200_web as web
import webread

CHASSIS = "02:00:00:00:00:ab"
PEER = "02:00:00:00:00:cd"
SOURCE = "02:00:00:00:00:ef"
CLIENT = "02:00:00:00:01:23"
ENV = dict(DEVICE_BACKEND="sg200", DEVICE_MAC="74:83:c2:00:00:37", SG200_HOST="127.0.0.1", SG200_USER="dragoman",
           SG200_CHASSIS=CHASSIS.upper(), SG200_UPLINK="6", SG200_POE="1")
CABLE_MAP = dict(SG200_UPLINK_MAC=PEER, SG200_UPLINK_PORT="19", SG200_UPLINK_SOURCE=SOURCE, SG200_UPLINK_VLAN="4")
FORM = dict(uname="dragoman", pwd2="Example+Only/012=", language_selector="en-US", err_flag="0",
            err_msg="", passpage="nikola_main2.html", failpage="nikola_login.html", submit_flag="0")
PUBLIC = b"sample login page"
SUCCESS = b'top.location.href = "/nikola_main.html";'
SID = "sample-session"


def page(title, fields, extra=""):
    inputs = "".join(f'<INPUT TYPE=hidden NAME={k} VALUE="{v}">' for k, v in {"err_flag": "0", **fields}.items())
    return f"<HTML><TITLE>Cisco - {title}</TITLE>{inputs}{extra}</HTML>".encode()


def pages(model="SG 200-08P"):
    ports, power = {}, {}
    for i in range(1, 9):
        up = i in (2, 6)
        fields = {3: f"g{i}", 6: "Up" if up else "Down", 7: {2: 100, 6: 1000}.get(i, "No Change"),
                  8: "Full" if up else "No Change", 11: "Disable" if i == 7 else "Enable", 12: "Enable"}
        ports.update({f"1.{i-1}.8.v_1_1_{k}": v for k, v in fields.items()})
        if i <= 4:
            fields = {2: f"g{i}", 3: "Enable" if i in (2, 3) else "Disable", 6: "Dot3AF",
                      9: "Class2" if i == 2 else "Class0", 10: "4250" if i == 2 else "",
                      11: 85 if i == 2 else 0, 12: "50.1" if i == 2 else 0,
                      14: {2: "Delivering Power", 3: "Searching"}.get(i, "Disabled")}
            power.update({f"1.{i-1}.4.v_1_1_{k}": v for k, v in fields.items()})
    addresses = [["g6", "4", SOURCE, "g6", "Learned", ""], ["g2", "23", CLIENT, "g2", "Learned", ""], []]
    return {
        "/": PUBLIC, web.LOGIN: SUCCESS, web.LOGOUT: b"logged out",
        web.SUMMARY: page("System Summary", {"v_1_2_8": model, "v_1_4_3": CHASSIS, "v_1_15_2": "1.0.8.3",
                                            "v_1_2_2": "1 days, 1 hours, 2 mins 3 secs"}),
        web.PORTS: page("Port Settings", ports), web.POWER: page("Port Settings", power),
        web.BUDGET: page("Properties", {"v_1_3_1": 32}),
        web.ADDRESSES: page("Dynamic Addresses", {}, f"<script>var arraydata_3_1 = {json.dumps(addresses)};</script>")}


def counters(port):
    counts = {3: 4294967296 + int(port[1:]), 4: 100, 5: 10, 6: 2, 7: 3, 12: 4567, 13: 20, 14: 2, 15: 1}
    return page("Interface", {"v_1_1_3": port, "v_1_23_1": port, **{f"v_1_{k}_1": v for k, v in counts.items()}})


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        s = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        cookie = self.headers.get("Cookie")
        s.requests.append((self.command, self.path, body, cookie))
        status, answer = s.status.get(self.path, 200), s.pages.get(self.path)
        if self.path == web.COUNTERS and answer is None:
            answer = counters(urllib.parse.parse_qs(body)[b"v_1_1_3"][0].decode())
        if s.expire == self.path:
            s.expire, answer = None, b'<input name="uname">'
        self.send_response(status if answer else 404)
        if self.path == web.LOGIN:
            self.send_header("Set-Cookie", f"SID={SID}; Path=/")
            self.send_header("Set-Cookie", "unrelated=cookie")
        if status == 302:
            self.send_header("Location", "/unexpected")
        self.end_headers()
        self.wfile.write(answer or b"")

    do_POST = do_GET


class SwitchTest(unittest.TestCase):
    def setUp(self):
        s = self.switch = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        s.pages, s.requests, s.status, s.expire = pages(), [], {}, None
        threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.folder, "login.json")
        self.login = dict(host=ENV["SG200_HOST"], port=s.server_port, sha256=hashlib.sha256(PUBLIC).hexdigest(),
                          form=urllib.parse.urlencode(FORM))
        self.path.write_text(json.dumps(self.login))
        self.path.chmod(0o600)
        self.enterContext(mock.patch.dict(os.environ, dict(ENV, SG200_PORT=str(s.server_port), SG200_LOGIN_FILE=str(self.path)),
                                          clear=True))
        self.unit = self.make()

    def make(self, **changes):
        with mock.patch.dict(os.environ, changes):
            unit = sg200.SG200Backend(self.folder, mac=ENV["DEVICE_MAC"])
        self.addCleanup(unit.web.logout)
        return unit

    def paths(self):
        return [p for _, p, _, _ in self.switch.requests]

    def test_one_complete_read(self):
        self.unit.tick()
        self.assertFalse(self.unit.offline())
        rows = self.unit.table()
        self.assertEqual(self.unit.chassis, CHASSIS)
        self.assertEqual(self.unit.system(), {"uptime": 90123})
        self.assertEqual([p["name"] for p in rows], [f"GE{i}" for i in range(1, 9)])
        self.assertFalse(rows[6]["enable"])
        self.assertFalse(rows[6]["up"])
        self.assertNotIn("rx_bytes", rows[6])
        self.assertTrue(rows[5]["is_uplink"] and rows[5]["full_duplex"])
        self.assertEqual((rows[5]["speed"], rows[1]["speed"]), (1000, 100))
        self.assertEqual((rows[5]["rx_bytes"], rows[1]["rx_bytes"]), (4294967302, 4294967298))
        self.assertEqual((rows[1]["rx_packets"], rows[1]["tx_packets"], rows[1]["rx_errors"]), (112, 23, 3))
        self.assertNotIn("tx_errors", rows[1])
        self.assertEqual(rows[5]["mac_table"], [])
        self.assertEqual(rows[1]["mac_table"], [{"mac": CLIENT, "vlan": 23, "static": False, "age": 0}])
        self.assertEqual(self.unit.lldp(), [])
        self.assertEqual(self.unit.poe_budget(), 32)
        self.assertEqual(self.unit.poe_ports(), dict.fromkeys(range(1, 5), backend.POE_8023AF))
        self.assertEqual(backend.poe_fields(self.unit, rows), 4.25)
        self.assertEqual(rows[1]["poe_class"], "Class 2")
        self.assertEqual((rows[1]["poe_current"], rows[1]["poe_voltage"]), ("85.00", "50.10"))
        self.assertFalse(rows[2]["poe_good"])
        self.assertEqual([r["poe_mode"] for r in rows[:4]], ["off", "auto", "auto", "off"])
        self.assertFalse(rows[4]["port_poe"])

    def test_requests_and_cookie(self):
        self.unit.read_state()
        self.unit.web.logout()
        calls = self.switch.requests
        self.assertEqual(self.paths(), ["/", "/nikola_login.html", "/SetupSystemSummary.html",
                                        "/PortManagementPortSettingsLayer2.html", "/PoESettingsPortLimit.html",
                                        "/PoEProperties.html", "/AddressTablesDynamicArray.html",
                                        "/StatisticsInterface.html/a1", "/StatisticsInterface.html/a1", "/nikola_main.html"])
        self.assertEqual([m for m, *_ in calls], ["GET", "POST"] + ["GET"] * 5 + ["POST"] * 3)
        self.assertEqual(dict(urllib.parse.parse_qsl(calls[1][2].decode(), keep_blank_values=True)), FORM)
        self.assertEqual([c[3] for c in calls], [None, None] + [f"SID={SID}"] * 7 + [f"SID={SID}; LogOutFlag=5"])
        for i, port in enumerate(("g2", "g6"), 7):
            self.assertEqual(calls[i][2], (f"v_1_1_1=Enable&v_1_1_2=1&v_1_1_3={port}&v_1_23_1={port}&v_1_17_1=No+Refresh"
                                          "&submit_flag=1&submit_target=StatisticsInterface.html&err_flag=0&err_msg=&dbgopt=0").encode())
        self.assertEqual(calls[-1][2], b"err_flag=0&err_msg=&mainpage=nikola_main.html&loginpage=nikola_login.html&submit_flag=8")

    def test_no_power_requests_on_an_08_or_without_the_option(self):
        for model, show in (("SG 200-08", "1"), ("SG 200-08P", "0")):
            with self.subTest(model=model):
                self.switch.pages = pages(model)
                unit = self.make(SG200_POE=show)
                rows, *_ = unit.read_state()
                self.assertEqual(len(rows), 8)
                self.assertEqual((unit.poe_budget(), unit.poe_ports(), unit.poe_status()), (0, {}, {}))
                self.assertNotIn(web.BUDGET, self.paths())
                self.assertNotIn(web.POWER, self.paths())

    def test_cable_map_needs_the_right_source_port_and_vlan(self):
        unit = self.make(**CABLE_MAP)
        peer = [{"chassis_id": PEER.upper(), "is_wired": True, "local_port_idx": 6, "local_port_name": "Port 6",
                 "port_id": "Port 19", "port_descr": ""}]
        self.assertEqual(unit.read_state()[2], peer)
        for wrong in (dict(SG200_UPLINK_SOURCE=PEER), dict(SG200_UPLINK_VLAN="3"), dict(SG200_UPLINK="2")):
            with self.subTest(wrong=wrong):
                other = self.make(**(CABLE_MAP | wrong))
                self.assertEqual(other.read_state()[2], [])
                self.assertIsNone(other.uplink_remote_port)
        self.switch.pages[web.PORTS] = self.switch.pages[web.PORTS].replace(b'VALUE="Up"', b'VALUE="Down"')
        self.assertEqual(unit.read_state()[2], [])
        self.assertIsNone(unit.uplink_remote_port)

    def test_remote_port_follows_the_cable_map_in_the_inform(self):
        unit = self.make(**CABLE_MAP)
        state = {"adopted": True, "inform_url": "http://192.0.2.1:8080/inform"}

        def report(now, stale=False):
            unit._read(now)
            self.assertEqual(unit.table_stale, stale)
            body = dragoman.payload(state, unit, "192.0.2.2")
            interface, = body["if_table"]
            self.assertEqual(interface["name"], body["uplink"])
            return body["lldp_table"], interface

        peers, interface = report(100)
        self.assertEqual(peers[0]["local_port_idx"], 6)
        self.assertEqual(interface["uplink_remote_port"], 19)

        # The source address ages out. Keep the old pair until a complete read succeeds.
        table = self.switch.pages[web.ADDRESSES]
        self.switch.pages[web.ADDRESSES] = table.replace(SOURCE.encode(), CLIENT.encode())
        with mock.patch.dict(self.switch.status, {web.COUNTERS: 500}):
            old_peers, old_interface = report(200, stale=True)
            self.assertEqual(old_peers, peers)
            self.assertEqual(old_interface["uplink_remote_port"], 19)
        peers, interface = report(300)
        self.assertEqual(peers, [])
        self.assertNotIn("uplink_remote_port", interface)

    def test_chassis_firmware_and_model_are_checked_first(self):
        summary = self.switch.pages[web.SUMMARY]
        for wrong in (summary.replace(CHASSIS.encode(), SOURCE.encode()), pages("SF 200E-24P")[web.SUMMARY],
                      summary.replace(b"1.0.8.3", b"1.0.8.4"), summary.replace(b"2 mins", b"60 mins")):
            self.switch.pages[web.SUMMARY] = wrong
            with self.assertRaises(ValueError):
                self.unit.read_state()
        self.assertNotIn(web.PORTS, self.paths())
        self.assertIsNone(self.unit.chassis)

    def test_incomplete_duplicate_and_unknown_fields(self):
        for name, orig, new in [(web.SUMMARY, b"</HTML>", b""), (web.PORTS, b"Port Settings", b"Other"),
                                (web.PORTS, b'VALUE="g2"', b'VALUE="g3"'), (web.PORTS, b'VALUE="Full"', b'VALUE="?"'),
                                (web.ADDRESSES, CLIENT.encode(), b"Unexpected"), (web.ADDRESSES, b"arraydata_3_1", b"x"),
                                (web.ADDRESSES, b'[["g6"', b"[invalid"), (web.ADDRESSES, b"]];", b"]]")]:
            with self.subTest(name=name, orig=orig):
                self.switch.pages = pages()
                old = self.switch.pages[name]
                self.assertIn(orig, old)
                self.switch.pages[name] = old.replace(orig, new)
                with self.assertRaises(ValueError):
                    self.unit.read_state()
        self.assertEqual((self.unit.poe_budget(), self.unit.poe_status()), (0, {}))

    def test_power_it_cannot_read_leaves_out_only_the_power(self):
        for path, orig, new in [(web.POWER, b"Port Settings", b"Other"), (web.POWER, b"Dot3AF", b"Other"),
                                (web.POWER, b"Searching", b"Unknown"), (web.POWER, b'VALUE="4250"', b'VALUE="4.25 W"'),
                                (web.BUDGET, b"v_1_3_1", b"err_flag"), (web.BUDGET, b'VALUE="0"', b'VALUE="1"'),
                                (web.BUDGET, b'VALUE="32"', b'VALUE="-1"')]:
            with self.subTest(path=path, orig=orig):
                self.switch.pages = pages()
                self.unit._read(100)
                self.assertEqual(self.unit.poe_budget(), 32)
                self.assertIn(orig, self.switch.pages[path])
                self.switch.pages[path] = self.switch.pages[path].replace(orig, new)
                with self.assertLogs("dragoman.sg200") as logs:
                    for now in (200, 300):
                        self.unit._read(now)
                self.assertFalse(self.unit.table_stale)
                self.assertEqual(self.unit.table()[1]["rx_bytes"], 4294967298)
                self.assertEqual((self.unit.poe_budget(), self.unit.poe_ports(), self.unit.poe_status()), (0, {}, {}))
                self.assertEqual(len(logs.output), 1)

    def test_a_read_that_takes_too_long_is_not_a_power_problem(self):
        clock = types.SimpleNamespace(monotonic=iter(range(0, 1000, 20)).__next__)   # 20 s a page: the third is the power
        with mock.patch.object(sg200, "time", clock), self.assertNoLogs("dragoman.sg200"), \
                self.assertRaisesRegex(OSError, "too long"):
            self.unit.read_state()
        self.assertNotIn(web.POWER, self.paths())

    def test_addresses_on_a_link_aggregation_are_left_out(self):
        table = self.switch.pages[web.ADDRESSES]
        self.switch.pages[web.ADDRESSES] = table.replace(b'"g2"', b'"LAG1"')
        self.assertNotEqual(self.switch.pages[web.ADDRESSES], table)
        unit = self.make(SG200_UPLINK_MAC=SOURCE, SG200_UPLINK_PORT="19", SG200_UPLINK_VLAN="4")
        with self.assertLogs("dragoman.sg200") as logs:
            for now in (100, 200):
                unit._read(now)
        self.assertFalse(unit.table_stale)
        self.assertEqual([r["mac_table"] for r in unit.table()], [[]] * 8)
        self.assertEqual(len(unit.lldp()), 1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("LAG1", logs.output[0])

    def test_an_address_of_another_type_leaves_out_only_itself(self):
        table = self.switch.pages[web.ADDRESSES]
        self.switch.pages[web.ADDRESSES] = table.replace(b"[[", b'[["g2", "1", "02:00:00:00:00:77", "g2", "Static", ""], [')
        self.assertNotEqual(self.switch.pages[web.ADDRESSES], table)
        with self.assertLogs("dragoman.sg200") as logs:
            for now in (100, 200):
                self.unit._read(now)
        self.assertFalse(self.unit.table_stale)
        self.assertEqual([a["mac"] for a in self.unit.table()[1]["mac_table"]], [CLIENT])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("Static", logs.output[0])

    def test_wrong_counters_do_not_mix_new_power_with_an_old_sample(self):
        self.unit._read(100)
        previous = self.unit.table()
        self.switch.pages[web.BUDGET] = page("Properties", {"v_1_3_1": 16})
        self.switch.pages[web.COUNTERS] = counters("g2")
        self.unit._read(200)
        self.assertTrue(self.unit.table_stale)
        self.assertIs(self.unit.table(), previous)
        self.assertEqual(self.unit.poe_budget(), 32)
        with mock.patch.object(polled.time, "time", return_value=200 + polled.STALE_MAX):
            self.assertTrue(self.unit.offline())
        del self.switch.pages[web.COUNTERS]
        self.unit._read(900)
        self.assertFalse(self.unit.offline())
        self.assertEqual(self.unit.poe_budget(), 16)

    def test_a_failed_first_read_sends_no_inform(self):
        self.switch.status[web.SUMMARY] = 500
        self.unit.tick()
        self.assertTrue(self.unit.offline())
        self.assertFalse(self.unit.table())

    def test_an_expired_session_repeats_the_whole_sample_once(self):
        self.switch.expire = web.COUNTERS
        self.assertEqual(len(self.unit.read_state()[0]), 8)
        self.assertEqual(self.paths().count(web.LOGIN), 2)
        self.assertEqual(self.paths().count(web.SUMMARY), 2)
        self.switch.status[web.PORTS] = 302
        with self.assertRaises(web.Expired):
            self.unit.read_state()
        self.assertEqual(self.paths().count(web.LOGIN), 3)
        self.assertNotIn("/unexpected", self.paths())

    def test_a_refused_login_is_not_repeated_or_logged(self):
        self.switch.pages[web.LOGIN] = FORM["pwd2"].encode()
        with self.assertLogs("dragoman.switch") as logs:
            for now in (100, 200):
                self.unit._read(now)
        self.assertEqual(self.paths(), ["/", web.LOGIN])
        for secret in (SID, FORM["pwd2"]):
            self.assertNotIn(secret, str(logs.output))

    def test_a_refused_login_is_tried_again_after_ten_minutes(self):
        now = 1000
        with mock.patch("time.monotonic", side_effect=lambda: now):
            self.switch.pages[web.LOGIN] = b"too many sessions"
            with self.assertRaises(PermissionError):
                self.unit.read_state()
            self.switch.pages[web.LOGIN] = SUCCESS
            now = 1599
            with self.assertRaises(PermissionError):
                self.unit.read_state()
            self.assertEqual(self.paths(), ["/", web.LOGIN])
            now = 1600
            self.assertEqual(len(self.unit.read_state()[0]), 8)

    def test_a_switch_that_is_not_ready_has_not_refused_the_login(self):
        for status in (404, 408, 503):
            with self.subTest(status=status):
                self.switch.status[web.LOGIN] = status
                with self.assertRaisesRegex(OSError, f"HTTP {status}"):
                    self.unit.read_state()
                self.switch.status.clear()
                self.assertEqual(len(self.unit.read_state()[0]), 8)
                self.unit.web.logout()

    def test_a_failed_read_ends_the_session(self):
        self.unit.read_state()
        summary = self.switch.pages[web.SUMMARY]
        self.switch.pages[web.SUMMARY] = b'<html><script>top.location.href = "/nikola_login.html"</script></html>'
        with self.assertRaises(ValueError):
            self.unit.read_state()
        self.assertEqual(self.paths()[-1], web.LOGOUT)
        self.switch.pages[web.SUMMARY] = summary
        self.assertEqual(len(self.unit.read_state()[0]), 8)
        self.assertEqual(self.paths().count(web.LOGIN), 2)

    def test_a_changed_or_redirecting_login_page_gets_no_secret(self):
        self.switch.pages["/"] = b"changed"
        with self.assertRaisesRegex(OSError, "page changed"):
            self.unit.read_state()
        self.switch.status["/"] = 302
        with self.assertRaises(OSError):
            self.unit.read_state()
        self.assertEqual(self.paths(), ["/", "/"])

    def test_maximum_answer(self):
        with mock.patch.object(web, "MAX_PAGE", 100), self.assertRaises(webread.AnswerTooBig):
            self.unit.read_state()
        self.assertEqual(self.paths()[-2:], [web.SUMMARY, web.LOGOUT])

    def test_only_status_requests_and_selectors(self):
        self.unit.web.login()
        for path, port in (("/other", None), (web.LOGIN, None), (web.LOGOUT, None), (web.PORTS, "g1"),
                           (web.COUNTERS, None), (web.COUNTERS, "g9"), (web.COUNTERS, "g1&extra=1")):
            with self.subTest(path=path, port=port), self.assertRaises(ValueError):
                self.unit.web.page(path, port)
        with self.assertRaises(ValueError):
            web.public("127.0.0.1", self.switch.server_port, web.PORTS)
        for path, args in (("/other", {}), (web.POWER, {"login": b"bad"}), (web.LOGOUT, {}),
                           (web.COUNTERS, {"cookie": "SID=test", "counter": "g0"})):
            with self.assertRaises(ValueError):
                web._request("127.0.0.1", self.switch.server_port, path, **args)
        self.assertEqual(self.paths(), ["/", web.LOGIN])

    def test_private_file_is_bound_to_the_switch_and_login(self):
        form = self.login["form"]
        for change in (dict(host="192.0.2.1"), dict(port=65536), dict(sha256="0"), dict(form=form + "&extra=1"),
                       dict(form=form.replace("dragoman", "other")), dict(form=form.replace("submit_flag=0", "submit_flag=1")),
                       dict(form=form.replace("pwd2=", "pwd=")), dict(form=None)):
            with self.subTest(change=change):
                self.path.write_text(json.dumps(self.login | change))
                with self.assertRaisesRegex(ValueError, "SG200_LOGIN_FILE") as error:
                    self.make()
                self.assertNotIn(FORM["pwd2"], str(error.exception))
        self.path.write_text(json.dumps(self.login) + " " * 4096)
        with self.assertRaises(ValueError):
            self.make()
        self.path.write_text(json.dumps(self.login))
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.make()
        self.assertEqual(self.paths(), [])

    def test_no_controller_action_can_change_the_switch(self):
        self.unit.tick()
        calls = list(self.switch.requests)
        self.assertTrue(self.unit.read_only)
        self.assertFalse(self.unit.apply_enabled)
        self.assertEqual(self.unit.features, {"device-ssh"})
        self.assertTrue(self.unit.apply("switch.port.2.status=disabled\nswitch.port.2.poe=shutdown\n"))
        self.assertFalse(self.unit.reboot({}))
        with self.assertRaises(AssertionError):
            self.unit.push(None, None)
        for cmd in backend.COMMANDS:
            self.unit.command({"cmd": cmd, "port": 2, "mac": CLIENT})
        self.assertEqual(self.switch.requests, calls)
        self.assertFalse(os.path.exists(self.unit.record))

    def adoption(self, unit):
        unit.tick()
        self.assertFalse(unit.offline())
        calls = list(self.switch.requests)
        with mock.patch.object(replay, "Backend", return_value=unit), \
                mock.patch.multiple(dragoman, MODEL="USL8LP", MODEL_DISPLAY="USW-Lite-8-PoE", SYSID=60714):
            result = replay.replay("adoption.jsonl", self)
        self.assertTrue(result.state["adopted"])
        self.assertNotEqual(result.informs[-1]["cfgversion"], "?")
        self.assertEqual(self.switch.requests, calls)
        return result.informs

    def test_controller_adoption_with_the_observer(self):
        for report in self.adoption(self.unit):
            self.assertEqual(report["service_mac"], CHASSIS)
            self.assertNotIn("uplink_remote_port", report["if_table"][0])
            self.assertEqual(report["model"], "USL8LP")
            self.assertEqual(len(report["port_table"]), 8)
            self.assertEqual(report["poe_power_used"], "4.25")
            self.assertEqual(report["total_max_power"], 32)

    def test_adoption_with_a_cable_map(self):
        unit = self.make(**CABLE_MAP)
        for report in self.adoption(unit):
            peer, = report["lldp_table"]
            self.assertEqual((peer["local_port_idx"], peer["port_id"]), (6, "Port 19"))
            self.assertEqual(report["if_table"][0]["uplink_remote_port"], 19)


class ParsingTest(unittest.TestCase):
    def test_a_hostile_page(self):
        for piece in ("<title", "<title ", "<title>", "<TITLE>Cisco - Interface", "<input ", "<input type=hidden name='", "<!--"):
            with self.subTest(piece):
                self.quick(lambda text: sg200.Page(text + "</html>", "Interface"), piece)

    def test_a_hostile_forwarding_table(self):
        for piece in ("var ", "var arraydata_3_1", "var arraydata_3_1 = ", "var arraydata_3_1=[", "var arraydata_3_1=[]", "[", "[],", "]"):
            for start in ("", "var arraydata_3_1=["):
                with self.subTest(piece, start=start):
                    self.quick(lambda text: sg200.learned(types.SimpleNamespace(html=start + text), sg200.MODELS["SG200-08"]), piece)

    def quick(self, read, piece):
        text = piece * (web.MAX_PAGE // len(piece))
        start = time.process_time()
        with contextlib.suppress(ValueError):
            read(text)
        self.assertLess(time.process_time() - start, 5)


class SettingsTest(unittest.TestCase):
    def test_a_login_file_it_cannot_use_stops_the_start(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder, "sg200.json")
        env = dict(ENV, STATE_DIR=folder, SG200_LOGIN_FILE=str(path))
        out = io.StringIO()
        with self.assertRaises(SystemExit) as stop:
            settings.check_or_exit(env, out=out)
        self.assertEqual(stop.exception.code, settings.EX_CONFIG)
        self.assertIn("settings: error: check SG200_LOGIN_FILE", out.getvalue())
        path.write_text(json.dumps(dict(host=ENV["SG200_HOST"], port=80, sha256="0" * 64, form=urllib.parse.urlencode(FORM))))
        path.chmod(0o600)
        settings.check_or_exit(env, out=out)

    def test_settings(self):
        self.assertEqual(settings.validate(ENV), ([], []))
        self.assertEqual(settings.validate(dict(ENV, SG200_UPLINK_MAC=PEER, SG200_UPLINK_PORT="17")), ([], []))
        for mac in (CHASSIS, ENV["DEVICE_MAC"]):
            errors, _ = settings.validate(dict(ENV, SG200_UPLINK_MAC=mac, SG200_UPLINK_PORT="17"))
            self.assertIn("SG200_UPLINK_MAC", str(errors))
        for name in ("SG200_USER", "SG200_HOST", "SG200_CHASSIS", "SG200_UPLINK"):
            env = ENV.copy()
            del env[name]
            self.assertIn(name, str(settings.validate(env)[0]))
        for name, value in (("SG200_PORT", "0"), ("SG200_UPLINK", "9"), ("SG200_UPLINK_MAC", PEER),
                            ("SG200_UPLINK_PORT", "1"), ("SG200_UPLINK_SOURCE", SOURCE), ("SG200_UPLINK_VLAN", "4095"),
                            ("SG200_HOST", "http://192.0.2.1"), ("SG200_CHASSIS", ENV["DEVICE_MAC"]),
                            ("SG200_APPLY", "1"), ("SG200_READ_EVERY", "0"), ("SG200_POE", "yes")):
            with self.subTest(name=name):
                self.assertIn(name, str(settings.validate(dict(ENV, **{name: value}))[0]))


class SetupTest(unittest.TestCase):
    """The tool and agent agree on a private file. The normal test suite needs no browser."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("sg200_login", Path(util.ROOT, "tools", "sg200-login.py"))
        self.tool = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "path", list(sys.path)):
            spec.loader.exec_module(self.tool)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()), "sg200.json")
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.enterContext(mock.patch.object(sys, "argv", ["sg200-login.py", "192.0.2.1", "dragoman", str(self.path), "--port", "8080"]))
        self.enterContext(mock.patch.object(sys, "stdin", io.StringIO("private-input\n")))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.public = self.enterContext(mock.patch.object(web, "public", return_value=b"Cisco nikola_login.html nikola_main2.html"))
        self.form = self.enterContext(mock.patch.object(self.tool, "login_form", return_value=urllib.parse.urlencode(FORM)))

    def test_make_a_login_file_once(self):
        self.tool.main()
        self.public.assert_called_once_with("192.0.2.1", 8080, "/")
        self.form.assert_called_once_with({"/": self.public.return_value}, "dragoman", "private-input")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private-input", self.path.read_text())
        login = web.Web("192.0.2.1", 8080, "dragoman", self.path)
        self.assertEqual(login.digest, hashlib.sha256(self.public.return_value).hexdigest())
        self.assertNotIn(FORM["pwd2"], self.stdout.getvalue())
        with self.assertRaises(SystemExit):
            self.tool.main()
        self.assertEqual(self.public.call_count, 1)

    def test_on_error_no_password_in_the_output(self):
        self.form.side_effect = RuntimeError("browser typed private-input")
        with self.assertRaises(SystemExit) as err:
            self.tool.main()
        self.assertNotIn("private-input", str(err.exception) + self.stdout.getvalue() + self.stderr.getvalue())
        self.assertFalse(self.path.exists())

    def test_wrong_page_or_debug_logging_stops_before_the_password(self):
        self.public.return_value = b"other device"
        with self.assertRaises(SystemExit):
            self.tool.main()
        os.environ["PWDEBUG"] = "1"
        with self.assertRaises(SystemExit):
            self.tool.main()
        self.assertEqual(self.public.call_count, 1)
        self.form.assert_not_called()
        self.assertFalse(self.path.exists())
