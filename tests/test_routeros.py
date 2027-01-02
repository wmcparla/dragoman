"""The MikroTik backend (agent/routeros.py, docs/routeros.md). The answers have the shape a RouterOS 7.25.3 CHR gave;
FakeSwitch keeps its state the way RouterOS does, rollback scheduler included."""
import contextlib
import http.server
import os
import re
import ssl
import tempfile
import threading
import time
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import lifecycle
import pin
import portcfg
import routeros
from tests.test_pin import self_signed
from tests.test_portcfg import cfg


class FakeSwitch:
    """The REST menus the backend uses, for one bridge with ether1-3."""

    def __init__(self):
        self.menus = {
            "/interface/bridge": [{".id": "*9", "name": "bridge", "vlan-filtering": "true", "protocol-mode": "rstp",
                                   "priority": "0x8000"}],
            "/interface": [{".id": f"*{i}", "name": f"ether{i}", "default-name": f"ether{i}", "type": "ether",
                            "disabled": "false", "running": "true", "rx-byte": "10", "tx-byte": "20"} for i in (1, 2, 3)],
            "/interface/bridge/port": [{".id": f"*A{i}", "interface": f"ether{i}", "bridge": "bridge", "pvid": "1",
                                        "frame-types": "admit-all", "ingress-filtering": "true", "edge": "auto",
                                        "bpdu-guard": "false", "dynamic": "false"} for i in (1, 2, 3)],
            "/interface/bridge/vlan": [], "/interface/vlan": [], "/system/scheduler": [], "/interface/bridge/host": [],
            "/interface/bonding": [], "/ip/neighbor": [],
            "/interface/ethernet": [{".id": f"*{i}", "name": f"ether{i}", "loop-protect": "default",
                                     "loop-protect-status": "off"} for i in (1, 2, 3)],
            "/interface/ethernet/poe": [{".id": f"*{i}", "name": f"ether{i}", "poe-out": "auto-on"} for i in (1, 2)],
            "/system/health": {"state": "disabled"},
            "/system/resource": {"uptime": "1d2h3m4s", "cpu-load": "7", "total-memory": "1000", "free-memory": "400"},
        }
        self.calls, self.refuse, self.n, self.scripts = [], None, 0, []
        self.links = {"*1": {"name": "ether1", "rate": "2.5Gbps", "full-duplex": "true"}}
        self.shared, self.on_shared = False, []
        self.root = {"root-bridge": "false", "bridge-id": "0x8000.02:00:00:00:00:1E",
                     "root-bridge-id": "0x1000.02:00:00:00:00:EE"}

    def __enter__(self):
        self.shared = True

    def __exit__(self, *exc):
        self.shared = False

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        self.on_shared.append(self.shared)
        path, _, only = path.partition("?.proplist=")
        if path not in self.menus and path == "/ip/neighbor/lldp":   # RouterOS before 7.23
            raise routeros.Refused(f"{method} {path}: HTTP 400 no such command prefix")
        if self.refuse and re.search(self.refuse, path) and method != "GET":
            raise routeros.Refused(f"{method} {path}: HTTP 400 no")
        if path == "/execute":
            self.scripts.append(body["script"])
            self.menus["/system/scheduler"] = []
            return {"ret": ""}
        if path == "/interface/bonding/monitor":
            return [{"active-ports": "ether2,ether3", "lacp-partner-system-id": "02:00:00:00:00:EE"}]
        if path == "/interface/bridge/monitor":
            return [self.root]
        if path == "/interface/ethernet/poe/monitor":
            return [{"name": "ether1", "poe-out": "auto-on", "poe-out-status": "powered-on", "poe-out-voltage": "53.1V",
                     "poe-out-current": "120mA", "poe-out-power": "6.3W"},
                    {"name": "ether2", "poe-out": "off", "poe-out-status": "disabled"}]
        if path == "/interface/ethernet/monitor":
            fields = body[".proplist"].split(",")
            return [{k: v for k, v in self.links[key].items() if k in fields}
                    for key in body[".id"].split(",") if key in self.links]
        if path == "/interface/bridge/port/monitor":
            return [{"interface": "ether1", "role": "root-port", "forwarding": "true", "actual-path-cost": "8000",
                     "edge-port": "false"}]
        if method == "POST":
            return []
        if method == "GET" and only:
            return [{k: v for k, v in e.items() if k in only.split(",")} for e in self.menus[path]]
        if method == "GET":
            return self.menus[path]
        if "vlan-ids" in (body or {}) and "bridge/vlan" in path:   # RouterOS 7.17 and later: no second entry for a VLAN
            taken = {x for e in self.menus["/interface/bridge/vlan"] if e[".id"] != path.rpartition("/")[2]
                     for x in routeros.vlan_ids(e["vlan-ids"])}   # a disabled entry counts too (RouterOS 7.25.3)
            if taken & routeros.vlan_ids(body["vlan-ids"]):
                raise routeros.Refused(f"{method} {path}: HTTP 400 failure: vlan already added")
        if method == "PUT":
            self.n += 1
            self.menus[path].append({".id": f"*N{self.n}", "dynamic": "false", **body})
            return self.menus[path][-1]
        menu, _, key = path.rpartition("/")
        entry = next(e for e in self.menus[menu] if e[".id"] == key)
        if method == "DELETE":
            self.menus[menu].remove(entry)
        else:
            entry.update(body)
        return entry


class RouterOSTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "ROUTEROS_HOST": "192.0.2.9", "ROUTEROS_USER": "u", "ROUTEROS_PW": "p", "ROUTEROS_PORTS": "ether1-3",
            "ROUTEROS_APPLY": "1", "FIRST_PUSH": "apply"})
        env.start()
        self.addCleanup(env.stop)
        self.b = routeros.RouterOSBackend(tmp.name)
        self.sw = self.b.rest = FakeSwitch()
        self.clock = 0.0
        for name, fn in (("monotonic", lambda: self.clock), ("sleep", self.sleep)):
            p = mock.patch.object(routeros.time, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def sleep(self, seconds):
        self.clock += seconds
        if self.clock >= self.b.rollback:   # the switch's own scheduler fires
            self.sw.menus["/system/scheduler"] = []

    def writes(self):
        return [c for c in self.sw.calls if c[0] in ("PUT", "PATCH", "DELETE") and "scheduler" not in c[1]]

    def vlans(self):
        return {v["vlan-ids"]: (v["tagged"], v["untagged"]) for v in self.sw.menus["/interface/bridge/vlan"]}

    def test_apply_and_back_to_default(self):
        access = {2: {"name": "PC", "pvid": 20, "@1": "exclude", "@2": "untagged", "@3": "exclude",
                      "stp.bpdu_guard": "enabled", "stp.edge": "enabled"},
                  3: {"@1": "exclude", "@2": "exclude", "@3": "exclude", "status": "disabled"}}
        self.assertIs(self.b.apply(cfg(access, priority=4096)), True)
        self.assertEqual(self.vlans(), {"20": ("ether1", ""), "30": ("ether1", "")})
        p2, p3 = self.sw.menus["/interface/bridge/port"][1:]
        self.assertEqual((p2["pvid"], p2["frame-types"], p2["edge"], p2["bpdu-guard"]), ("20", "admit-all", "yes", "yes"))
        self.assertEqual(p3["frame-types"], "admit-only-vlan-tagged")
        self.assertEqual(self.sw.menus["/interface"][2]["disabled"], "yes")
        self.assertEqual(self.sw.menus["/interface/bridge"][0]["priority"], "0x1000")
        self.assertEqual(self.sw.menus["/system/scheduler"], [])
        self.assertIs(self.b.apply(cfg()), True)
        self.assertEqual(self.vlans(), {"20": ("ether1,ether2,ether3", ""), "30": ("ether1,ether2,ether3", "")})
        self.assertEqual({k: p2[k] for k in ("pvid", "edge", "bpdu-guard")}, {"pvid": "1", "edge": "auto", "bpdu-guard": "no"})
        n = len(self.writes())
        self.assertIs(self.b.apply(cfg()), True)
        self.assertEqual(len(self.writes()), n)

    def test_the_rollback_is_armed_first(self):
        self.b.apply(cfg())
        first = next(c for c in self.sw.calls if c[0] != "GET")
        self.assertEqual(first[:2], ("PUT", "/system/scheduler"))
        self.assertIn("vlan-filtering=\"yes\"", first[2]["on-event"])

    def test_nothing_is_changed_when_it_cannot_be_armed(self):
        self.sw.refuse = "scheduler"
        self.assertIsNone(self.b.apply(cfg()))
        self.assertEqual(self.writes(), [])

    def test_nothing_is_sent_while_an_earlier_rollback_waits(self):
        self.sw.menus["/system/scheduler"].append({".id": "*1", "name": routeros.ROLLBACK})
        self.assertIsNone(self.b.apply(cfg()))
        self.assertEqual(self.writes(), [])

    def test_a_refused_change_is_undone_at_once(self):
        self.sw.refuse = "bridge/port"
        self.assertIs(self.b.apply(cfg({2: {"pvid": 20}})), False)
        self.assertEqual(len(self.sw.scripts), 1)

    def test_an_unconfirmed_change_is_left_to_the_switch(self):
        with mock.patch.object(portcfg, "diff", side_effect=[[(1, "x", False)]] + [[(1, "x", False)]] * 99):
            self.assertIs(self.b.apply(cfg()), False)
        self.assertGreaterEqual(self.clock, self.b.rollback)

    def slow(self, seconds):
        """Every write takes so long; the switch's own rollback is noted when it would run."""
        def call(method, path, body=None, real=self.sw.__call__):
            if method in ("PUT", "PATCH", "DELETE") and "scheduler" not in path:
                self.clock += seconds
                self.late |= self.clock >= self.b.rollback
            return real(method, path, body)
        self.late = False
        self.b.rest = mock.Mock(side_effect=call, timeout=20)

    def test_nothing_is_written_after_the_switch_undid_it(self):
        self.slow(12)
        change = {i: {"name": f"n{i}", "pvid": 20, "status": "disabled"} for i in (1, 2, 3)}
        with self.assertLogs(level="INFO") as said:
            self.assertIs(self.b.apply(cfg(change)), False)
        self.assertFalse(self.late)
        self.assertEqual(len(self.sw.scripts), 1)   # put back at once
        self.assertIn("Raise ROUTEROS_ROLLBACK", "\n".join(said.output))

    def test_a_lost_answer_does_not_hide_a_vlan_that_was_not_written(self):
        """The bridge's own VLAN, which no mapped port is in: the comparison with the controller's config cannot show it."""
        self.sw.menus["/interface/vlan"].append({"interface": "bridge", "vlan-id": "70"})

        def call(method, path, body=None, real=self.sw.__call__):
            if method == "PUT" and body.get("vlan-ids") == "70":
                raise TimeoutError("timed out")
            return real(method, path, body)
        self.b.rest = mock.Mock(side_effect=call, timeout=20)
        self.assertIs(self.b.apply(cfg()), False)
        self.assertFalse([c for c in self.sw.calls if c[0] == "DELETE" and "scheduler" in c[1]])   # left armed

    def several(self, *routed):
        """One entry made by hand for VLANs 20 and 30, with the bridge, which has a VLAN interface in `routed`."""
        self.sw.menus["/interface/bridge/vlan"].append(
            {".id": "*1", "bridge": "bridge", "vlan-ids": "20,30", "tagged": "bridge,ether1,ether2,ether3,sfp9", "untagged": ""})
        self.sw.menus["/interface/vlan"] += [{"interface": "bridge", "vlan-id": str(v)} for v in routed]

    def divided(self, managed):
        """Port 2 leaves VLAN 20 of several(); the writes, once it is seen that VLAN `managed` kept its ports throughout."""
        self.several(managed)
        without = []

        def call(method, path, body=None, real=self.sw.__call__):
            out = real(method, path, body)
            rows = [v for v in self.sw.menus["/interface/bridge/vlan"] if managed in routeros.vlan_ids(v["vlan-ids"])]
            if not {"bridge", "ether1", "sfp9"} <= {m for v in rows for m in routeros.names(v["tagged"])}:
                without.append((method, path))
            return out
        self.b.rest = mock.Mock(side_effect=call, timeout=20)
        self.assertIs(self.b.apply(cfg({2: {"@2": "exclude"}})), True)
        self.assertEqual(without, [])
        self.assertEqual(self.vlans(), {"20": ("bridge,ether1,ether3,sfp9", ""), "30": ("bridge,ether1,ether2,ether3,sfp9", "")})
        return [c[1:] for c in self.writes()]

    def test_an_entry_for_several_vlans_keeps_the_one_the_switch_is_reached_in(self):
        self.assertEqual(self.divided(30)[0], ("/interface/bridge/vlan/*1", {"vlan-ids": "30"}))

    def test_an_entry_for_several_vlans_keeps_the_one_the_switch_is_reached_in_when_that_one_changes(self):
        self.assertEqual(self.divided(20)[0], ("/interface/bridge/vlan/*1",
                                               {"vlan-ids": "20", "tagged": "bridge,ether1,ether3,sfp9", "untagged": ""}))

    def test_an_entry_is_not_divided_between_two_vlans_the_switch_is_reached_in(self):
        self.several(20, 30)
        with self.assertLogs("dragoman.routeros", "INFO") as said:
            self.assertIs(self.b.apply(cfg({2: {"@2": "exclude"}})), False)
        self.assertIn("VLAN 30 would be out of the VLAN table for a moment", said.output[-1])
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.sw.menus["/system/scheduler"], [])

    def test_an_entry_whose_vlans_all_change_alike_is_changed_in_place(self):
        self.several()
        self.assertIs(self.b.apply(cfg({2: {"@2": "exclude", "@3": "exclude"}})), True)
        self.assertEqual([c[:2] for c in self.writes()], [("PATCH", "/interface/bridge/vlan/*1")])
        self.assertEqual(self.vlans(), {"20,30": ("bridge,ether1,ether3,sfp9", "")})

    def test_an_answer_lost_on_the_last_change_is_no_reason_to_undo(self):
        def call(method, path, body=None, real=self.sw.__call__):
            out = real(method, path, body)
            if method == "PUT" and "vlan" in path and body["vlan-ids"] == "30":
                raise TimeoutError("timed out")
            return out
        self.b.rest = mock.Mock(side_effect=call, timeout=20)
        self.assertIs(self.b.apply(cfg()), True)

    def test_a_confirmation_whose_answer_is_lost_still_counts(self):
        for name, late in (("with time left", 0), ("in the last seconds", 55)):
            def call(method, path, body=None, real=self.sw.__call__):
                out = real(method, path, body)
                if method == "DELETE" and "scheduler" in path:
                    self.clock += late
                    raise ConnectionResetError("reset")
                return out
            self.b.rest = mock.Mock(side_effect=call, timeout=20)
            with self.subTest(name), self.assertLogs("dragoman.routeros", "INFO") as said:
                self.clock = 0.0
                self.assertIs(self.b.apply(cfg({2: {"name": name}})), True)
                self.assertIn("192.0.2.9 runs the change", said.output[-1])
                self.assertEqual(self.sw.menus["/interface"][1]["comment"], name)

    def test_a_rollback_that_ran_just_before_the_confirmation_is_seen(self):
        def call(method, path, body=None, real=self.sw.__call__):
            if (method, path) == ("GET", "/system/scheduler") and self.writes():   # the switch's script, and its last act
                self.sw.menus["/interface"][1]["comment"] = ""
                self.sw.menus["/system/scheduler"] = []
            return real(method, path, body)
        self.b.rest = mock.Mock(side_effect=call, timeout=20)
        with self.assertLogs("dragoman.routeros", "INFO") as said:
            self.assertIs(self.b.apply(cfg({2: {"name": "PC"}})), False)
        self.assertIn("runs its settings from before the change again", said.output[-1])

    def test_a_change_the_switch_may_undo_is_not_taken_for_applied(self):
        self.b.apply(cfg())
        self.sw.menus["/system/scheduler"].append({".id": "*1", "name": routeros.ROLLBACK})
        self.assertIsNone(self.b.apply(cfg()))   # it runs just this config, for now

    def test_a_comment_unifi_cannot_hold_is_left_alone(self):
        self.sw.menus["/interface"][1]["comment"] = "uplink; core"
        self.assertIs(self.b.apply(cfg({2: {"name": "uplink core", "pvid": 20}})), True)
        self.assertEqual(self.sw.menus["/interface"][1]["comment"], "uplink; core")

    def test_a_forgotten_switch_is_not_repaired(self):
        self.b.apply(cfg({2: {"name": "PC"}}))
        self.b.forgotten()
        self.sw.menus["/interface"][1]["comment"] = "mine"
        with mock.patch.object(routeros.polled, "CHECK_EVERY", 0), mock.patch.object(routeros.polled, "REPAIR_EVERY", 0):
            self.b.tick()
        self.assertEqual(self.sw.menus["/interface"][1]["comment"], "mine")

    def test_other_members_of_a_vlan_stay(self):
        self.sw.menus["/interface/bridge/vlan"] += [
            {".id": "*1", "bridge": "bridge", "vlan-ids": "20,40", "tagged": "bridge,ether3,sfp9", "untagged": ""},
            {".id": "*2", "bridge": "bridge", "vlan-ids": "1", "dynamic": "true", "tagged": "", "untagged": "ether1"},
            {".id": "*3", "bridge": "other", "vlan-ids": "50", "tagged": "x", "untagged": ""}]
        self.sw.menus["/interface/vlan"].append({"interface": "bridge", "vlan-id": "70"})
        self.assertIs(self.b.apply(cfg()), True)
        now = self.vlans()
        self.assertEqual(now["20"][0], "bridge,ether1,ether2,ether3,sfp9")
        self.assertEqual(now["40"][0], "bridge,sfp9")
        self.assertEqual(now["70"][0], "bridge")    # the switch's own VLAN interface keeps working
        self.assertEqual(now["50"][0], "x")

    def test_an_entry_switched_off_by_hand_stays_off(self):
        off = {".id": "*1", "bridge": "bridge", "vlan-ids": "40", "tagged": "bridge,sfp9", "untagged": "", "disabled": "true"}
        self.sw.menus["/interface/bridge/vlan"].append(dict(off))
        self.assertIs(self.b.apply(cfg()), True)    # the controller has no VLAN 40
        table = self.sw.menus["/interface/bridge/vlan"]
        self.assertEqual(table[0], off)
        self.assertEqual(sorted(v["vlan-ids"] for v in table[1:]), ["20", "30"])
        n = len(self.writes())
        self.assertIs(self.b.apply(cfg({2: {"name": "printer"}})), True)
        self.assertEqual([c[1] for c in self.writes()[n:]], ["/interface/*2"])
        self.assertEqual(table[0], off)

    def test_a_vlan_whose_entry_is_switched_off_is_not_sent(self):
        # RouterOS 7.25.3 answers a second entry for the VLAN, beside the disabled one, with "vlan already added".
        off = {".id": "*1", "bridge": "bridge", "vlan-ids": "30,40", "tagged": "bridge,sfp9", "untagged": "", "disabled": "true"}
        self.sw.menus["/interface/bridge/vlan"].append(dict(off))
        with self.assertLogs("dragoman.routeros", "INFO") as said:
            self.assertIs(self.b.apply(cfg()), False)
        self.assertIn("VLAN 30 is wanted on a port, and its entry in the VLAN table is disabled", said.output[-1])
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.sw.menus["/system/scheduler"], [])
        self.assertEqual(self.sw.menus["/interface/bridge/vlan"], [off])

    def test_turning_vlan_filtering_on_is_never_harmless(self):
        self.sw.menus["/interface/bridge"][0]["vlan-filtering"] = "false"
        want = portcfg.parse(cfg(), 3)[0]
        self.assertIn(("switch", False), [(w, h) for w, _, h in portcfg.diff(want, self.b.read_config())])
        self.assertIs(self.b.apply(cfg()), True)
        self.assertEqual(self.writes()[-1][2], {"vlan-filtering": "yes"})   # last, once the VLANs are there

    def test_a_port_outside_the_bridge_is_not_touched(self):
        self.sw.menus["/interface/bridge/port"].pop()
        self.assertIsNone(self.b.apply(cfg()))
        self.assertEqual(self.writes(), [])

    def test_quote_leaves_nothing_to_run(self):
        self.assertEqual(routeros.quote('a" $x;[\\]{}\n'), '"a\\22 \\24x\\3B\\5B\\5C\\5D\\7B\\7D\\0A"')
        self.sw.menus["/interface"][0]["comment"] = '"; /system/reset-configuration; "'
        self.b.read_config()
        self.assertNotIn('"; /system', routeros.restore(self.b._raw, self.b.ports))

    def test_values(self):
        self.assertEqual(routeros.seconds("1w2d3h4m5s"), 604800 + 2 * 86400 + 3 * 3600 + 245)
        self.assertEqual([routeros.mbps(x) for x in ("1Gbps", "2.5Gbps", "100Mbps", None)], [1000, 2500, 100, 0])
        self.assertEqual(routeros.vlan_ids("10,20-22"), {10, 20, 21, 22})

    def test_a_range_that_is_no_vlan_id_is_not_expanded(self):
        self.assertEqual(len(routeros.vlan_ids("1-4094")), 4094)
        for value in ("1-100000", "10,4095", "0", "30-20"):
            with self.subTest(value), self.assertRaisesRegex(ValueError, "not VLAN ids"):
                routeros.vlan_ids(value)
        self.sw.menus["/interface/bridge/vlan"].append(
            {".id": "*1", "bridge": "bridge", "vlan-ids": "1-5000", "tagged": "ether1", "untagged": ""})
        self.assertIsNone(self.b.apply(cfg()))   # as from a switch that did not answer
        self.assertEqual(self.writes(), [])

    def test_read(self):
        self.sw.menus["/interface/bridge/host"] += [
            {"mac-address": "02:00:00:00:00:AA", "vid": "20", "on-interface": "ether1", "dynamic": "true", "local": "false"},
            {"mac-address": "02:00:00:00:00:BB", "on-interface": "ether1", "dynamic": "true", "local": "true"}]
        self.sw.menus["/ip/neighbor"] += [
            {"interface": "ether1,bridge", "mac-address": "02:00:00:00:00:cc", "interface-name": "Port 5",
             "discovered-by": "lldp"},
            {"interface": "ether2,bridge", "mac-address": "02:00:00:00:00:dd", "discovered-by": "cdp,mndp"}]
        self.b.tick()
        row = self.b.table()[0]
        self.assertEqual((row["speed"], row["media"], row["stp_role"], row["stp_state"], row["is_uplink"], row["rx_bytes"]),
                         (2500, "2P5GE", "root", "forwarding", True, 10))
        self.assertEqual([(m["mac"], m["vlan"]) for m in row["mac_table"]], [("02:00:00:00:00:aa", 20)])
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in self.b.lldp()],
                         [("02:00:00:00:00:CC", 1, "Port 5")])
        self.b._read_state(self.sw)
        self.assertEqual(len([c for c in self.sw.calls if c[1].startswith("/ip/neighbor/lldp")]), 1)   # not asked again
        self.assertEqual(self.b.system(), {"uptime": 93784, "cpu": "7", "mem_total": 1000, "mem_used": 600})
        self.assertFalse(self.b.environment()["has_temperature"])

    def test_a_mapped_port_that_does_not_exist_is_named_once(self):
        with self.assertNoLogs("dragoman.routeros", "WARNING"):
            self.b._read_state(self.sw)
        self.b.ports = ["ether1", "ether9", "sfp9"]
        with self.assertLogs("dragoman.routeros", "WARNING") as logs:
            rows = self.b._read_state(self.sw)[0]
            self.b._read_state(self.sw)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("no interface ether9, sfp9;", logs.output[0])
        self.assertEqual([r["up"] for r in rows], [True, False, False])

    def test_its_own_chassis_id(self):
        """The lowest factory MAC, as RouterOS 7.19.4 to 7.25.3 sent it; not one set by hand, and kept if a reading lacks it."""
        for e, orig, now in zip(self.sw.menus["/interface/ethernet"], ("BC:24:11:00:00:50", "02:4D:54:00:01:01", "BC:24:11:00:00:10"),
                                ("00:11:22:00:00:01", "02:4D:54:00:01:01", "BC:24:11:00:00:10")):
            e.update({"orig-mac-address": orig, "mac-address": now})
        self.b._read_state(self.sw)
        self.assertEqual(self.b.chassis, "02:4d:54:00:01:01")
        for e in self.sw.menus["/interface/ethernet"]:
            del e["orig-mac-address"]
        self.b._read_state(self.sw)
        self.assertEqual(self.b.chassis, "02:4d:54:00:01:01")
        self.assertIsNone(routeros.own_chassis([]))

    def test_lldp_neighbours_by_chassis_id(self):
        self.sw.menus["/ip/neighbor/lldp"] = [
            {"interface": "ether2,bridge", "mac-address": "02:00:00:00:00:DD", "lldp-chassis-id": "02:00:00:00:00:DC",
             "lldp-port-id": "Port 1", "lldp-port-description": "Port 1"}]
        self.b.tick()
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in self.b.lldp()],
                         [("02:00:00:00:00:DC", 2, "Port 1")])
        self.assertNotIn("/ip/neighbor", [c[1] for c in self.sw.calls])

    def test_a_refused_chassis_id_request_does_not_fail_the_reading(self):
        def rest(method, path, body=None):
            if path.startswith("/ip/neighbor/lldp"):
                raise routeros.Refused("HTTP 500 no")
            return self.sw(method, path, body)
        self.sw.menus["/ip/neighbor"] = [{"interface": "ether1", "mac-address": "02:00:00:00:00:CC",
                                          "discovered-by": "lldp"}]
        self.assertEqual([n["chassis_id"] for n in self.b._read_state(rest)[2]], ["02:00:00:00:00:CC"])
        self.assertTrue(self.b._chassis_ids)   # asked again at the next reading

    def test_port_recovery(self):
        self.b.port_recovery(2)
        self.assertEqual([c[1:] for c in self.writes()], [("/interface/bridge/port/*A2", {"disabled": v})
                                                          for v in ("yes", "no")])
        self.sw.calls.clear()
        self.sw.menus["/interface/ethernet"][1]["loop-protect-status"] = "disabled"
        self.b.port_recovery(2)
        self.assertEqual([c[1] for c in self.writes()][2:], ["/interface/*2"] * 2)

    def protect(self, *ports):
        self.b.protect = frozenset(ports)
        self.sw.menus["/interface/bridge"][0]["vlan-filtering"] = "true"

    def test_a_protected_port_refuses_the_whole_config(self):
        self.assertIs(self.b.apply(cfg()), True)
        self.protect(1)
        n, sent = len(self.writes()), len(self.sw.calls)
        for change in ({"@3": "exclude"}, {"pvid": 20}, {"name": "x"}, {"status": "disabled"}, {"stp.edge": "enabled"},
                       {"stp.bpdu_guard": "enabled"}):
            with self.subTest(change), self.assertLogs("dragoman.routeros", "INFO") as log:
                self.assertIs(self.b.apply(cfg({1: change, 2: {"pvid": 20}})), False)
                self.assertIn("port 1 is in ROUTEROS_PROTECT and would change", "\n".join(log.output))
        lag = {"opmode": "aggregate", "lag": "1"}
        self.assertIs(self.b.apply(cfg({1: lag, 2: lag})), False)
        self.assertEqual(len(self.writes()), n)
        self.assertFalse([c for c in self.sw.calls[sent:] if c[0] != "GET"])      # no rollback armed either

    def test_other_ports_still_change_beside_a_protected_one(self):
        self.assertIs(self.b.apply(cfg()), True)
        self.protect(1)
        self.assertIs(self.b.apply(cfg({2: {"pvid": 20, "@2": "untagged"}})), True)
        self.assertEqual(self.sw.menus["/interface/bridge/port"][1]["pvid"], "20")
        self.assertEqual(self.vlans()["20"], ("ether1,ether3", ""))

    def test_a_network_removed_in_unifi_does_not_leave_a_protected_trunk(self):
        self.assertIs(self.b.apply(cfg()), True)
        self.protect(1)
        self.assertIs(self.b.apply(cfg({i: {"@3": "exclude"} for i in (1, 2, 3)})), False)
        self.assertEqual(self.vlans()["30"], ("ether1,ether2,ether3", ""))

    def test_vlan_filtering_is_not_turned_on_with_a_protected_port(self):
        self.b.protect = frozenset({1})
        self.assertIs(self.b.apply(cfg()), False)
        self.assertEqual(self.writes(), [])

    def test_a_dry_run_says_a_protected_port_refuses(self):
        self.protect(1)
        self.b.apply_enabled = False
        with self.assertLogs("dragoman", "INFO") as log:
            self.b.apply(cfg({1: {"pvid": 20}}))
        self.assertIn("REFUSED: port 1 is in ROUTEROS_PROTECT", "\n".join(log.output))
        self.assertEqual(self.writes(), [])

    def test_a_protected_port_keeps_its_place_in_the_vlan_table(self):
        """What the controller's config cannot express, so the comparison with it does not show that it would be lost."""
        for name, entry, frames in (("tagged in its own pvid", {"tagged": "bridge,ether1", "untagged": ""}, "admit-all"),
                                    ("untagged in the pvid of a port that takes only tagged frames",
                                     {"tagged": "bridge", "untagged": "ether1"}, "admit-only-vlan-tagged")):
            with self.subTest(name):
                self.sw.menus["/interface/bridge/vlan"] = [
                    {".id": "*V1", "bridge": "bridge", "vlan-ids": "1", "dynamic": "false", **entry},
                    *({".id": f"*V{v}", "bridge": "bridge", "vlan-ids": v, "dynamic": "false",
                       "tagged": "ether1,ether2,ether3", "untagged": ""} for v in ("20", "30"))]
                self.sw.menus["/interface/bridge/port"][0]["frame-types"] = frames
                self.protect(1)
                n = len(self.sw.calls)
                one = {1: {"@1": "exclude"}} if frames != "admit-all" else {}
                with self.assertLogs("dragoman.routeros", "INFO") as log:
                    self.assertIs(self.b.apply(cfg({**one, 2: {"pvid": 20, "@2": "untagged"}})), False)
                self.assertIn("port 1 is in ROUTEROS_PROTECT and its place in the VLAN table would change", "\n".join(log.output))
                self.assertFalse([c for c in self.sw.calls[n:] if c[0] != "GET"])

    def test_an_entry_that_only_says_what_the_pvid_does_may_go(self):
        self.sw.menus["/interface/bridge/vlan"] = [
            {".id": "*V1", "bridge": "bridge", "vlan-ids": "1", "dynamic": "false", "tagged": "", "untagged": "bridge,ether1"},
            *({".id": f"*V{v}", "bridge": "bridge", "vlan-ids": v, "dynamic": "false", "tagged": "ether1,ether2,ether3",
               "untagged": ""} for v in ("20", "30"))]
        self.protect(1)
        self.assertIs(self.b.apply(cfg({2: {"pvid": 20, "@2": "untagged"}})), True)
        self.assertEqual(self.vlans()["1"], ("", "bridge"))

    def test_the_bond_of_a_protected_port_is_protected(self):
        self.assertIs(self.b.apply(cfg(self.LAG)), True)
        self.protect(3)
        n = len(self.writes())
        self.assertIs(self.b.apply(cfg({**self.LAG, 1: {"opmode": "aggregate", "lag": "1"}})), False)
        self.b.port_recovery(2)                                   # would disable the whole bond
        self.assertEqual(len(self.writes()), n)
        self.b.port_recovery(1)
        self.assertEqual(len(self.writes()), n + 2)

    def test_no_command_changes_a_protected_port(self):
        self.b.protect, self.b.poe = frozenset({2}), 150
        self.b.tick()
        self.sw.calls.clear()
        self.b.port_recovery(2)
        self.b.power_cycle(2)
        self.assertIs(self.b.set_poe_mode(2, "auto"), True)
        self.assertFalse([c for c in self.sw.calls if c[0] != "GET"])
        self.b.port_recovery(1)
        self.assertEqual(len(self.writes()), 2)

    def test_no_command_changes_a_port_while_the_first_config_is_held(self):
        self.b.poe = 150
        self.b.tick()
        self.b.first.policy = "hold"
        self.b.adopted()
        self.assertIs(self.b.first.held, True)
        self.sw.calls.clear()
        self.b.port_recovery(2)
        self.b.power_cycle(1)
        self.assertFalse([c for c in self.sw.calls if c[0] != "GET"])
        self.b.first.release()
        self.b.port_recovery(2)
        self.b.power_cycle(1)
        self.assertEqual(len([c for c in self.sw.calls if c[0] != "GET"]), 3)

    LAG = {2: {"opmode": "aggregate", "lag": "1", "pvid": 20, "@1": "exclude", "@2": "untagged"},
           3: {"opmode": "aggregate", "lag": "1", "name": "second"}}

    def test_an_aggregation_is_made_used_and_dissolved(self):
        self.assertIs(self.b.apply(cfg(self.LAG)), True)
        bond = self.sw.menus["/interface/bonding"][0]
        self.assertEqual((bond["name"], bond["slaves"], bond["mode"]), ("dragoman-lag1", "ether2,ether3", "802.3ad"))
        ports = {p["interface"]: p for p in self.sw.menus["/interface/bridge/port"]}
        self.assertEqual(sorted(ports), ["dragoman-lag1", "ether1"])   # the members left the bridge for the bond
        self.assertEqual(ports["dragoman-lag1"]["pvid"], "20")         # the lowest member's VLANs
        self.assertEqual(self.vlans(), {"20": ("ether1", ""), "30": ("dragoman-lag1,ether1", "")})
        n = len(self.writes())
        self.assertIs(self.b.apply(cfg(self.LAG)), True)
        self.assertEqual(len(self.writes()), n)
        self.b.tick()
        rows = self.b.table()
        self.assertEqual([(r.get("lag_idx"), r.get("aggregate_num_ports"), r.get("aggregated_by")) for r in rows],
                         [(None, None, None), (1, 2, None), (1, None, 2)])
        self.assertEqual(rows[1]["partner_system_id"], "02:00:00:00:00:EE")
        self.assertIs(self.b.apply(cfg()), True)
        self.assertEqual(self.sw.menus["/interface/bonding"], [])
        self.assertEqual(sorted(p["interface"] for p in self.sw.menus["/interface/bridge/port"]), ["ether1", "ether2", "ether3"])
        self.assertEqual(self.vlans()["30"], ("ether1,ether2,ether3", ""))

    def test_the_order_ports_change_bonds(self):
        raw = mock.Mock(ports={n: {".id": n} for n in ("a", "b", "c", "d", "L1", "L2")},
                        bonds={"L1": {".id": "L1"}, "L2": {".id": "L2"}})
        ops, added = routeros.regroup({"L1": ["a", "b"], "L2": ["c", "d", "e"]}, {"L1": ["a", "b", "e"], "L2": ["c", "d"]}, raw)
        self.assertEqual([o[2]["slaves"] for o in ops], ["a,b", "c,d,e"])   # L1 gives e up before L2 takes it
        self.assertEqual(added, [])
        ops, added = routeros.regroup({}, {"L1": ["a", "b"]}, raw)
        self.assertEqual([o[0] for o in ops], ["DELETE", "DELETE"])
        self.assertEqual(added, ["a", "b"])

    def test_the_rollback_of_an_aggregation_builds_the_old_ports_again(self):
        self.sw.refuse = "bridge/vlan"
        self.assertIs(self.b.apply(cfg(self.LAG)), False)
        script = self.sw.scripts[0]
        gone, back = script.index('/interface/bonding/remove [find where name="dragoman-lag1"]'), \
            script.index('/interface/bridge/port/add bridge="bridge" interface="ether2"')
        self.assertLess(gone, back)
        self.sw = self.b.rest = FakeSwitch()
        self.b.apply(cfg(self.LAG))
        self.sw.refuse = "bridge/vlan"
        self.assertIs(self.b.apply(cfg()), False)   # dissolving it: its ports are in the bridge again by then
        script = self.sw.scripts[0]
        self.assertLess(script.index('/interface/bridge/port/remove [find where interface="ether3"]'),
                        script.index('/interface/bonding/add name="dragoman-lag1"'))
        self.sw = self.b.rest = FakeSwitch()
        self.sw.refuse = "bridge/port"
        self.b.apply(cfg({2: {"pvid": 20}}))
        self.assertNotIn("bonding", self.sw.scripts[0])   # no aggregation: nothing of the kind is touched

    def test_a_bond_made_by_hand_is_not_touched(self):
        self.sw.menus["/interface/bonding"].append({".id": "*B", "name": "bond1", "slaves": "ether2,ether3"})
        del self.sw.menus["/interface/bridge/port"][1:]
        self.assertIsNone(self.b.apply(cfg()))
        self.assertEqual(self.writes(), [])

    def test_igmp_snooping_and_loop_protection(self):
        text = cfg({2: {"keepalive": "enabled"}}) + "\nswitch.vlan.1.igmp_snooping=true"
        self.assertIs(self.b.apply(text), True)
        self.assertEqual(self.sw.menus["/interface/bridge"][0]["igmp-snooping"], "yes")
        self.assertEqual(self.sw.menus["/interface/ethernet"][1]["loop-protect"], "on")
        self.assertIs(self.b.apply(cfg()), True)
        self.assertEqual(self.sw.menus["/interface/bridge"][0]["igmp-snooping"], "no")
        self.assertEqual(self.sw.menus["/interface/ethernet"][1]["loop-protect"], "default")
        self.b.withhold(["igmp-snooping"])
        n = len(self.writes())
        self.assertIs(self.b.apply(cfg() + "\nswitch.vlan.1.igmp_snooping=true"), True)
        self.assertEqual(len(self.writes()), n)

    def test_a_port_the_switch_closed_is_reported(self):
        self.sw.menus["/interface/bridge/port"][0][".about"] = "received BPDU frame, manual bridge port re-enable is required"
        self.sw.menus["/interface/ethernet"][1]["loop-protect-status"] = "disabled"
        self.b.tick()
        self.assertEqual([r.get("error_disabled_reason") for r in self.b.table()], [2, 1, None])

    def test_reset_stats_and_restart(self):
        self.b.clear_counters(2)
        self.b.clear_counters(None)
        self.assertEqual([c[2] for c in self.sw.calls if c[0] == "POST"], [{".id": "*2"}, {".id": "*1,*2,*3"}])
        self.assertIs(self.b.reboot({}), False)
        self.b.allow_reboot = True
        self.assertIs(self.b.reboot({}), True)
        self.assertEqual(self.sw.calls[-1][1], "/system/reboot")

    def test_poe_is_left_alone_unless_asked_for(self):
        self.b.tick()
        self.assertEqual((self.b.poe_ports(), self.b.poe_budget()), ({}, 0))
        self.assertIs(self.b.apply(cfg({1: {"poe": "shutdown"}})), True)
        self.assertFalse([c for c in self.sw.calls if "poe" in c[1]])

    def test_poe(self):
        self.b.poe = 150
        self.sw.menus["/interface/ethernet/poe"].append({".id": "*3", "name": "ether3", "poe-out": "forced-on"})
        self.b.tick()
        self.assertEqual((sorted(self.b.poe_ports()), self.b.poe_budget()), ([1, 2], 150))   # not the forced one
        s = self.b.poe_status()
        self.assertEqual((s[1]["poe_mode"], s[1]["poe_good"], s[1]["poe_power"], s[1]["poe_voltage"], s[1]["poe_current"]),
                         ("auto", True, "6.3", "53.1", "120"))
        self.assertEqual((s[2]["poe_mode"], s[2]["poe_power"]), ("off", "0.00"))
        self.sw.calls.clear()
        self.assertIs(self.b.apply(cfg({1: {"poe": "shutdown"}, 2: {"poe": "shutdown"}})), True)
        self.assertEqual([c[1:] for c in self.writes() if "poe" in c[1]], [("/interface/ethernet/poe/*1", {"poe-out": "off"})])
        self.b.power_cycle(2)
        self.assertEqual(self.sw.calls[-1][1:], ("/interface/ethernet/poe/power-cycle", {".id": "*2", "duration": "5s"}))
        self.b.uplink = 2
        n = len(self.sw.calls)
        self.b.power_cycle(2)
        self.assertEqual(len(self.sw.calls), n)
        self.b.uplink = 1
        self.b._poe[1]["poe-out"] = "auto-on"
        self.sw.calls.clear()
        self.assertIs(self.b.apply(cfg({1: {"poe": "shutdown"}, 2: {"poe": "shutdown"}})), True)
        self.assertFalse([c for c in self.writes() if "poe" in c[1]])


class TransparentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        env = mock.patch.dict(os.environ, {
            "ROUTEROS_HOST": "192.0.2.9", "ROUTEROS_USER": "u", "ROUTEROS_PW": "p", "ROUTEROS_PORTS": "ether1-3",
            "ROUTEROS_TRANSPARENT": "1", "ROUTEROS_PROTECT": "1,3", "ROUTEROS_APPLY": "1", "FIRST_PUSH": "hold"})
        env.start()
        self.addCleanup(env.stop)
        self.b = routeros.RouterOSBackend(self.dir)
        self.sw = self.b.rest = FakeSwitch()
        self.bridge = self.sw.menus["/interface/bridge"][0]
        self.bridge.update({"vlan-filtering": "false", "igmp-snooping": "true"})
        self.port = self.sw.menus["/interface/bridge/port"][1]
        self.port.update({"pvid": "40", "frame-types": routeros.ONLY_TAGGED, "ingress-filtering": "false"})
        self.sw.menus["/interface/bridge/vlan"].append(
            {".id": "*V", "bridge": "bridge", "vlan-ids": "40", "tagged": "ether1", "untagged": "ether2"})

    def test_first_push_compares_only_managed_settings(self):
        self.assertEqual(self.b.capabilities()["switch_caps"]["vlan_caps"], 0)
        self.assertFalse(self.b.offers & {"lacp", "igmp-snooping"})
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertEqual(self.b.apply(cfg({2: {"name": "new"}})), lifecycle.HELD)
        self.assertIn("set these in the controller", "\n".join(logs.output))
        self.assertNotIn("CONTROLLER_URL", "\n".join(logs.output))
        self.assertTrue(self.b.first.held)
        self.assertIs(self.b.apply(cfg(nets=[(1, "untagged")])), True)
        self.assertFalse(self.b.first.held)
        self.assertIs(self.b.apply(cfg({1: {"pvid": 20}, 2: {"@2": "exclude"}})), True)
        self.assertIs(self.b.apply(cfg(nets=[])), True)
        self.assertTrue(all(method == "GET" for method, _, _ in self.sw.calls))
        self.assertFalse(routeros.RouterOSBackend(self.dir).first.held)
        with mock.patch.dict(os.environ, {"ROUTEROS_TRANSPARENT": "0"}):
            full = routeros.RouterOSBackend(self.dir)
            full.rest = self.sw
            with self.assertLogs("dragoman", "INFO") as logs:
                self.assertEqual(full.apply(cfg()), lifecycle.HELD)
            self.assertIn("set CONTROLLER_URL", "\n".join(logs.output))

    def test_enabling_spanning_tree_when_the_bridge_omits_priority(self):
        self.bridge["protocol-mode"] = "none"
        del self.bridge["priority"]
        self.assertIs(self.b.apply(cfg().replace("switch.stp.status=enabled", "switch.stp.status=disabled")), True)
        self.assertIs(self.b.apply(cfg({2: {"name": "desk"}}, priority=4096)), True)
        self.assertEqual((self.bridge["protocol-mode"], self.bridge["priority"]), ("rstp", "0x1000"))
        self.assertEqual(self.sw.menus["/interface"][1]["comment"], "desk")
        script, = [body["on-event"] for method, path, body in self.sw.calls if (method, path) == ("PUT", "/system/scheduler")]
        self.assertIn('protocol-mode="none"', script)
        self.assertIn('priority="0x8000"', script)
        self.assertEqual(self.sw.menus["/system/scheduler"], [])

    def test_port_and_tree_changes_leave_dormant_vlan_settings_alone(self):
        self.assertIs(self.b.apply(cfg()), True)
        change = {2: {"name": "desk", "stp.edge": "enabled", "stp.bpdu_guard": "enabled", "keepalive": "enabled",
                      "status": "disabled", "pvid": 20}}
        self.assertIs(self.b.apply(cfg(change, priority=4096)), True)
        self.assertEqual(self.sw.menus["/interface"][1]["comment"], "desk")
        self.assertEqual(self.sw.menus["/interface"][1]["disabled"], "yes")
        self.assertEqual(self.sw.menus["/interface/ethernet"][1]["loop-protect"], "on")
        self.assertEqual((self.port["edge"], self.port["bpdu-guard"], self.bridge["priority"]), ("yes", "yes", "0x1000"))
        self.assertEqual(self.sw.menus["/system/scheduler"], [])
        self.assertIs(self.b.apply(cfg(nets=[])), True)
        self.assertEqual(self.sw.menus["/interface"][1]["comment"], "")
        self.assertEqual(self.sw.menus["/interface"][1]["disabled"], "no")
        self.assertEqual((self.port["pvid"], self.port["frame-types"], self.port["ingress-filtering"]),
                         ("40", routeros.ONLY_TAGGED, "false"))
        self.assertEqual((self.bridge["vlan-filtering"], self.bridge["igmp-snooping"]), ("false", "true"))
        self.assertEqual(self.sw.menus["/interface/bridge/vlan"][0]["untagged"], "ether2")

    def test_refusal_undo_only_targets_the_changed_port(self):
        self.assertIs(self.b.apply(cfg()), True)
        self.sw.refuse = r"^/interface/\*2$"
        self.assertIs(self.b.apply(cfg({2: {"name": "desk", "stp.edge": "enabled"}})), False)
        script, = self.sw.scripts
        self.assertIn('interface="ether2"] edge="auto"', script)
        self.assertIn('name="ether2"] comment=""', script)
        self.assertNotRegex(script, r"vlan|pvid|frame-types|filtering|ether[13]|bonding|disabled=")

    def test_protection_and_unexpected_filtering_stop_the_whole_push(self):
        self.assertIs(self.b.apply(cfg()), True)
        self.assertIs(self.b.apply(cfg({1: {"status": "disabled"}, 2: {"name": "desk"}})), False)
        self.bridge["vlan-filtering"] = "true"
        self.assertIsNone(self.b.apply(cfg({2: {"name": "desk"}})))
        self.bridge.pop("vlan-filtering")
        self.assertIsNone(self.b.apply(cfg({2: {"name": "desk"}})))
        self.assertTrue(all(method == "GET" for method, _, _ in self.sw.calls))


