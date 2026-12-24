"""The MikroTik backend (agent/routeros.py, docs/routeros.md). The answers have the shape a RouterOS 7.25.3 CHR gave;
FakeSwitch keeps its state the way RouterOS does, rollback scheduler included."""
import os
import re
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import portcfg
import routeros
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

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.refuse and re.search(self.refuse, path) and method != "GET":
            raise routeros.Refused(f"{method} {path}: HTTP 400 no")
        if path == "/execute":
            self.scripts.append(body["script"])
            self.menus["/system/scheduler"] = []
            return {"ret": ""}
        if path == "/interface/bonding/monitor":
            return [{"active-ports": "ether2,ether3", "lacp-partner-system-id": "02:00:00:00:00:EE"}]
        if path == "/interface/ethernet/poe/monitor":
            return [{"name": "ether1", "poe-out": "auto-on", "poe-out-status": "powered-on", "poe-out-voltage": "53.1V",
                     "poe-out-current": "120mA", "poe-out-power": "6.3W"},
                    {"name": "ether2", "poe-out": "off", "poe-out-status": "disabled"}]
        if path.endswith("/monitor"):
            return [{"name": "ether1", "rate": "2.5Gbps", "full-duplex": "true"}] if "ethernet" in path else \
                [{"interface": "ether1", "role": "root-port", "forwarding": "true", "actual-path-cost": "8000",
                  "edge-port": "false"}]
        if method == "POST":
            return []
        if method == "GET":
            return self.menus[path]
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

    def test_a_lost_answer_does_not_hide_a_lost_vlan(self):
        """An entry for several VLANs is written again one by one; the one for a port outside ROUTEROS_PORTS is lost."""
        self.sw.menus["/interface/bridge/vlan"].append(
            {".id": "*1", "bridge": "bridge", "vlan-ids": "20,99", "tagged": "sfp9", "untagged": ""})

        def call(method, path, body=None, real=self.sw.__call__):
            if method == "PUT" and body.get("vlan-ids") == "99":
                raise TimeoutError("timed out")
            return real(method, path, body)
        self.b.rest = mock.Mock(side_effect=call, timeout=20)
        self.assertIs(self.b.apply(cfg()), False)
        self.assertFalse([c for c in self.sw.calls if c[0] == "DELETE" and "scheduler" in c[1]])   # left armed

    def test_an_answer_lost_on_the_last_change_is_no_reason_to_undo(self):
        def call(method, path, body=None, real=self.sw.__call__):
            out = real(method, path, body)
            if method == "PUT" and "vlan" in path and body["vlan-ids"] == "30":
                raise TimeoutError("timed out")
            return out
        self.b.rest = mock.Mock(side_effect=call, timeout=20)
        self.assertIs(self.b.apply(cfg()), True)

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
        self.assertEqual(self.b.system(), {"uptime": 93784, "cpu": "7", "mem_total": 1000, "mem_used": 600})
        self.assertFalse(self.b.environment()["has_temperature"])

    def test_port_recovery(self):
        self.b.port_recovery(2)
        self.assertEqual([c[1:] for c in self.writes()], [("/interface/bridge/port/*A2", {"disabled": v})
                                                          for v in ("yes", "no")])
        self.sw.calls.clear()
        self.sw.menus["/interface/ethernet"][1]["loop-protect-status"] = "disabled"
        self.b.port_recovery(2)
        self.assertEqual([c[1] for c in self.writes()][2:], ["/interface/*2"] * 2)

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


if __name__ == "__main__":
    unittest.main()
