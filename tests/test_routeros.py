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
            "/ip/neighbor": [], "/system/health": {"state": "disabled"},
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
        if path.endswith("/monitor"):
            return [{"name": "ether1", "rate": "2.5Gbps", "full-duplex": "true"}] if "ethernet" in path else \
                [{"interface": "ether1", "role": "root-port", "forwarding": "true", "actual-path-cost": "8000",
                  "edge-port": "false"}]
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
        self.assertEqual([c[2] for c in self.writes()], [{"disabled": "yes"}, {"disabled": "no"}])


if __name__ == "__main__":
    unittest.main()
