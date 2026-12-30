"""Unit tests for the RTLPlayground backend (agent/rtlplayground.py and agent/rtlplayground_client.py).

Runs completely offline using pure parser/planner tests plus an in-process mock HTTP server speaking
RTLPlayground's JSON + POST /login + POST /cmd protocol.
"""

import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))

import backend
import lifecycle
import polled
import portcfg
import rtlplayground
import rtlplayground_client as client_mod
import webread


SAMPLE_INFO = {
    "ip_address": "192.168.1.52",
    "ip_gateway": "192.168.1.1",
    "ip_netmask": "255.255.255.0",
    "ip_source": "dhcp",
    "mac_address": "02:00:00:00:00:01",
    "hostname": "poe-sw-52",
    "sw_ver": "v0.1.0",
    "hw_ver": "MOKERLINK_POE_2G040210GSM",
    "pcb_ver": "2M-PCB49-V1.1",
    "uptime": "0x00001234",
    "chip_temp": "44.5C",
}

SAMPLE_PORTS = [
    {"port": 1, "name": "Camera1", "isSFP": False, "enabled": True, "mtu": "0x05ee"},
    {"port": 2, "name": "", "isSFP": False, "enabled": True, "mtu": "0x05ee"},
    {"port": 3, "name": "", "isSFP": False, "enabled": False, "mtu": "0x05ee"},
    {"port": 4, "name": "", "isSFP": False, "enabled": True, "mtu": "0x05ee"},
    {"port": 5, "name": "", "isSFP": True, "enabled": False, "mtu": "0x05ee"},
    {"port": 6, "name": "Uplink", "isSFP": True, "enabled": True, "sfp_vendor": "FS",
     "sfp_model": "SFP-10G-SR", "sfp_serial": "ABC123", "sfp_temp": "0x2a80", "mtu": "0x05ee"},
]

SAMPLE_TRAFFIC = [
    {"port": 1, "link": "1000M", "txG": "0x100", "txB": "0x0", "rxG": "0x200", "rxB": "0x1", "macs": "0x1"},
    {"port": 2, "link": "2.5G", "txG": "0x50", "txB": "0x0", "rxG": "0x80", "rxB": "0x0", "macs": "0x2"},
    {"port": 3, "link": "DOWN", "txG": "0x0", "txB": "0x0", "rxG": "0x0", "rxB": "0x0", "macs": "0x0"},
    {"port": 4, "link": "DOWN", "txG": "0x0", "txB": "0x0", "rxG": "0x0", "rxB": "0x0", "macs": "0x0"},
    {"port": 5, "link": "DOWN", "txG": "0x0", "txB": "0x0", "rxG": "0x0", "rxB": "0x0", "macs": "0x0"},
    {"port": 6, "link": "10G", "txG": "0x900", "txB": "0x0", "rxG": "0xa00", "rxB": "0x0", "macs": "0x5"},
]

SAMPLE_POE = {
    "up": True,
    "budget": 65,
    "ports": [
        {"port": 1, "admin": True, "on": True, "class": 3, "v2": 106, "ma": 150, "e": 12, "wd": 0},
        {"port": 2, "admin": True, "on": False, "class": 255, "v2": 0, "ma": 0, "e": 0, "wd": 0},
        {"port": 3, "admin": False, "on": False, "class": 255, "v2": 0, "ma": 0, "e": 0, "wd": 0},
        {"port": 4, "admin": True, "on": False, "class": 255, "v2": 0, "ma": 0, "e": 0, "wd": 0},
    ],
}

# Page 1 ends with unprefixed hex "001a" (26 decimal); page 2 starts at idx=27.
SAMPLE_L2_PAGE1 = [
    {"vlan": "001", "mac": "aa:bb:cc:dd:ee:01", "type": "l", "port": 1, "lag": 0, "idx": "001a"},
]
SAMPLE_L2_PAGE2 = [
    {"vlan": "014", "mac": "aa:bb:cc:dd:ee:02", "type": "l", "port": 6, "lag": 0, "idx": "0020"},
]


def _counters(rx, tx):
    """A /counters.json?port=N list: MIB 0 = ifInOctets (rx bytes), 1 = ifOutOctets (tx bytes)."""
    return [f"0x{rx:x}", f"0x{tx:x}"] + ["0x0"] * 53


SAMPLE_COUNTERS = {
    1: _counters(0x1000, 0x2000), 2: _counters(0x100, 0x200), 3: _counters(0, 0),
    4: _counters(0, 0), 5: _counters(0, 0), 6: _counters(0x100000000, 0x200000000),
}


class _MockState:
    def __init__(self):
        self.password = "secret"
        self.token = "tok123"
        self.cmds = []
        self.ports = json.loads(json.dumps(SAMPLE_PORTS))
        self.mgmt_vlan = 1
        self.vlans = {
            1: {"untagged_members": [1, 2, 3, 4, 5, 6], "tagged_members": [], "name": "default", "pvid": [1, 2, 3, 4, 5, 6]},
            20: {"untagged_members": [], "tagged_members": [6], "name": "cam", "pvid": []},
        }
        self.poe = json.loads(json.dumps(SAMPLE_POE))
        self.counters = {int(k): list(v) for k, v in SAMPLE_COUNTERS.items()}
        self.require_auth = True
        self.deaf_to = None     # a command it answers OK and does not carry out, once
        self.cut_on = None      # a command after which it closes every connection without an answer
        self.cut_for = 1000     # so many connections
        self.cut = 0
        self.odd = []           # what /ports.json answers once commands were sent, one after the other
        self.slow = 0           # seconds it takes over each /vlan.json and /counters.json