class ReadOnlyTest(unittest.TestCase):
    """ROUTEROS_READ_ONLY=1 against a switch with VLAN filtering off and a bond made by hand."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "ROUTEROS_HOST": "192.0.2.9", "ROUTEROS_USER": "u", "ROUTEROS_PW": "p", "ROUTEROS_PORTS": "ether1-3",
            "ROUTEROS_READ_ONLY": "1", "ROUTEROS_APPLY": "1", "ROUTEROS_ALLOW_REBOOT": "1", "ROUTEROS_READ_EVERY": "30",
            "ROUTEROS_POE": "150"})
        env.start()
        self.addCleanup(env.stop)
        self.dir = tmp.name
        self.b = routeros.RouterOSBackend(self.dir)
        self.pauses = []
        sleep = mock.patch.object(routeros.time, "sleep", self.pauses.append)
        sleep.start()
        self.addCleanup(sleep.stop)
        self.sw = self.b.rest.rest = FakeSwitch()
        self.sw.menus["/interface/bridge"][0]["vlan-filtering"] = "false"
        self.sw.menus["/interface/bonding"].append({".id": "*B", "name": "bond-up", "slaves": "ether2,ether3",
                                                    "mode": "802.3ad"})
        self.sw.menus["/interface/bridge/port"][1:] = [{".id": "*AB", "interface": "bond-up", "bridge": "bridge"}]

    def changes(self):
        return [c for c in self.sw.calls if c[0] != "GET" and not c[1].endswith("/monitor")]

    def test_a_config_is_taken_and_nothing_sent(self):
        self.b.adopted()
        self.assertIs(self.b.apply(cfg({2: {"pvid": 20}})), True)   # not HELD: the device would stay in Provisioning
        with mock.patch.object(routeros.polled, "CHECK_EVERY", 0):
            self.b.tick()
        self.assertEqual(self.changes(), [])

    def test_an_adoption_while_read_only_is_held_once_applying(self):
        self.b.first.release()   # an earlier adoption's first push went through
        self.b.adopted()
        with mock.patch.dict(os.environ, {"ROUTEROS_READ_ONLY": "0"}):
            later = routeros.RouterOSBackend(self.dir)
        later.rest = FakeSwitch()
        self.assertIs(later.first.held, True)
        self.assertIsNot(later.apply(cfg({2: {"pvid": 20}})), True)
        self.assertEqual([c for c in later.rest.calls if c[0] != "GET"], [])

    def test_applying_again_after_read_only_is_held(self):
        self.b.first.release()   # in service, applying, before read-only; never adopted again
        routeros.RouterOSBackend(self.dir)
        with mock.patch.dict(os.environ, {"ROUTEROS_READ_ONLY": "0"}):
            later = routeros.RouterOSBackend(self.dir)
        later.rest = FakeSwitch()
        self.assertIsNot(later.apply("switch.port.1.name=Port 1\n"), True)   # what a device without features is sent
        self.assertEqual([c for c in later.rest.calls if c[0] != "GET"], [])

    def test_no_command_reaches_the_switch(self):
        self.b.poe = 150
        self.b.tick()
        for cmd in ({"cmd": "port-recovery", "port": 1}, {"cmd": "clear-counters", "port": 1}, {"cmd": "clear-all-counters"},
                    {"cmd": "power-cycle", "port": 1}):
            self.b.command(cmd)
        self.assertIs(self.b.reboot({}), False)
        self.assertEqual(self.changes(), [])

    def test_the_guard_refuses_every_write(self):
        for method, path in (("PUT", "/system/scheduler"), ("PATCH", "/interface/*1"), ("DELETE", "/interface/bonding/*B"),
                             ("POST", "/execute"), ("POST", "/system/reboot"), ("POST", "/interface/reset-counters")):
            with self.assertRaises(routeros.Refused):
                self.b.rest(method, path, {})
        self.assertEqual(self.sw.calls, [])

    def test_no_feature_is_offered(self):
        self.assertEqual(self.b.features, frozenset())
        self.assertFalse(self.b.capabilities()["switch_caps"]["feature_caps"])

    def test_no_poe_is_offered(self):
        self.b.tick()
        self.assertEqual((self.b.poe_ports(), self.b.poe_budget()), ({}, 0))
        self.assertFalse([c for c in self.sw.calls if "poe" in c[1]])

    def test_a_bond_made_by_hand_is_shown(self):
        self.sw.menus["/interface/bridge/host"].append(
            {"mac-address": "02:00:00:00:00:AA", "on-interface": "bond-up", "dynamic": "true", "local": "false"})
        self.b.tick()
        rows = self.b.table()
        self.assertEqual([(r.get("lag_idx"), r.get("aggregate_num_ports"), r.get("aggregated_by")) for r in rows],
                         [(None, None, None), (1, 2, None), (1, None, 2)])
        self.assertEqual([r["mac_table_count"] for r in rows], [0, 1, 0])
        self.assertTrue(rows[1]["is_uplink"])
        monitored = next(c for c in self.sw.calls if c[1] == "/interface/bridge/port/monitor")
        self.assertIn("*AB", monitored[2][".id"])   # the bond's spanning-tree state stands for its ports

    def test_the_switch_is_read_at_the_interval_asked_for(self):
        with mock.patch.object(routeros.polled.time, "time", side_effect=lambda: self.now):
            self.now = 1000.0
            self.b.tick()
            n = len(self.sw.calls)
            self.now += 29
            self.b.tick()
            self.assertEqual((len(self.sw.calls), self.b.table_stale), (n, True))
            self.now += 1
            self.b.tick()
            self.assertGreater(len(self.sw.calls), n)
            self.assertFalse(self.b.table_stale)

    def test_a_reading_shares_a_connection_and_pauses_before_each_request(self):
        self.b.tick()
        self.assertEqual((set(self.sw.on_shared), self.sw.shared), ({True}, False))
        self.assertEqual(self.pauses, [routeros.PAUSE] * len(self.sw.calls))

    def test_the_spanning_trees_root(self):
        def seen():
            self.b._read_t = 0
            self.b.tick()
            return {k: v for k, v in self.b.environment().items() if k in ("root_switch", "stp_priority")}
        self.assertEqual(seen(), {"root_switch": "02:00:00:00:00:ee", "stp_priority": 32768})
        self.sw.root = {"root-bridge": "true", "bridge-id": "0x1000.02:00:00:00:00:1E",
                        "root-bridge-id": "0x1000.02:00:00:00:00:1E"}
        self.assertEqual(seen(), {"stp_priority": 4096})   # the agent's own MAC stays
        self.sw.root = {"state": "enabled"}                # protocol-mode=none
        self.assertEqual(seen(), {})

    def test_without_an_interval_there_is_no_pause(self):
        self.b.read_every = 0
        self.b.tick()
        self.assertEqual(self.pauses, [])

    def test_a_module_without_a_link_and_its_removal(self):
        self.b.read_every = 0
        self.sw.menus["/interface"][1].update({"default-name": "sfp-sfpplus1", "running": "false"})
        module = self.sw.links["*2"] = {"name": "ether2", "sfp-module-present": "true", "sfp-vendor-name": " Vendor ",
                                       "sfp-vendor-part-number": "10G-SR", "sfp-vendor-revision": "02",
                                       "sfp-vendor-serial": "ABC"}
        self.b.tick()
        copper, cage, _ = self.b.table()
        self.assertNotIn("sfp_found", copper)
        self.assertEqual((cage["up"], cage["speed"]), (False, 0))
        self.assertEqual({k: v for k, v in cage.items() if k.startswith("sfp_")},
                         {"sfp_found": True, "sfp_vendor": "Vendor", "sfp_part": "10G-SR", "sfp_rev": "02", "sfp_serial": "ABC"})
        module["sfp-module-present"] = "false"
        self.b.tick()
        self.assertEqual({k: v for k, v in self.b.table()[1].items() if k.startswith("sfp_")}, {"sfp_found": False})

    def test_a_linked_qsfp_lane_is_not_an_empty_cage_even_if_presence_says_no(self):
        self.sw.menus["/interface"][1]["default-name"] = "qsfpplus1-2"
        self.sw.links["*2"] = {"name": "ether2", "rate": "10Gbps", "sfp-module-present": "false"}
        self.b.tick()
        lane = self.b.table()[1]
        self.assertEqual((lane["up"], lane["speed"], lane["sfp_found"]), (True, 10000, True))

    def test_only_the_readings_the_module_gives(self):
        for i, port in enumerate(self.sw.menus["/interface"][1:], 1):
            port["default-name"] = f"sfp-sfpplus{i}"
        self.sw.links["*2"] = {"name": "ether2", "rate": "10Gbps", "sfp-module-present": "true",
                               "sfp-temperature": "34C", "sfp-tx-power": "-2.31", "sfp-rx-power": "-7.5dBm",
                               "sfp-tx-bias-current": "7.1mA"}
        self.sw.links["*3"] = {"name": "ether3", "rate": "1Gbps", "sfp-temperature": "0", "sfp-rx-power": "N/A",
                               "sfp-tx-power": "bad", "sfp-vendor-serial": " "}
        self.b.tick()
        _, optic, older = self.b.table()
        self.assertEqual((optic["speed"], optic["sfp_temperature"], optic["sfp_txpower"], optic["sfp_rxpower"],
                          optic["sfp_current"]), (10000, 34, -2.31, -7.5, 7.1))
        self.assertEqual({k: v for k, v in older.items() if k.startswith("sfp_")}, {"sfp_found": True, "sfp_temperature": 0})

    def test_only_linked_copper_ports_are_asked_for_their_rate(self):
        self.sw.menus["/interface"][1]["running"] = "false"
        self.b.tick()
        monitored = next(c for c in self.sw.calls if c[1] == "/interface/ethernet/monitor")
        self.assertEqual(monitored[2][".id"], "*1,*3")
        self.assertEqual([r["up"] for r in self.b.table()], [True, False, True])


class SwitchHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # keeps the connection open, as RouterOS does
    seen, connections = [], 0

    def setup(self):
        super().setup()
        SwitchHandler.connections += 1

    def do_GET(self):
        SwitchHandler.seen.append(self.headers.get("Authorization"))
        if self.path == "/rest/slow":
            time.sleep(0.5)
        if self.path == "/rest/drip":   # an answer a byte at a time, each well inside the connection's timeout
            self.send_response(200)
            self.end_headers()
            self.close_connection = True
            with contextlib.suppress(OSError):
                for _ in range(60):
                    self.wfile.write(b" ")
                    time.sleep(0.05)
            return
        if self.path == "/rest/drop":
            self.close_connection = True
            return
        body = b'{"detail": "no such command"}' if self.path == "/rest/bad" else b'{"ok": "true"}'
        self.send_response(400 if self.path == "/rest/bad" else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass   # the refused client hangs up after the handshake


class RestTest(unittest.TestCase):
    """The client against a real HTTPS server on 127.0.0.1."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        SwitchHandler.seen, SwitchHandler.connections = [], 0
        httpd = Server(("127.0.0.1", 0), SwitchHandler)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(*self_signed(self.dir, "switch-a"))
        httpd.socket = self.ctx.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.rest = routeros.Rest("127.0.0.1", httpd.server_address[1], "u", "p", pin.Pins(self.dir))

    def test_requests_share_a_connection_only_inside_with(self):
        with self.rest:
            for _ in range(3):
                self.assertEqual(self.rest("GET", "/x"), {"ok": "true"})
        self.assertEqual(SwitchHandler.connections, 1)
        self.rest("GET", "/x")
        self.rest("GET", "/x")
        self.assertEqual(SwitchHandler.connections, 3)   # a config is read back over a new connection

    def test_an_error_answer_keeps_the_connection(self):
        with self.rest:
            with self.assertRaisesRegex(routeros.Refused, "HTTP 400 no such command"):
                self.rest("GET", "/bad")
            self.rest("GET", "/x")
        self.assertEqual(SwitchHandler.connections, 1)

    def test_a_lost_connection_is_an_oserror_and_the_next_request_connects_again(self):
        with self.rest:
            with self.assertRaises(OSError):
                self.rest("GET", "/drop")
            self.assertEqual(self.rest("GET", "/x"), {"ok": "true"})
        self.assertEqual(SwitchHandler.connections, 2)

    def test_the_timeout_can_change_between_requests(self):
        for shared in (False, True):   # a change to the switch gets no longer than its rollback leaves (push())
            with self.subTest(shared=shared), self.rest if shared else contextlib.nullcontext():
                self.rest.timeout = routeros.TIMEOUT
                self.assertEqual(self.rest("GET", "/slow"), {"ok": "true"})
                self.rest.timeout = 0.1
                with self.assertRaises(TimeoutError):
                    self.rest("GET", "/slow")

    def test_an_answer_a_byte_at_a_time_does_not_hold_the_agent(self):
        for shared in (False, True):
            with self.subTest(shared=shared), self.rest if shared else contextlib.nullcontext(), \
                    mock.patch.object(routeros.webread, "ANSWER_TIME", 0.3):
                began = time.monotonic()
                with self.assertRaises(routeros.webread.AnswerTooSlow):
                    self.rest("GET", "/drip")
                self.assertLess(time.monotonic() - began, 5)
                self.assertEqual(self.rest("GET", "/x"), {"ok": "true"})   # over a new connection

    def test_another_certificate_never_gets_the_password(self):
        with self.rest:
            self.rest("GET", "/x")
            with self.assertRaises(OSError):
                self.rest("GET", "/drop")
            self.ctx.load_cert_chain(*self_signed(self.dir, "switch-b"))
            SwitchHandler.seen = []
            with self.assertLogs("dragoman.pin", "ERROR"):
                for _ in range(2):
                    with self.assertRaises(pin.PinMismatch):
                        self.rest("GET", "/x")
        self.assertEqual(SwitchHandler.seen, [])


