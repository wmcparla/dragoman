"""The CSS106-5G-1S on the full SwOS backend (docs/swos_full.md, "CSS106"), against a simulated switch: the pages, fields and
widths of a real one on SwOS 2.16, with made-up addresses, VLANs and numbers. It takes a page only as its own web page sends it."""
import copy
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import swos_full
import swos_full_plan as plan
from tests import test_swos, test_swos_full_write
from tests.test_portcfg import cfg
from tests.test_swos_full import mask, name

N, UPLINK = 6, 2
FIELDS = {   # from what index.html of SwOS 2.16 posts when Apply All is pressed
    "link.b": "en nm an spdc dpxc fct", "fwd.b": "vlan vlni dvid fvid vlnh", "rstp.b": "ena", "vlan.b": "vid ivl igmp prt"}
AS_IS, STRIP, ADD, OUT = range(4)
STATS = ("rb rbh tb tbh rup ruph rmp rmph rbp rbph tup tuph tmp tmph tbp tbph rfcs rte rae rr fr rov tur tec tlc").split()


def pages():
    """The switch as it comes: VLAN 1 everywhere, "leave as is", ports not strict. VLAN 30 is made by hand on 2 and 3."""
    zero = [0] * N
    return {
        "link.b": {"nm": [name(f"Port{i}") for i in range(1, 6)] + [name("SFP")], "en": 63, "lnk": mask(2), "spd": [3, 2, 3, 3, 3, 2],
                   "dpx": mask(2, 6), "an": 63, "spdc": zero, "dpxc": 62, "fct": 63, "poe": zero, "prio": zero, "poes": zero,
                   "curr": zero, "pwr": zero},
        "fwd.b": {"ir": zero, "or": zero, "fp1": 62, "lck": 0, "imr": 0, "mrto": 1, "vlan": [1] * N, "vlnh": [1] * N, "vlni": zero,
                  "fvid": 0, "dvid": [1] * N, "srt": zero, "suni": 0},
        "vlan.b": [{"vid": 1, "prt": [AS_IS] * N, "ivl": 0, "igmp": 0},
                   {"vid": 30, "prt": [OUT, AS_IS, ADD, OUT, OUT, OUT], "ivl": 1, "igmp": 1}],
        "rstp.b": {"rpc": zero, "cst": [0, 20000, 0, 0, 0, 20000], "ena": 63, "rstp": 63, "p2p": 61, "edge": 0, "lrn": 2, "fwd": 2,
                   "role": [3] * N},
        "sys.b": {"upt": 21342, "temp": 0, "brd": name("CSS106-5G-1S"), "ver": name("2.16"), "ivl": 0},
        "!stats.b": {k: [0, 9, 0, 0, 0, 0] if k == "rb" else zero for k in STATS},
        "sfp.b": {"vnd": name("ACME      "), "pnr": name("SX-1G"), "rev": name("    "), "ser": name("SN1"), "dat": "", "typ": "",
                  "wln": 85000, "tmp": 21, "vcc": 3329, "tbs": 13, "tpw": 3168, "rpw": 1},
        "!dhost.b": [{"adr": "020000000001", "vid": 0, "prt": 1}, {"adr": "020000000002", "vid": 30, "prt": 1}],
    }


class Case(unittest.TestCase):
    sent = test_swos_full_write.Case.sent

    def start(self, change=None, drop=(), **env):
        s = self.switch = test_swos.Switch(drop=drop)
        s.pages, s.requests, s.wrong, s.bodies, s.states = pages(), [], [], [], []
        s.RequestHandlerClass = test_swos_full_write.Handler
        if change:
            change(s.pages)
        self.before = copy.deepcopy(s.pages)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"SWOS_HOST": "127.0.0.1", "SWOS_PORT": str(s.server_address[1]), "SWOS_USER": "admin", "SWOS_PW": "secret",
               "SWOS_UPLINK": str(UPLINK), "SWOS_POE_BUDGET": "0", "SWOS_PROTECT": "", "SWOS_APPLY": "1", "SWOS_SHOW_VLANS": "0",
               "FIRST_PUSH": "apply", **env}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(swos_full, "CONFIRM", 0.05),
                  mock.patch.object(swos_full.time, "sleep", lambda s: None),
                  mock.patch.dict(test_swos_full_write.FIELDS, FIELDS)):
            p.start()
            self.addCleanup(p.stop)
        self.b = swos_full.SwosFullBackend(tmp.name)
        return self.b

    def apply(self, vids=(1, 30), **changes):
        """Push the controller's config: every port as UniFi has a new one, all networks, but for `changes`."""
        ports = {}
        for i in range(1, N + 1):
            want = {"native": 1, "tagged": {30} if i in (2, 3) else set(), "name": f"Port {i}", "stp": True, "enabled": True,
                    **changes.get(f"p{i}", {})}
            ports[i] = {"pvid": want["native"] or "", "name": want["name"], "status": "enabled" if want["enabled"] else "disabled",
                        "stp.port_mode": "enabled" if want["stp"] else "disabled",
                        **{f"@{n}": "untagged" if v == want["native"] else "tagged" if v in want["tagged"] else "exclude"
                           for n, v in enumerate(vids, 1)}}
        with self.assertLogs("dragoman", "INFO") as logs:
            swos_full.log.info("start")
            result = self.b.apply(cfg(ports, nets=[(v, "exclude") for v in vids]))
        self.said = "\n".join(logs.output)
        self.assertEqual(self.switch.wrong, [])
        return result

    def table(self):
        return {v["vid"]: v["prt"] for v in self.switch.pages["vlan.b"]}