def _make_handler(state):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def parse_request(self):
            if state.cut:
                state.cut -= 1
                self.close_connection = True
                return False
            return super().parse_request()

        def _authed(self):
            if not state.require_auth:
                return True
            cookie = self.headers.get("Cookie") or ""
            return f"session={state.token}" in cookie

        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._authed():
                self.send_response(302)
                self.send_header("Location", "login.html")
                self.end_headers()
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path in ("/vlan.json", "/counters.json"):
                time.sleep(state.slow)
            if parsed.path == "/information.json":
                self._send_json(SAMPLE_INFO)
            elif parsed.path == "/ports.json":
                self._send_json(state.odd.pop(0) if state.cmds and state.odd else state.ports)
            elif parsed.path == "/traffic.json":
                self._send_json(SAMPLE_TRAFFIC)
            elif parsed.path == "/poe.json":
                self._send_json(state.poe)
            elif parsed.path == "/counters.json":
                if state.counters is None:
                    self.send_response(404)
                    self.end_headers()
                else:
                    port = int(qs.get("port", ["0"])[0])
                    self._send_json(state.counters.get(port, []))
            elif parsed.path == "/vlanlist.json":
                self._send_json({
                    "mgmt": state.mgmt_vlan,
                    "vlan": [{"id": k, "name": v["name"]} for k, v in sorted(state.vlans.items())],
                })
            elif parsed.path == "/vlan.json":
                vid = int(qs["vid"][0])
                self._send_json(state.vlans.get(vid, {"untagged_members": [], "tagged_members": [], "name": "", "pvid": []}))
            elif parsed.path == "/l2.json":
                idx = int(qs.get("idx", ["0"])[0])
                if idx == 0:
                    self._send_json(SAMPLE_L2_PAGE1)
                elif idx == 0x1b:
                    self._send_json(SAMPLE_L2_PAGE2)
                else:
                    self._send_json([])
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            if self.path == "/login":
                params = urllib.parse.parse_qs(body)
                if params.get("pwd", [""])[0] == state.password:
                    self.send_response(302)
                    self.send_header("Location", "index.html")
                    self.send_header("Set-Cookie", f"session={state.token}; SameSite=Strict")
                    self.end_headers()
                else:
                    self.send_response(302)
                    self.send_header("Location", "login.html")
                    self.end_headers()
                return
            if not self._authed():
                self.send_response(401)
                self.end_headers()
                return
            if self.path == "/cmd":
                cmd = body.strip()
                state.cmds.append(cmd)
                if cmd == state.cut_on:
                    self._apply_cmd(cmd)
                    state.cut, state.cut_on = state.cut_for, None
                    self.close_connection = True
                    return
                if cmd == state.deaf_to:
                    state.deaf_to = None
                else:
                    self._apply_cmd(cmd)
                out = b"OK\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            else:
                self.send_response(404)
                self.end_headers()

        def _apply_cmd(self, cmd):
            parts = cmd.split()
            if parts[0] == "port" and len(parts) >= 3:
                p = int(parts[1])
                for row in state.ports:
                    if row["port"] == p:
                        if parts[2] in ("on", "off") and not row.get("isSFP"):
                            row["enabled"] = parts[2] == "on"
                        elif parts[2] == "name":
                            row["name"] = parts[3] if len(parts) >= 4 else ""
            elif parts[0] == "poe" and parts[1] == "port" and len(parts) >= 4:
                p = int(parts[2])
                for row in state.poe["ports"]:
                    if row["port"] == p:
                        if parts[3] == "on":
                            row["admin"] = True
                        elif parts[3] == "off":
                            row["admin"] = False
                            row["on"] = False
            elif parts[0] == "vlan" and len(parts) >= 2:   # without a port too: only the CPU port, which no page shows, stays in it
                vid = int(parts[1])
                if parts[2:] == ["d"]:
                    state.vlans.pop(vid, None)
                    return
                untagged, tagged = [], []
                for tok in parts[2:]:
                    if tok.endswith("t"):
                        tagged.append(int(tok[:-1]))
                    else:
                        untagged.append(int(tok))
                existing_pvid = state.vlans.get(vid, {}).get("pvid", [])
                state.vlans[vid] = {"untagged_members": untagged, "tagged_members": tagged, "name": "", "pvid": existing_pvid}
            elif parts[0] == "pvid" and len(parts) == 3:
                p, vid = int(parts[1]), int(parts[2])
                for v in state.vlans.values():
                    if p in v["pvid"]:
                        v["pvid"].remove(p)
                if vid in state.vlans and p not in state.vlans[vid]["pvid"]:
                    state.vlans[vid]["pvid"].append(p)

    return Handler


