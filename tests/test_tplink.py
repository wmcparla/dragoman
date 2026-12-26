"""The TP-Link Easy Smart backend (agent/tplink.py, docs/tplink.md), against a small web server that behaves like a
TL-SG108PE v2: page data and answers in its form, a login by address, and a flash that a restart goes back to."""
import copy
import http.server
import os
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import lifecycle
import portcfg
import settings
import tplink
from tests.test_portcfg import cfg

LOGIN = "<script>\nvar logonInfo = new Array(\n%d,\n0,0);\nvar g_Lan = 256;\nvar g_year=2021;\n</script>"
LAGS = "lagIds:[\n%s\n],\nlagMbrs:[\n0,0x0,0x0\n]\n};var tip = \"\";\n</script>"


class Switch(http.server.ThreadingHTTPServer):
    """`drop`: cgi pages that answer but do nothing. `break_on`: the number of the change that gets no answer."""
    daemon_threads = True

    def __init__(self, password="secret&1", drop=(), break_on=None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.password, self.drop, self.break_on = password, set(drop), break_on
        self.run = {"vlans": {1: ["Default", 0xF7, 0], 140: ["VLAN140", 0x8, 0x80]}, "pvids": [1, 1, 1, 140, 1, 1, 1, 1],
                    "state": [1] * 8}
        self.lags = [0] * 8              # the aggregation of each port
        self.flash = copy.deepcopy(self.run)
        self.enabled, self.open, self.logins, self.changes, self.saves, self.lost = 1, False, 0, [], 0, []
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body):
        self.send_response(200)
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
            return self.answer(LOGIN % (0 if s.open else 1))
        if path == "Logout.htm" or not s.open:
            s.open = False
            return self.answer(LOGIN % 0)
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
        return self.answer('<script>var tip = "";</script>')


NETS = [(1, "untagged"), (120, "tagged"), (140, "tagged")]


def access(network):
    return {f"@{n}": "untagged" if n == network else "exclude" for n in (1, 2, 3)} | {"pvid": NETS[network - 1][0]}


def same():
    """The controller's config that matches the switch."""
    return {i: access(1) for i in range(1, 8)} | {4: access(3), 8: {"@2": "exclude"}}


class TplinkTest(unittest.TestCase):
    def start(self, apply="1", first="apply", protect="", **kw):
        self.switch = Switch(**kw)
        self.addCleanup(self.switch.server_close)
        self.addCleanup(self.switch.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"TPLINK_HOST": "127.0.0.1", "TPLINK_PORT": str(self.switch.server_address[1]), "TPLINK_USER": "admin",
               "TPLINK_PW": "secret&1", "TPLINK_UPLINK": "8", "TPLINK_PROTECT": protect,
               "TPLINK_APPLY": apply, "FIRST_PUSH": first}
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

    def test_a_refused_login_is_not_repeated(self):
        b = self.start(password="other")
        self.assertRaisesRegex(PermissionError, "TPLINK_PW", b.read_config)
        self.assertRaises(PermissionError, b.read_config)
        b.tick()
        self.assertEqual((self.switch.logins, b.offline()), (1, True))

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

    def test_a_failed_save_is_tried_again(self):
        self.start()
        real = self.b.web._request
        self.b.web._request = lambda m, p, f=None: "" if p == "/savingconfig.cgi" else real(m, p, f)
        self.assertIsNone(self.apply({**same(), 3: access(3)}))
        self.assertNotEqual(self.switch.run, self.switch.flash)
        self.b.web._request = real
        self.assertIs(self.apply({**same(), 3: access(3)}), True)
        self.assertEqual(self.switch.run, self.switch.flash)

    def test_settings(self):
        env = {"DEVICE_BACKEND": "tplink", "DEVICE_MAC": "02:00:00:00:00:01", "TPLINK_HOST": "192.0.2.1",
               "TPLINK_USER": "admin", "TPLINK_PW": "x", "STATE_DIR": tempfile.gettempdir()}
        self.assertIn("TPLINK_UPLINK", settings.validate(env)[0][0])
        self.assertEqual(settings.validate({**env, "TPLINK_UPLINK": "8"})[0], [])
        self.assertEqual(settings.validate({**env, "TPLINK_UPLINK": "8", "TPLINK_PROTECT": "3,5-7"})[0], [])
        self.assertIn("TPLINK_PROTECT", settings.validate({**env, "TPLINK_UPLINK": "8", "TPLINK_PROTECT": "7-3"})[0][0])


if __name__ == "__main__":
    unittest.main()