class Reading(Case):
    def test_port_table(self):
        self.start(SWOS_APPLY="0")
        self.b.tick()
        rows = {r["port_idx"]: r for r in self.b.table()}
        self.assertEqual(sorted(rows), [1, 2, 3, 4, 5, 6])
        self.assertEqual([(p, r["speed"]) for p, r in rows.items() if r["up"]], [(2, 1000)])
        self.assertEqual([p for p, r in rows.items() if r["media"] == "SFP+"], [6])
        self.assertEqual((rows[2]["rx_bytes"], rows[2]["stp_role"], rows[2]["stp_pathcost"]), (9, "designated", 20000))
        self.assertEqual((rows[6]["sfp_vendor"], rows[6]["sfp_temperature"], rows[6]["sfp_txpower"]), ("ACME", 21, -4.99))
        self.assertEqual([m["vlan"] for m in rows[2]["mac_table"]], [1, 30])      # 0 is the port's default VLAN
        self.assertEqual(self.b._hardware, ("CSS106-5G-1S", "SwOS 2.16"))
        self.assertNotIn(("GET", "lacp.b"), self.switch.requests)

    def test_configuration(self):
        self.start(SWOS_APPLY="0")
        ports = self.b.read_config().ports
        self.assertEqual([(p.native, set(p.tagged)) for p in ports.values()], [(1, set()), (1, {30}), (1, {30})] + [(1, set())] * 3)
        self.assertEqual({p.name for p in ports.values()}, {None})               # "SFP" is a name of the switch's own too

    def test_a_tag_that_does_not_fit_the_default_vlan_is_said(self):
        def change(p):
            p["vlan.b"][0]["prt"][3], p["vlan.b"][1]["prt"][2] = ADD, STRIP
        self.start(change, SWOS_APPLY="0")
        ports = self.b.read_config().ports
        self.assertIn("VLAN 1 leaves tagged", ports[4].odd)
        self.assertIn("VLAN 30 leaves without its tag", ports[3].odd)