class TestRtlPlaygroundParsers(unittest.TestCase):
    def test_port_table_uses_polled_row_and_omits_fake_bytes(self):
        rows = client_mod.parse_port_table(SAMPLE_PORTS, SAMPLE_TRAFFIC, SAMPLE_L2_PAGE1 + SAMPLE_L2_PAGE2)
        self.assertEqual(len(rows), 6)
        self.assertNotIn("rx_bytes", rows[0])
        self.assertNotIn("tx_bytes", rows[0])
        self.assertEqual(rows[0]["speed"], 1000)
        self.assertEqual(rows[0]["rx_packets"], 0x200)
        self.assertEqual(rows[0]["tx_packets"], 0x100)
        self.assertEqual(rows[0]["rx_errors"], 1)
        self.assertEqual(rows[0]["mac_table_count"], 1)
        self.assertEqual(rows[0]["mac_table"], [{"mac": "aa:bb:cc:dd:ee:01", "vlan": 1}])
        self.assertEqual(rows[1]["speed"], 2500)
        self.assertEqual(rows[1]["media"], "2P5GE")
        self.assertFalse(rows[2]["up"])
        self.assertFalse(rows[2]["enable"])
        # Empty SFP+ cage (port 5) must stay enable=True with sfp_found=False.
        self.assertTrue(rows[4]["enable"])
        self.assertFalse(rows[4]["sfp_found"])
        # Populated SFP+ cage (port 6)
        self.assertEqual(rows[5]["media"], "SFP+")
        self.assertTrue(rows[5]["sfp_found"])
        self.assertEqual(rows[5]["speed"], 10000)
        self.assertEqual(rows[5]["sfp_vendor"], "FS")
        self.assertEqual(rows[5]["sfp_temperature"], "42.5")
        self.assertEqual(rows[5]["mac_table"], [{"mac": "aa:bb:cc:dd:ee:02", "vlan": 20}])

    def test_port_counters(self):
        self.assertEqual(client_mod.parse_port_counters(["0x100000000", "0x200000000"]),
                         {"rx_bytes": 0x100000000, "tx_bytes": 0x200000000})
        self.assertEqual(client_mod.parse_port_counters(["0x0", "0x0"]), {"rx_bytes": 0, "tx_bytes": 0})
        for bad in (None, [], ["0x1"], {"rx": 1}):
            self.assertEqual(client_mod.parse_port_counters(bad), {})
        rows = client_mod.parse_port_table(SAMPLE_PORTS, SAMPLE_TRAFFIC, None, SAMPLE_COUNTERS)
        self.assertEqual((rows[0]["rx_bytes"], rows[0]["tx_bytes"]), (0x1000, 0x2000))
        self.assertEqual((rows[5]["rx_bytes"], rows[5]["tx_bytes"]), (0x100000000, 0x200000000))

    def test_system_and_env(self):
        sys_info = client_mod.parse_system_info(SAMPLE_INFO)
        self.assertEqual(sys_info["uptime"], 0x1234)
        self.assertEqual(sys_info["hostname"], "poe-sw-52")
        self.assertEqual(sys_info["pcb"], "2M-PCB49-V1.1")
        env = client_mod.parse_environment(SAMPLE_INFO)
        self.assertTrue(env["has_temperature"])
        self.assertEqual(env["general_temperature"], 44)
        self.assertFalse(env["overheating"])

    def test_poe_status_scaling(self):
        status, budget = client_mod.parse_poe_status(SAMPLE_POE)
        self.assertEqual(budget, 65)
        self.assertEqual(status[1]["poe_mode"], "auto")
        self.assertTrue(status[1]["poe_enable"])
        self.assertEqual(status[1]["poe_voltage"], "53.00")
        self.assertEqual(status[1]["poe_current"], "150")
        self.assertEqual(status[1]["poe_power"], "7.95")
        self.assertEqual(status[1]["poe_class"], "Class 3")
        self.assertEqual(status[3]["poe_mode"], "off")
        self.assertFalse(status[3]["poe_enable"])
        self.assertEqual(status[3]["poe_power"], "0.00")

    def test_parse_lldp(self):
        self.assertEqual(rtlplayground.parse_lldp(""), [])
        self.assertEqual(rtlplayground.parse_lldp("7=74:83:c2:12:34:56/46, 4=74:83:c2:12:34:57"),
                         [(7, "74:83:C2:12:34:56", 46), (4, "74:83:C2:12:34:57", None)])

    def test_plan_refuses_uplink_mgmt_vlan_vlan1_and_protected_name(self):
        live = portcfg.Config(
            ports={
                1: portcfg.Port(enabled=True, name="Cam1", native=1),
                6: portcfg.Port(enabled=True, native=1, tagged=frozenset({20, 99})),
            },
            vlans=frozenset({1, 20, 99}),
        )
        # Protected port name change must be refused whole.
        want_name = live._replace(ports={**live.ports, 1: live.ports[1]._replace(name="Renamed")})
        cmds, refs = client_mod.plan_commands(want_name, live, uplink=6, up={1, 6}, protect={1}, sfp_ports={6})
        self.assertEqual(cmds, [])
        self.assertTrue(any("RTLP_PROTECT" in r for r in refs))
        # Emptying VLAN 1 must be refused.
        want_no_v1 = live._replace(ports={
            1: live.ports[1]._replace(native=20),
            6: live.ports[6]._replace(native=20, tagged=frozenset({99})),
        })
        cmds, refs = client_mod.plan_commands(want_no_v1, live, uplink=6, up={1, 6}, sfp_ports={6})
        self.assertEqual(cmds, [])
        self.assertTrue(any("VLAN 1" in r for r in refs))
        # Removing management VLAN from uplink tagged set
        want_bad_mgmt = live._replace(ports={**live.ports, 6: live.ports[6]._replace(tagged=frozenset({20}))})
        cmds, refs = client_mod.plan_commands(want_bad_mgmt, live, uplink=6, up={1, 6}, mgmt_vlan=99, sfp_ports={6})
        self.assertEqual(cmds, [])
        self.assertTrue(any("management VLAN 99" in r for r in refs))

    def test_plan_clears_port_name_and_skips_sfp_disable(self):
        live = portcfg.Config(
            ports={
                1: portcfg.Port(enabled=True, name="OldName", native=1),
                6: portcfg.Port(enabled=True, native=1, tagged=frozenset({20})),
            },
            vlans=frozenset({1, 20, 99}),
        )
        want = portcfg.Config(
            ports={
                1: portcfg.Port(enabled=False, name=None, native=30),
                6: portcfg.Port(enabled=False, native=1, tagged=frozenset({30})),
            },
            vlans=frozenset({1, 30}),
        )
        cmds, refs = client_mod.plan_commands(want, live, uplink=6, up={1, 6}, mgmt_vlan=99, sfp_ports={6})
        self.assertEqual(refs, [])
        self.assertIn("vlan 30 1 6t", cmds)
        self.assertIn("pvid 1 30", cmds)
        self.assertIn("port 1 off", cmds)
        self.assertIn("port 1 name", cmds)
        self.assertNotIn("port 6 off", cmds)
        self.assertIn("vlan 20 d", cmds)
        self.assertNotIn("vlan 99 d", cmds)