class NeighbourTest(unittest.TestCase):
    ENTRY = {"interface": "ether1,bond-up,bridge", "mac-address": "02:00:00:00:01:00", "interface-name": "SFP_ 7",
             "discovered-by": "lldp"}

    def chassis(self, *hosts):
        return routeros.neighbours([self.ENTRY], ["ether1"], hosts)[0]["chassis_id"]

    def test_the_device_mac_is_one_below_when_the_switch_knows_it(self):
        self.assertEqual(self.chassis({"mac-address": "02:00:00:00:00:FF", "local": "false"}), "02:00:00:00:00:FF")

    def test_otherwise_it_is_what_routeros_says(self):
        self.assertEqual(self.chassis(), "02:00:00:00:01:00")
        self.assertEqual(self.chassis({"mac-address": "02:00:00:00:00:FF", "local": "true"}), "02:00:00:00:01:00")


    def test_the_chassis_id_comes_first(self):
        entry = {"interface": "ether1,bridge", "mac-address": "02:00:00:00:01:00", "lldp-port-id": "Port 7"}
        seen = [{"mac-address": "02:00:00:00:00:FF", "local": "false"}]
        for more, chassis, port in (({"lldp-chassis-id": "02:00:00:00:0a:01"}, "02:00:00:00:0A:01", "Port 7"),
                                    ({"lldp-chassis-id": "core", "lldp-port-description": "SFP_ 7"},
                                     "02:00:00:00:00:FF", "SFP_ 7")):
            n = routeros.neighbours([{**entry, **more}], ["ether1"], seen)[0]
            self.assertEqual((n["chassis_id"], n["port_id"]), (chassis, port))


class ValuesTest(unittest.TestCase):
    def test_bond_numbers(self):
        self.assertEqual(routeros.lag_numbers([{"name": n} for n in ("b", "dragoman-lag1", "a")]),
                         {"dragoman-lag1": 1, "a": 2, "b": 3})

    def test_qsfp_lanes(self):
        self.assertEqual(portcfg.expand_ports("sfp-sfpplus24,qsfpplus1-1-4"),
                         ["sfp-sfpplus24", "qsfpplus1-1", "qsfpplus1-2", "qsfpplus1-3", "qsfpplus1-4"])

    def test_the_switch_chips_temperature(self):
        health = [{"name": "sfp-temperature", "value": "50"}, {"name": "switch-temperature", "value": "39"}]
        self.assertEqual(routeros.RouterOSBackend._temperature(None, lambda *a: health), {"has_temperature": True, "general_temperature": 39})


if __name__ == "__main__":
    unittest.main()