class Writing(Case):
    def test_a_config_that_matches_sends_nothing(self):
        self.start()
        self.assertIs(self.apply(), True)
        self.assertEqual(self.sent(), [])

    def test_an_access_port(self):
        self.start()
        self.assertIs(self.apply(p4={"native": 30}), True)
        self.assertEqual(self.sent(), ["vlan.b", "fwd.b", "vlan.b"])
        f = self.switch.pages["fwd.b"]
        self.assertEqual((f["vlan"], f["vlni"], f["dvid"]), ([1, 1, 1, 3, 1, 1], [0, 0, 0, 2, 0, 0], [1, 1, 1, 30, 1, 1]))
        self.assertEqual(self.table(), {1: [AS_IS] * 3 + [OUT] + [AS_IS] * 2, 30: [OUT, AS_IS, ADD, STRIP, OUT, OUT]})
        self.assertEqual({k: v for k, v in self.switch.pages["vlan.b"][1].items() if k != "prt"}, {"vid": 30, "ivl": 1, "igmp": 1})
        for state in self.switch.states:                                          # never strict in a VLAN it is not in
            row = {v["vid"]: v["prt"] for v in state["vlan.b"]}
            self.assertNotEqual(row[state["fwd.b"]["dvid"][3]][3], OUT)

    def test_a_trunk_gets_tags(self):
        self.start()
        self.assertIs(self.apply(p5={"tagged": {30}}), True)
        self.assertEqual(self.table(), {1: [AS_IS] * 6, 30: [OUT, AS_IS, ADD, OUT, ADD, OUT]})
        self.assertIs(self.apply(p5={"native": 30, "tagged": {1}}), True)         # the two VLANs change places
        self.assertEqual([self.table()[v][4] for v in (1, 30)], [ADD, STRIP])

    def test_tagged_only(self):
        self.start()
        self.assertIs(self.apply(p5={"native": None, "tagged": {30}}), True)
        f = self.switch.pages["fwd.b"]
        self.assertEqual((f["vlan"][4], f["vlni"][4], f["dvid"][4], self.table()[1][4], self.table()[30][4]), (3, 1, 1, OUT, ADD))

    def test_a_new_network_comes_to_the_uplink_and_leaves_it(self):
        self.start()
        self.assertIs(self.apply((1, 30, 40), p2={"tagged": {30, 40}}, p4={"native": 40}), True)
        self.assertEqual([v for v in self.switch.pages["vlan.b"] if v["vid"] == 40],
                         [{"vid": 40, "ivl": 0, "igmp": 0, "prt": [OUT, ADD, OUT, STRIP, OUT, OUT]}])
        self.assertEqual([self.table()[v][1] for v in (1, 30)], [AS_IS, AS_IS])   # what the uplink carried is not touched
        self.assertEqual({k: v[1] for k, v in self.switch.pages["fwd.b"].items() if isinstance(v, list)},
                         {k: v[1] for k, v in self.before["fwd.b"].items() if isinstance(v, list)})
        self.assertIs(self.apply(), True)
        self.assertNotIn(40, self.table())

    def test_a_tag_setting_made_by_hand_on_the_uplink_stays(self):
        self.start(lambda p: p["vlan.b"][0]["prt"].__setitem__(UPLINK - 1, ADD))   # rewritten, it could cut the agent off
        new = {"p2": {"tagged": {30, 40}}, "p4": {"tagged": {40}}}
        self.assertIs(self.apply((1, 30, 40), **new), True)
        self.assertEqual([self.table()[v][UPLINK - 1] for v in (1, 30, 40)], [ADD, AS_IS, ADD])
        self.switch.bodies.clear()
        self.assertIs(self.apply((1, 30, 40), **new), True)                       # and it is not tried again
        self.assertEqual(self.sent(), [])

    def test_an_uplink_that_ignores_the_vlan_table_takes_no_new_network(self):
        self.start(lambda p: p["fwd.b"]["vlan"].__setitem__(UPLINK - 1, 0))
        self.assertIs(self.apply((1, 30, 40), p2={"tagged": {30, 40}}, p4={"tagged": {40}}), False)
        self.assertEqual(self.sent(), [])
        self.assertIn("NOT SENT", self.said)

    def test_name_state_and_spanning_tree(self):
        self.start()
        self.assertIs(self.apply(p4={"name": "Desk", "enabled": False, "stp": False}), True)
        self.assertEqual(dict(self.switch.bodies), {
            "link.b": "{en:0x37,nm:['506f727431','506f727432','506f727433','4465736b','506f727435','534650'],an:0x3f,"
                      "spdc:[0x00,0x00,0x00,0x00,0x00,0x00],dpxc:0x3e,fct:0x3f}", "rstp.b": "{ena:0x37}"})

    def test_the_uplink_is_not_changed(self):
        for change in ({"native": 30}, {"enabled": False}, {"tagged": set()}, {"name": "Up"}):
            with self.subTest(change=change):
                self.start()
                self.assertIs(self.apply(p2=change), False)
                self.assertEqual(self.sent(), [])

    def test_a_tag_setting_the_switch_did_not_take_is_undone(self):
        self.start()
        keep = test_swos_full_write.Handler.keep

        def half(handler, page, body):       # answers 200, and leaves port 4 "as is" in VLAN 30
            keep(handler, page, body)
            if page == "vlan.b" and len(handler.server.bodies) < 4:
                handler.server.pages[page][1]["prt"][3] = AS_IS
        with mock.patch.object(test_swos_full_write.Handler, "keep", half):
            self.assertIs(self.apply(p4={"native": 30}), False)
        self.assertIn("vlan.b reads back differently", self.said)
        self.assertEqual({p: self.switch.pages[p] for p in ("vlan.b", "fwd.b")}, {p: self.before[p] for p in ("vlan.b", "fwd.b")})

    def test_odd_tags_on_other_ports_go_back_as_read(self):
        self.start(lambda p: p["vlan.b"][0]["prt"].__setitem__(0, ADD))
        self.assertIs(self.apply(p4={"native": 30}), True)
        self.assertEqual(self.table()[1][0], ADD)

    def test_a_layout_it_does_not_know_is_not_written(self):
        for change in (lambda p: p["sys.b"].update(brd=name("CSS106-1G-4P-1S")), lambda p: p["vlan.b"][0]["prt"].__setitem__(5, 4),
                       lambda p: p["vlan.b"][0].update(new=1), lambda p: p["fwd.b"].pop("vlnh")):
            with self.subTest():
                self.start(change)
                self.assertIs(self.apply(p4={"native": 30}), False)
                self.assertEqual(self.sent(), [])

    def test_what_the_web_page_sends(self):
        self.assertEqual({"link.b": plan.CSS106.link, "fwd.b": plan.CSS106.fwd, "vlan.b": plan.CSS106.vlan, "rstp.b": plan.RSTP},
                         {k: tuple(v.split()) for k, v in FIELDS.items()})


if __name__ == "__main__":
    unittest.main()