class TestRtlPlaygroundHttpIntegration(unittest.TestCase):
    def setUp(self):
        self.state = _MockState()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.tmp = tempfile.TemporaryDirectory()
        self._env_backup = dict(os.environ)
        os.environ.update({
            "RTLP_HOST": "127.0.0.1",
            "RTLP_PORT": str(self.port),
            "RTLP_PW": "secret",
            "RTLP_UPLINK": "6",
            "RTLP_APPLY": "1",
            "RTLP_POE": "1",
            "RTLP_READ_ONLY": "0",
            "FIRST_PUSH": "apply",
        })

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_apply_before_first_tick_preserves_existing_vlan20(self):
        # Regression test for wmcparla review #1: main() calls apply() before first tick().
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        self.assertEqual(b.ports, [])
        system_cfg = "\n".join([
            "switch.vlan.1.id=1",
            "switch.vlan.1.status=enabled",
            "switch.vlan.2.id=20",
            "switch.vlan.2.status=enabled",
            "switch.vlan.3.id=40",
            "switch.vlan.3.status=enabled",
            "switch.port.1.pvid=1",
            "switch.port.2.pvid=1",
            "switch.port.3.pvid=1",
            "switch.port.4.pvid=1",
            "switch.port.5.pvid=1",
            "switch.port.6.pvid=1",
            "switch.vlan.2.port.6.mode=tagged",
            "switch.vlan.3.port.6.mode=tagged",
        ])
        self.assertTrue(b.apply(system_cfg))
        self.assertNotIn("vlan 20 d", self.state.cmds)
        self.assertIn("vlan 40 6t", self.state.cmds)

    def test_protected_poe_refuses_entire_config_before_vlan_writes(self):
        os.environ["RTLP_PROTECT"] = "1"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        system_cfg = "\n".join([
            "switch.vlan.1.id=1",
            "switch.vlan.1.status=enabled",
            "switch.vlan.2.id=20",
            "switch.vlan.2.status=enabled",
            "switch.vlan.3.id=40",
            "switch.vlan.3.status=enabled",
            "switch.port.1.pvid=1",
            "switch.port.1.poe=shutdown",
            "switch.port.2.pvid=1",
            "switch.port.3.pvid=1",
            "switch.port.4.pvid=1",
            "switch.port.5.pvid=1",
            "switch.port.6.pvid=1",
            "switch.vlan.2.port.6.mode=tagged",
            "switch.vlan.3.port.6.mode=tagged",
        ])
        self.assertFalse(b.apply(system_cfg))
        self.assertEqual(self.state.cmds, [])

    # What the mock switch runs, as the controller would say it.
    MATCHING = "\n".join([
        "switch.vlan.1.id=1", "switch.vlan.2.id=20", "switch.vlan.2.port.6.mode=tagged",
        *(f"switch.port.{i}.pvid=1" for i in range(1, 7)),
        "switch.port.1.name=Camera1", "switch.port.6.name=Uplink", "switch.port.3.status=disabled", "switch.port.3.poe=shutdown",
    ]) + "\n"

    def test_first_push_is_held_while_only_poe_differs(self):
        for apply in ("1", "0"):
            os.environ.update({"FIRST_PUSH": "hold", "RTLP_APPLY": apply})
            with self.subTest(apply=apply), tempfile.TemporaryDirectory() as state:
                b = rtlplayground.RtlPlaygroundBackend(state, mac="02:00:00:00:00:01")
                self.assertEqual(b.apply(self.MATCHING + "switch.port.1.poe=shutdown\n"), lifecycle.HELD if apply == "1" else True)
                self.assertTrue(b.first.held)
                self.assertFalse(b.power_cycle(1))
                self.assertEqual(self.state.cmds, [])
                self.assertTrue(b.apply(self.MATCHING))
                self.assertFalse(b.first.held)
                self.assertEqual(self.state.cmds, [])

    def test_dry_run_shows_a_poe_change(self):
        os.environ["RTLP_APPLY"] = "0"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            self.assertTrue(b.apply(self.MATCHING + "switch.port.1.poe=shutdown\n"))
        self.assertIn("would run: poe port 1 off", "\n".join(said.output))
        self.assertEqual(self.state.cmds, [])

    def test_poe_the_controller_does_not_mention_is_left_alone(self):
        self.state.poe["ports"][0]["admin"] = False
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        self.assertTrue(b.apply(self.MATCHING))
        self.assertEqual(self.state.cmds, [])

    def test_a_port_without_an_untagged_vlan_is_refused_before_anything_is_sent(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        cfg = self.MATCHING.replace("switch.port.2.pvid=1\n", "") + "switch.vlan.2.port.2.mode=tagged\n"
        self.assertFalse(b.apply(cfg))
        self.assertEqual(self.state.cmds, [])

    def test_a_port_disabled_in_unifi_keeps_its_vlans(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        cfg = self.MATCHING.replace("switch.port.2.pvid=1\n", "") + "switch.port.2.status=disabled\n"
        self.assertTrue(b.apply(cfg))
        self.assertEqual(self.state.cmds, ["port 2 off"])

    def running(self):
        poe = {p["port"]: p["admin"] for p in self.state.poe["ports"]}
        vlans = {i: (sorted(v["untagged_members"]), sorted(v["tagged_members"]), sorted(v["pvid"])) for i, v in self.state.vlans.items()}
        return [(p["port"], p["name"], p["enabled"]) for p in self.state.ports], poe, vlans

    # Port 2 to a new VLAN 40, renamed, without PoE.
    MOVED = MATCHING.replace("switch.port.2.pvid=1", "switch.port.2.pvid=40") + "\n".join([
        "switch.vlan.3.id=40", "switch.vlan.3.port.6.mode=tagged", "switch.port.2.name=Cam2", "switch.port.2.poe=shutdown"]) + "\n"

    def test_a_change_that_does_not_read_back_is_put_back(self):
        before = self.running()
        self.state.deaf_to = "poe port 2 off"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"), \
                self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            self.assertIs(b.apply(self.MOVED), False)
        self.assertIn("pvid 2 40", self.state.cmds)
        self.assertEqual(self.running(), before)
        self.assertIn("from before the change again", said.output[-1])

    def test_a_switch_that_stops_answering_is_not_reported_as_put_back(self):
        self.state.cut_on = "pvid 2 40"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"), \
                self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            self.assertIsNone(b.apply(self.MOVED))
        self.assertEqual(self.state.cmds[-1], "pvid 2 40")
        self.assertIn("are not confirmed", said.output[-1])

    def test_an_answer_lost_once_does_not_stop_the_undo(self):
        before = self.running()
        self.state.cut_on, self.state.cut_for = "pvid 2 40", 1
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"):
            self.assertIs(b.apply(self.MOVED), False)
        self.assertEqual(self.running(), before)

    def test_an_odd_answer_after_a_change_leads_to_the_undo(self):
        before = self.running()
        for odd in ({"error": "busy"}, [{"name": "no number"}], [{"port": None}], ["port 1"], 7):
            with self.subTest(odd), tempfile.TemporaryDirectory() as state:
                self.state.cmds.clear()
                self.state.odd, self.state.deaf_to = [odd] * 2, "poe port 2 off"   # the check and the first try of the undo
                b = rtlplayground.RtlPlaygroundBackend(state, mac="02:00:00:00:00:01")
                with mock.patch.object(rtlplayground, "CONFIRM", 0.001), mock.patch.object(polled.time, "sleep"):
                    b.differs = lambda want, seconds, d=b.differs: d(want, seconds if self.state.odd else 0.3)
                    self.assertIs(b.apply(self.MOVED), False)
                self.assertEqual(self.running(), before)

    def test_a_change_that_breaks_off_anywhere_is_put_back(self):
        # After the first command port 2 has left VLAN 1, and its PVID still names it. Ignored, it leaves port 2 in both VLANs.
        before = self.running()
        for how in ("deaf_to", "cut_on"):
            for cmd in ("vlan 1 1 3 4 5 6", "vlan 40 2 6t", "pvid 2 40", "port 2 name Cam2", "poe port 2 off"):
                with self.subTest(how, cmd=cmd), tempfile.TemporaryDirectory() as state:
                    setattr(self.state, how, cmd)
                    self.state.cut_for = 1
                    b = rtlplayground.RtlPlaygroundBackend(state, mac="02:00:00:00:00:01")
                    with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"):
                        self.assertIs(b.apply(self.MOVED), False)
                    self.assertEqual(self.running(), before)

    def test_the_undo_empties_vlan_1_again(self):
        ports = [1, 2, 3, 4, 5, 6]
        self.state.mgmt_vlan, self.state.deaf_to = 20, "pvid 4 1"
        self.state.vlans = {1: {"untagged_members": [], "tagged_members": [], "name": "default", "pvid": []},
                            20: {"untagged_members": ports, "tagged_members": [], "name": "lan", "pvid": list(ports)}}
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        cfg = "\n".join(["switch.vlan.1.id=1", "switch.vlan.2.id=20",
                         *(f"switch.port.{i}.pvid={1 if i in (3, 4) else 20}" for i in ports)]) + "\n"
        before = self.running()
        with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"):
            self.assertIs(b.apply(cfg), False)
        self.assertIn("vlan 1", self.state.cmds)
        self.assertNotIn("vlan 1 d", self.state.cmds)
        self.assertEqual(self.running(), before)

    def test_the_undo_keeps_a_port_that_was_in_two_untagged_vlans(self):
        # Port 5 has PVID 20 and is untagged in VLAN 1 too: going by the PVIDs, VLAN 1 is empty.
        ports = [1, 2, 3, 4, 5, 6]
        self.state.mgmt_vlan, self.state.deaf_to = 20, "pvid 4 1"
        self.state.vlans = {1: {"untagged_members": [5], "tagged_members": [], "name": "default", "pvid": []},
                            20: {"untagged_members": ports, "tagged_members": [], "name": "lan", "pvid": list(ports)}}
        before = self.running()
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        cfg = "\n".join(["switch.vlan.1.id=1", "switch.vlan.2.id=20",
                         *(f"switch.port.{i}.pvid={1 if i in (3, 4) else 20}" for i in ports)]) + "\n"
        with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"):
            self.assertIs(b.apply(cfg), False)
        self.assertEqual(self.running(), before)

    def test_a_port_left_in_its_old_vlan_is_seen_and_named(self):
        self.state.deaf_to = "vlan 1 1 3 4 5 6"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with mock.patch.object(rtlplayground, "CONFIRM", 0.3), mock.patch.object(polled.time, "sleep"), \
                self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            self.assertIs(b.apply(self.MOVED), False)
        self.assertIn("VLAN 1: members 1 2 3 4 5 6 -> 1 3 4 5 6", "\n".join(said.output))

    def test_a_protected_port_or_the_uplink_keeps_its_other_untagged_vlan(self):
        # Port 4 has PVID 20 and is untagged in VLAN 1 too, which moving port 2 writes. Or in VLAN 30, which it deletes.
        for name in ("RTLP_PROTECT", "RTLP_UPLINK", None):
            for other in (1, 30):
                with self.subTest(name, other=other), tempfile.TemporaryDirectory() as state, \
                        mock.patch.dict(os.environ, {name: "4"} if name else {}):
                    self.state.cmds.clear()
                    self.state.vlans = {
                        1: {"untagged_members": [1, 2, 3, 5, 6] + [4] * (other == 1), "tagged_members": [], "name": "", "pvid": [1, 2, 3, 5, 6]},
                        20: {"untagged_members": [4], "tagged_members": [6], "name": "", "pvid": [4]}}
                    if other == 30:
                        self.state.vlans[30] = {"untagged_members": [4], "tagged_members": [], "name": "", "pvid": []}
                    b = rtlplayground.RtlPlaygroundBackend(state, mac="02:00:00:00:00:01")
                    cfg = self.MOVED.replace("switch.port.4.pvid=1", "switch.port.4.pvid=20")
                    traffic = [dict(t, link="1000M") for t in SAMPLE_TRAFFIC]
                    with mock.patch.object(b.client, "traffic", return_value=traffic), \
                            self.assertLogs("dragoman.rtlplayground", "INFO") as said:
                        self.assertIs(b.apply(cfg), name is None)
                    if name:
                        self.assertEqual(self.state.cmds, [])
                        self.assertIn(f"port 4 ({name}) would leave VLAN {other} (untagged)", "\n".join(said.output))
                    else:
                        self.assertIn("vlan 1 1 3 5 6" if other == 1 else "vlan 30 d", self.state.cmds)

    def test_the_uplink_may_still_get_a_tagged_vlan(self):
        with mock.patch.dict(os.environ, RTLP_UPLINK="6"):
            b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        self.assertTrue(b.apply(self.MOVED))
        self.assertIn("vlan 40 2 6t", self.state.cmds)

    def test_a_port_in_two_untagged_vlans_is_left_alone_at_rest(self):
        self.state.vlans[20]["untagged_members"] = [2]
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        self.assertTrue(b.apply(self.MATCHING))
        self.assertEqual(self.state.cmds, [])

    def test_a_change_that_goes_through_sends_what_it_did(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        self.assertTrue(b.apply(self.MOVED))
        self.assertEqual(self.state.cmds, ["vlan 1 1 3 4 5 6", "vlan 40 2 6t", "pvid 2 40", "port 2 name Cam2", "poe port 2 off"])
        self.assertEqual(b._sent, {})

    def test_a_port_the_switch_does_not_have_sends_nothing(self):
        for name in ("RTLP_UPLINK", "RTLP_PROTECT"):
            with self.subTest(name), mock.patch.dict(os.environ, {name: "9"}):
                b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
                with self.assertLogs("dragoman.rtlplayground", "INFO") as said:
                    self.assertIsNone(b.apply(self.MOVED))
                self.assertIn(f"{name} names port 9: the switch has 6 ports", said.output[-1])
                self.assertEqual(self.state.cmds, [])

    def test_poe_of_the_uplink_stays_on(self):
        os.environ["RTLP_UPLINK"] = "1"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            self.assertFalse(b.apply(self.MATCHING + "switch.port.1.poe=shutdown\n"))
        self.assertIn("port 1 is the uplink and its PoE would be switched off", said.output[-1])
        self.assertFalse(b.power_cycle(1))
        self.assertEqual(self.state.cmds, [])

    def test_an_uplink_without_a_link_is_the_wrong_port(self):
        os.environ["RTLP_UPLINK"] = "3"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            self.assertFalse(b.apply(self.MOVED))
        self.assertIn("port 3 (RTLP_UPLINK) has no link", "\n".join(said.output))
        self.assertEqual(self.state.cmds, [])

    def test_a_refused_adoption_names_the_real_setting(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        self.assertIn("RTLP_APPLY=0", b.adopt_guard("factory", "http://192.0.2.1:8080/inform"))

    def test_fit_drops_unsupported_settings_with_notes(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        b.read_config()
        want = portcfg.Config(
            ports={
                1: portcfg.Port(enabled=True, native=1, edge="enabled", guard=True, stp=False),
                6: portcfg.Port(enabled=False, native=1),
            },
            vlans=frozenset({1, 50}),
        )
        notes = []
        fitted = b.fit(want, notes)
        self.assertEqual(fitted.ports[1].edge, "auto")
        self.assertFalse(fitted.ports[1].guard)
        self.assertTrue(fitted.ports[1].stp)
        self.assertTrue(fitted.ports[6].enabled)
        self.assertEqual(fitted.vlans, frozenset({1}))
        self.assertEqual(len(notes), 5)   # edge, guard, spanning tree, the SFP+ port, the empty VLAN

    def test_the_mac_in_its_lldp_frames(self):
        """Issue #234: without it the controller draws a second, unknown switch."""
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:99")
        self.assertIsNone(b.chassis)
        b.read_state()
        self.assertEqual(b.chassis, "02:00:00:00:00:01")
        for odd in ("", "none"):
            with self.subTest(odd), mock.patch.dict(SAMPLE_INFO, mac_address=odd):
                b.read_state()
                self.assertEqual(b.chassis, "02:00:00:00:00:01")

    def test_l2_hex_pagination_and_apply_with_poe(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        rows, sys_info, _, env = b.read_state()
        self.assertEqual(len(rows), 6)
        self.assertEqual((rows[0]["rx_bytes"], rows[0]["tx_bytes"]), (0x1000, 0x2000))
        self.assertEqual((rows[5]["rx_bytes"], rows[5]["tx_bytes"]), (0x100000000, 0x200000000))
        self.assertEqual(sys_info["hostname"], "poe-sw-52")
        self.assertEqual(env["general_temperature"], 44)
        self.assertEqual(rows[0]["mac_table_count"], 1)
        self.assertEqual(rows[5]["mac_table_count"], 1)
        self.assertEqual(b.poe_budget(), 65)
        self.assertEqual(set(b.poe_ports()), {1, 2, 3, 4})
        self.assertEqual(b.poe_ports()[1], backend.POE_8023AF | backend.POE_8023AT)

        system_cfg = "\n".join([
            "switch.vlan.1.id=1",
            "switch.vlan.1.status=enabled",
            "switch.vlan.2.id=30",
            "switch.vlan.2.status=enabled",
            "switch.port.1.pvid=1",
            "switch.port.2.pvid=30",
            "switch.port.2.name=Cam 2",
            "switch.port.2.poe=shutdown",
            "switch.port.3.pvid=1",
            "switch.port.3.status=disabled",
            "switch.port.3.poe=shutdown",
            "switch.port.4.pvid=1",
            "switch.port.5.pvid=1",
            "switch.port.6.pvid=1",
            "switch.vlan.2.port.6.mode=tagged",
        ])
        self.assertTrue(b.apply(system_cfg))
        self.assertIn("vlan 30 2 6t", self.state.cmds)
        self.assertIn("pvid 2 30", self.state.cmds)
        self.assertIn("port 2 name Cam_2", self.state.cmds)
        self.assertIn("poe port 2 off", self.state.cmds)
        self.assertTrue(b.power_cycle(1))
        self.assertIn("poe port 1 reset", self.state.cmds)

    def test_read_only_hides_poe_and_works_without_uplink(self):
        os.environ["RTLP_READ_ONLY"] = "1"
        os.environ["RTLP_APPLY"] = "0"
        os.environ["RTLP_UPLINK"] = ""
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        b.tick()
        self.assertEqual(b.poe_ports(), {})
        self.assertEqual(b.poe_budget(), 0)
        self.assertEqual(b.poe_status(), {})

    def test_lldp_neighbours_from_the_setting(self):
        os.environ["RTLP_LLDP"] = "6=02:00:00:00:00:29/46, 4=02:00:00:00:00:2a"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        b.tick()
        self.assertEqual(b.lldp(), [{"chassis_id": "02:00:00:00:00:29", "is_wired": True, "local_port_idx": 6,
                                     "local_port_name": "Port 6", "port_id": "Port 46", "port_descr": ""}])
        rows = {r["port_idx"]: r for r in b.table()}
        self.assertIn("02:00:00:00:00:29", [m["mac"] for m in rows[6]["mac_table"]])
        self.assertEqual(rows[6]["mac_table_count"], len(rows[6]["mac_table"]))
        self.assertEqual(rows[4]["mac_table"], [])      # port 4 has no link: no entry, no MAC
        # A neighbour already in the FDB is not added twice.
        os.environ["RTLP_LLDP"] = "6=aa:bb:cc:dd:ee:02"
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        b.tick()
        rows = {r["port_idx"]: r for r in b.table()}
        self.assertEqual([m["mac"] for m in rows[6]["mac_table"]], ["aa:bb:cc:dd:ee:02"])
        self.assertEqual((b.lldp()[0]["chassis_id"], b.lldp()[0]["port_id"]), ("AA:BB:CC:DD:EE:02", ""))

    def test_counters_unavailable_does_not_break_reading(self):
        self.state.counters = None      # /counters.json answers 404 (firmware without it)
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with self.assertLogs("dragoman.rtlplayground", "INFO") as said:
            b.tick()
            b._read_t = 0            # force a second read: the 404 is logged only once
            b.tick()
        lines = [line for line in said.output if "/counters.json unavailable" in line]
        self.assertEqual(len(lines), 1)
        rows = b.table()
        self.assertEqual(len(rows), 6)
        self.assertNotIn("rx_bytes", rows[0])
        self.assertNotIn("tx_bytes", rows[0])
        self.assertEqual(rows[0]["rx_packets"], 0x200)

    def test_counters_timeout_does_not_break_reading(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        with mock.patch.object(b.client, "counters", side_effect=TimeoutError("timed out")) as counters:
            with self.assertLogs("dragoman.rtlplayground", "INFO") as said:
                rows, sys_info, _, _ = b.read_state()
        self.assertEqual(counters.call_count, 1)        # stops at the first port that times out
        self.assertIn("/counters.json unavailable", "\n".join(said.output))
        self.assertEqual(len(rows), 6)
        self.assertNotIn("rx_bytes", rows[0])
        self.assertNotIn("tx_bytes", rows[0])
        self.assertEqual(rows[0]["rx_packets"], 0x200)

    def test_a_read_of_many_slow_answers_ends(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        vlans, self.state.slow = dict(self.state.vlans), 0.05
        for vid in range(100, 160):                     # read_config() asks for each: 3 s
            self.state.vlans[vid] = {"untagged_members": [], "tagged_members": [6], "name": "", "pvid": []}
        for read in (b.read_config, b.read_state):
            with self.subTest(read=read.__name__), mock.patch.object(webread, "READ_TIME", 0.3):
                began = time.monotonic()
                with self.assertRaisesRegex(webread.AnswerTooSlow, "read not complete after 0.3 s"):
                    read()
                self.assertLess(time.monotonic() - began, 2)
                self.assertIsNone(b.client.end)
            # read_state() asks for the counters of each port: 2.5 s
            self.state.vlans, self.state.ports = vlans, [{**self.state.ports[0], "port": n} for n in range(1, 51)]
        self.state.slow = 0
        self.assertEqual(len(b.read_config().ports), 50)            # the next read has its own time

    def test_the_ports_and_vlans_a_switch_may_list(self):
        b = rtlplayground.RtlPlaygroundBackend(self.tmp.name, mac="02:00:00:00:00:01")
        listed = {"mgmt": 1, "vlan": [{"id": 1}, {"id": 20}] * 50}
        with mock.patch.object(b.client, "vlanlist", return_value=listed), \
                mock.patch.object(b.client, "vlan", wraps=b.client.vlan) as asked:
            self.assertEqual(b.read_config().vlans, {1, 20})
        self.assertEqual([c.args for c in asked.call_args_list], [(1,), (20,)])
        for vid in (0, 4095):
            with mock.patch.object(b.client, "vlanlist", return_value={"mgmt": 1, "vlan": [{"id": vid}]}), \
                    mock.patch.object(b.client, "vlan") as asked:
                with self.assertRaisesRegex(ValueError, f"lists VLAN {vid}"):
                    b.read_config()
            asked.assert_not_called()
        self.state.ports = [{**self.state.ports[0], "port": n} for n in range(1, 54)]
        for read in (b.read_config, b.read_state):
            with mock.patch.object(b.client, "counters") as asked:
                with self.assertRaisesRegex(client_mod.HttpError, "lists 53 ports"):
                    read()
            asked.assert_not_called()

    def test_wrong_password_backs_off(self):
        c = client_mod.Client("127.0.0.1", port=self.port, password="wrong")
        with self.assertRaises(client_mod.AuthError):
            c.login()
        with self.assertRaises(client_mod.AuthError) as ctx:
            c.login()
        self.assertIn("backing off", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
