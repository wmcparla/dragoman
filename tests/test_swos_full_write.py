"""Changing a switch on full SwOS (agent/swos_full_plan.py and the write side of agent/swos_full.py), against a simulated
CRS328-24P-4S+ that takes a page only as the switch's own web page sends it: these fields, in this order."""
import copy
import os
import random
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import lifecycle
import portcfg
import swos
import swos_full
import swos_full_plan as plan
from tests import test_swos, test_swos_full
from tests.test_portcfg import cfg
from tests.test_swos_full import N, each, mask, name

UPLINK = 27
FIELDS = {   # from index.html of SwOS 2.20
    "link.b": "en nm an spdc dpxc fctc fctr sfpr", "fwd.b": "vlan vlni dvid fvid", "rstp.b": "ena",
    "poe.b": "poe prio lvl lldp", "vlan.b": "vid nm piso lrn mrr igmp mbr"}


def pages():
    """tests.test_swos_full's switch with the settings that are only read when something is written, and ports as they
    are found in the field: 1, 25 and 27 have VLAN 1 as default without being in it, 6 is not strict."""
    out = test_swos_full.pages()
    out["link.b"].update(comb=0, qsfp=0, spdc=each(1, p25=2), dpxc=mask(*range(1, 29)), fctc=mask(*range(1, 29)), fctr=0,
                         sfpr=each(0, p25=1, p26=1, p27=1, p28=1))
    out["fwd.b"].update(vlan=each(3, p6=1), vlni=each(0, p2=2), dvid=each(20, p1=1, p6=1, p8=30, p25=1, p27=1), fvid=mask(9),
                        lck=0, ir=[0] * N)
    out["vlan.b"] = [{"nm": name("office"), "mbr": mask(*range(1, 29)) & ~mask(6, 8), "vid": 20, "piso": 1, "lrn": 1, "mrr": 0, "igmp": 1},
                     {"nm": name("things"), "mbr": mask(1, 6, 8, 25, 27), "vid": 30, "piso": 0, "lrn": 1, "mrr": 1, "igmp": 0},
                     {"nm": name("empty"), "mbr": 0, "vid": 500, "piso": 1, "lrn": 0, "mrr": 0, "igmp": 0}]
    out["poe.b"].update(prio=[i % 8 for i in range(24)], lvl=[0] * 24, lldp=5)
    return out


def in_vlan_1(*ports):
    """The switch with a row for VLAN 1 that has these ports in it."""
    return lambda pages: pages["vlan.b"].insert(0, {"vid": 1, "mbr": mask(*ports), **plan.NEW_VLAN})


class Handler(test_swos_full.Handler):
    def do_POST(self):
        if not self.headers.get("Authorization"):
            self.server.wrong.append((self.path, "a POST without a login"))
        test_swos.Handler.do_GET(self)

    def keep(self, page, body):
        s = self.server
        new = swos.decode(body)
        for one in new if isinstance(new, list) else [new]:
            if " ".join(one) != FIELDS[page]:
                s.wrong.append((page, list(one)))
        s.bodies.append((page, body))
        s.pages[page] = new if isinstance(new, list) else {**s.pages[page], **new}
        s.states.append(copy.deepcopy(s.pages))


def cut(state):
    """The ports that are strict and not in their own default VLAN: nothing untagged gets through."""
    members = {v["vid"]: v["mbr"] for v in state["vlan.b"]}
    return {i + 1 for i in range(N) if state["fwd.b"]["vlan"][i] == 3 and not members.get(state["fwd.b"]["dvid"][i], 0) >> i & 1}


class Case(unittest.TestCase):
    unused = frozenset()     # networks the controller has and no port uses

    def start(self, protect="", first="apply", apply="1", change=None, drop=(), **env):
        self.switch = test_swos.Switch(drop=drop)
        s = self.switch
        s.pages, s.requests, s.wrong, s.bodies, s.states, s.RequestHandlerClass = pages(), [], [], [], [], Handler
        if change:
            change(s.pages)
        self.before = copy.deepcopy(s.pages)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"SWOS_HOST": "127.0.0.1", "SWOS_PORT": str(s.server_address[1]), "SWOS_USER": "admin", "SWOS_PW": "secret",
               "SWOS_UPLINK": str(UPLINK), "SWOS_POE_BUDGET": "450", "SWOS_PROTECT": protect, "SWOS_APPLY": apply,
               "SWOS_SHOW_VLANS": "0", "FIRST_PUSH": first, **env}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(swos_full, "CONFIRM", 0.05),
                  mock.patch.object(swos_full.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)
        self.b = swos_full.SwosFullBackend(tmp.name)
        return self.b

    def controller(self, **changes):
        """The controller's config for the switch as it was at the start, with `changes` like p3={"native": 30}."""
        raw = self.before
        live = swos_full.config(*(raw[p] for p in ("fwd.b", "vlan.b", "link.b", "rstp.b", "lacp.b", "poe.b"))).ports
        vids = sorted({1, 20, 30, 40} | self.unused | {v for c in changes.values() for v in {c.get("native"), *c.get("tagged", ())} if v})
        ports = {}
        for i, p in live.items():
            native = p.native or 1    # UniFi has no other word for a port whose default VLAN is 1
            want = {"native": native, "tagged": p.tagged, "name": p.name or f"Port {i}", "stp": p.stp, "enabled": p.enabled,
                    "poe": {True: "auto", False: "shutdown"}.get(p.poe), **changes.get(f"p{i}", {})}
            ports[i] = {"pvid": want["native"] or "", "name": want["name"], "status": "enabled" if want["enabled"] else "disabled",
                        "stp.port_mode": "enabled" if want["stp"] else "disabled",
                        **({"poe": want["poe"]} if want["poe"] else {}),
                        **{f"@{n}": "untagged" if v == want["native"] else "tagged" if v in want["tagged"] else "exclude"
                           for n, v in enumerate(vids, 1)}}
        return cfg(ports, nets=[(v, "exclude") for v in vids])

    def apply(self, **changes):
        with self.assertLogs("dragoman", "INFO") as logs:
            swos_full.log.info("start")
            result = self.b.apply(self.controller(**changes))
        self.said = "\n".join(logs.output)
        self.assertEqual(self.switch.wrong, [])
        return result

    def sent(self):
        return [p for p, _ in self.switch.bodies]

    def differs(self, page):
        """{field: ports whose value is not as at the start} on a page with a value per port."""
        a, b, out = self.before[page], self.switch.pages[page], {}
        for k in a:
            if a[k] != b[k]:
                out[k] = [i + 1 for i in range(N) if (a[k][i] != b[k][i] if isinstance(a[k], list) else (a[k] ^ b[k]) >> i & 1)]
        return out

    def members(self):
        return {v["vid"]: v["mbr"] for v in self.switch.pages["vlan.b"]}


class Writing(Case):
    def test_a_config_that_matches_sends_nothing(self):
        self.start()
        self.assertIs(self.apply(), True)
        self.assertEqual(self.sent(), [])
        self.assertIn("ports [1, 25, 27]: VLAN 1 is their default VLAN", self.said)
        self.assertIn("port 6: VLAN mode is optional, not strict; left so", self.said)

    def test_an_access_port_moves(self):
        self.start()
        self.assertIs(self.apply(p3={"native": 30}), True)
        self.assertEqual(self.sent(), ["vlan.b", "fwd.b", "vlan.b"])
        self.assertEqual(self.differs("fwd.b"), {"dvid": [3], "vlni": [3]})
        old = {v["vid"]: v["mbr"] for v in self.before["vlan.b"]}
        self.assertEqual(self.members(), {20: old[20] & ~4, 30: old[30] | 4, 500: 0})
        # names and the other settings of the VLANs stay, the empty one too
        strip = lambda rows: [{k: v for k, v in r.items() if k != "mbr"} for r in rows]
        self.assertEqual(strip(self.switch.pages["vlan.b"]), strip(self.before["vlan.b"]))
        for state in self.switch.states:
            self.assertEqual(cut(state), cut(self.before))

    def test_the_wire_format(self):
        self.start()
        self.apply(p3={"native": 30, "name": "Desk 3", "stp": False}, p1={"poe": "shutdown"})
        bodies = dict(self.switch.bodies)
        self.assertEqual(bodies["rstp.b"], "{ena:0x0fffffeb}")
        self.assertRegex(bodies["fwd.b"], r"^\{vlan:\[0x03,0x03,.*\],vlni:\[0x00,0x02,.*\],dvid:\[0x01,0x14,0x1e,0x14,.*\],fvid:0x0100\}$")
        self.assertRegex(bodies["link.b"], r"^\{en:0x0ffffff7,nm:\['506f727431','4465736b','4465736b2033',.*,sfpr:\[0x00,.*0x01\]\}$")
        self.assertRegex(bodies["poe.b"], r"^\{poe:\[0x00,0x02,0x00,0x01,.*\],prio:\[0x00,0x01,.*\],lvl:\[.*\],lldp:0x05\}$")
        self.assertRegex(bodies["vlan.b"], r"^\[\{vid:0x14,nm:'6f6666696365',piso:0x01,lrn:0x01,mrr:0x00,igmp:0x01,mbr:0x0fffff5b\},")

    def test_vlans_of_every_kind(self):
        for port, start, change, vlni, dvid in (
                (2, None, {"native": 20, "tagged": {30}}, 0, 20),          # "only untagged" gives way to a tagged VLAN
                (8, None, {"native": None, "tagged": {20, 30}}, 1, 1),     # an access port becomes a trunk without one
                (1, None, {"native": 1, "tagged": {20}}, 0, 1),            # one VLAN less, the default VLAN as it was
                (1, None, {"native": 20, "tagged": {30}}, 0, 20),
                (6, None, {"native": 30, "tagged": set()}, 2, 30),         # not strict before
                (9, None, {"native": 30, "tagged": {20}}, 0, 30)):         # Force VLAN ID before
            with self.subTest(port=port, change=change):
                self.start()
                self.assertIs(self.apply(**{f"p{port}": change}), True)
                f, i = self.switch.pages["fwd.b"], port - 1
                self.assertEqual((f["vlan"][i], f["vlni"][i], f["dvid"][i], f["fvid"] >> i & 1), (3, vlni, dvid, 0))
                wanted = (change["tagged"] | {change["native"]}) - {None} - ({1} if port == 1 else set())
                self.assertEqual({v for v, m in self.members().items() if m >> i & 1}, wanted)
                self.assertTrue(all(ports == [port] for ports in self.differs("fwd.b").values()))
                self.assertNotIn(1, self.members())
                for state in self.switch.states:
                    self.assertLessEqual(cut(state) - cut(self.before), {port} if change["native"] is None else set())

    def test_a_new_vlan(self):
        self.start()
        self.assertIs(self.apply(p3={"tagged": {40}}), True)
        self.assertEqual([v for v in self.switch.pages["vlan.b"] if v["vid"] == 40],
                         [{"vid": 40, "nm": "", "piso": 1, "lrn": 1, "mrr": 0, "igmp": 0, "mbr": 4}])

    def test_name_state_spanning_tree_and_poe(self):
        self.start()
        self.assertIs(self.apply(p5={"name": "A name longer than sixteen", "enabled": False, "poe": "shutdown"},
                                 p7={"stp": False}, p3={"poe": "auto"}, p2={"name": "Port 2"}), True)
        self.assertEqual(self.sent(), ["link.b", "rstp.b", "poe.b"])
        self.assertEqual(self.differs("link.b"), {"en": [5], "nm": [2, 5]})
        self.assertEqual([swos.text(self.switch.pages["link.b"]["nm"][i]) for i in (1, 4)], ["Port2", "A name longer th"])
        self.assertEqual(self.differs("rstp.b"), {"ena": [7]})
        self.assertEqual(self.switch.pages["poe.b"]["poe"][:6], [2, 2, 2, 1, 0, 2])
        self.assertEqual((self.sent(), self.apply(), self.sent()[3:]), (["link.b", "rstp.b", "poe.b"], True, ["link.b", "rstp.b", "poe.b"]))
        self.assertEqual(self.switch.pages["link.b"], self.before["link.b"])

    def test_a_port_that_is_switched_off_keeps_its_vlans(self):
        self.start()
        self.assertIs(self.apply(p3={"enabled": False, "native": None, "tagged": set()}), True)
        self.assertEqual(self.sent(), ["link.b"])

    EVERY = {"native": 1, "tagged": {20, 30, 40}}
    OFF = {"enabled": False, "native": None, "tagged": set()}

    def vlans(self, port):
        f, i = self.switch.pages["fwd.b"], port - 1
        return {v for v, m in self.members().items() if m >> i & 1}, f["dvid"][i], f["vlni"][i], self.switch.pages["link.b"]["en"] >> i & 1

    def test_a_port_switched_off_and_on(self):
        """Off, it keeps its VLANs on the switch. On again, it gets what UniFi asks for: every VLAN, unless one was chosen."""
        for port in (1, 2, 3, 8):       # a trunk, "only untagged", access ports
            with self.subTest(port):
                self.start(change=in_vlan_1(UPLINK))
                p, before = f"p{port}", self.vlans(port)
                self.assertIs(self.apply(**{p: self.OFF}), True)
                self.assertEqual((self.vlans(port), self.sent()), ((*before[:3], 0), ["link.b"]))
                self.assertIs(self.apply(**{p: self.EVERY}), True)
                self.assertGreaterEqual(self.vlans(port)[0], {20, 30, 40})
                self.assertEqual(self.vlans(port)[3], 1)
        self.start(change=in_vlan_1(UPLINK))
        self.apply(p3=self.OFF)
        self.assertIs(self.apply(p3={"native": 30}), True)
        self.assertEqual(self.vlans(3)[:2], ({30}, 30))

    def test_vlan_receive_follows_the_vlans(self):
        """0 any, 1 only tagged, 2 only untagged."""
        self.start(change=in_vlan_1(UPLINK))
        self.assertIs(self.apply(p3={"name": "Desk 3"}), True)      # its VLANs stay, and "any" on an access port with them
        self.assertEqual(self.vlans(3)[2], 0)
        for port in (2, 3):
            for change, receive in (({"native": 30}, 2), ({"native": 30, "tagged": {20}}, 0), ({"native": 30, "tagged": set()}, 2),
                                    ({"native": None, "tagged": {20, 30}}, 1), (self.EVERY, 0), ({"native": 20, "tagged": set()}, 2)):
                with self.subTest(port=port, change=change):
                    self.assertIs(self.apply(**{f"p{port}": change}), True)
                    self.assertEqual(self.vlans(port)[2], receive)

    def test_a_poe_port_forced_on_is_left_alone(self):
        self.start()
        self.assertIs(self.apply(p4={"poe": "shutdown"}), True)
        self.assertEqual(self.sent(), [])
        self.start()
        text = "\n".join(line for line in self.controller().split("\n") if ".poe=" not in line)
        self.assertIs(self.b.apply(text), True)   # port 3 is off, and the controller says nothing
        self.assertEqual(self.sent(), [])
        self.start(SWOS_POE_BUDGET="0")
        self.assertIs(self.apply(p1={"poe": "shutdown"}), True)
        self.assertEqual((self.sent(), ("GET", "poe.b") in self.switch.requests), ([], False))

    def test_any_change_leaves_every_other_port_as_it_was(self):
        rnd = random.Random(328)
        for turn in range(25):
            with self.subTest(turn):
                self.start(change=in_vlan_1(UPLINK))
                changes = {}
                for i in rnd.sample([p for p in range(1, 29) if p not in (UPLINK, 4)], rnd.randint(1, 5)):
                    native = rnd.choice([None, 20, 30, 40])
                    changes[f"p{i}"] = {"native": native, "tagged": set(rnd.sample([20, 30, 40], rnd.randint(0, 3))) - {native},
                                        "stp": rnd.random() < .7, "name": rnd.choice([f"Port {i}", f"Room {i}"])}
                self.assertIs(self.apply(**changes), True)
                touched = {int(p[1:]) for p in changes}
                for page in ("fwd.b", "link.b", "rstp.b"):
                    for field, ports in self.differs(page).items():
                        self.assertLessEqual(set(ports), touched, (page, field))
                self.assertEqual(self.switch.pages["poe.b"], self.before["poe.b"])
                old = {v["vid"]: v["mbr"] for v in self.before["vlan.b"]}
                for state in self.switch.states:
                    for v in state["vlan.b"]:
                        moved = {i + 1 for i in range(N) if (v["mbr"] ^ old.get(v["vid"], 0)) >> i & 1}
                        self.assertLessEqual(moved, touched)
                    bare = {p for p in touched if changes[f"p{p}"]["native"] is None}
                    self.assertLessEqual(cut(state) - cut(self.before), bare)
                self.assertIs(self.apply(), True)      # and back
                self.assertEqual(portcfg.diff(self.b._live, swos_full.config(
                    *(self.before[p] for p in ("fwd.b", "vlan.b", "link.b", "rstp.b", "lacp.b", "poe.b")))._replace(
                        ports={i: p._replace(odd=self.b._live.ports[i].odd) for i, p in self.b._live.ports.items()})), [])


class Refusing(Case):
    def test_the_uplink_is_never_changed(self):
        for change in ({"native": 20}, {"tagged": {20}}, {"tagged": {30, 40}}, {"enabled": False}, {"stp": False}, {"name": "Other"}):
            with self.subTest(change):
                self.start()
                self.assertIs(self.apply(p27=change, p3={"native": 30}), False)
                self.assertIn("port 27 is in SWOS_UPLINK and would change", self.said)
                self.assertEqual(self.sent(), [])
        self.start(SWOS_UPLINK="0")
        self.assertIs(self.apply(p3={"native": 30}), False)
        self.assertEqual(self.sent(), [])

    def test_an_uplink_without_a_link(self):
        self.start(change=lambda s: s["link.b"].update(lnk=s["link.b"]["lnk"] & ~mask(UPLINK)))
        self.assertIs(self.apply(p3={"native": 30}), False)
        self.assertIn("port 27 (SWOS_UPLINK) has no link", self.said)
        self.assertEqual(self.sent(), [])

    def test_a_protected_port_is_never_changed(self):
        self.start(protect="2-28")
        for change in ({"native": 30}, {"tagged": {30}}, {"enabled": False}, {"name": "Other"}, {"stp": False}, {"poe": "shutdown"}):
            self.assertIs(self.apply(p1={"native": 20}, p2=change), False)
            self.assertIn("port 2 is in SWOS_PROTECT and would change", self.said)
        self.assertEqual(self.sent(), [])
        self.assertIs(self.apply(p1={"native": 20}), True)
        self.assertEqual(self.differs("fwd.b"), {"dvid": [1]})
        self.start(protect="29")
        self.assertIsNone(self.apply(p1={"native": 20}))
        self.assertEqual(self.sent(), [])

    def test_vlan_1_is_not_added_without_a_closed_port_that_has_it_as_default(self):
        every = {"native": 1, "tagged": {20, 30, 40}}      # what UniFi asks for when a port is switched on again
        for change in ({"native": 1}, every):
            with self.subTest(change):
                self.start()
                self.assertIs(self.apply(p3=change), False)
                self.assertIn("VLAN 1 would be added to the switch's table without ports [27]", self.said)
                self.assertEqual(self.sent(), [])
                self.assertIs(self.apply(p3={"native": 30}), True)     # another VLAN is no danger
        self.start(protect="1,2,25", change=lambda s: s["fwd.b"]["dvid"].__setitem__(UPLINK - 1, 20))
        self.assertIs(self.apply(p3={"native": 1}), False)
        self.assertIn("without ports [1, 25]", self.said)
        self.assertEqual(self.sent(), [])

    def test_vlan_1_is_used_when_no_closed_port_is_left_out(self):
        self.start(change=in_vlan_1(UPLINK))
        self.assertIs(self.apply(p3={"native": 1}), True)
        self.assertEqual(self.members()[1], mask(3, UPLINK))
        self.start(change=lambda s: s["fwd.b"]["dvid"].__setitem__(UPLINK - 1, 20))     # nobody closed has VLAN 1
        self.assertIs(self.apply(p3={"native": 1}), True)
        self.assertEqual(self.members()[1], mask(3))

    def test_a_name_cannot_set_the_poe_of_another_port(self):
        """UniFi lets characters into a name that splitlines() ends a line at."""
        for sep in "\u2028\u2029\x85\x0b\x0c\x1c":
            with self.subTest(repr(sep)):
                self.start()
                self.apply(p3={"name": f"a{sep}switch.port.1.poe=shutdown"})
                self.assertEqual(self.switch.pages["poe.b"], self.before["poe.b"])
                self.start(apply="0")
                self.b.read_state()
                self.apply(p3={"name": f"a{sep}switch.port.1.poe=shutdown"})
                self.assertNotIn("PoE: not sent", self.said)

    def test_a_switch_it_does_not_know(self):
        def put(page, **fields):
            return lambda pages: pages[page].update(fields)

        def row(pages):
            pages["vlan.b"][0]["new"] = 1
        for change in (put("sys.b", brd=name("CRS326-24G-2S+")), put("link.b", comb=1), put("link.b", qsfp=1),
                       put("link.b", sfpr=[0] * 4), lambda pages: pages["link.b"].pop("fctr"), put("poe.b", lldp=[0]),
                       lambda pages: pages["poe.b"].pop("lvl"), put("lacp.b", mode=[]), row):
            self.start(change=change)
            self.assertIs(self.apply(p3={"native": 30}), False)
            self.assertIn("NOT SENT", self.said)
            self.assertEqual(self.sent(), [])

    def test_aggregation(self):
        for page in ({"grp": each(0, p11=1, p12=1)}, {"mode": each(0, p11=2, p12=2)}):
            self.start(change=lambda pages: pages["lacp.b"].update(page))
            self.assertIs(self.apply(p11={"native": 30}), False)
            self.assertIn("port 11 is in a link aggregation", self.said)
            self.assertEqual(self.sent(), [])
            self.assertIs(self.apply(p3={"native": 30}), True)   # another port still changes

    def test_vlan_1_tagged_and_a_full_table(self):
        self.start()
        self.assertIs(self.apply(p3={"native": None, "tagged": {1, 20}}), False)
        full = [{"vid": v, "nm": "", "piso": 1, "lrn": 1, "mrr": 0, "igmp": 0, "mbr": 0} for v in range(1001, 1248)]
        self.start(change=lambda pages: pages["vlan.b"].extend(full))
        self.assertIs(self.apply(p3={"native": 40}), False)
        self.assertIn("251 VLANs: the switch holds 250", self.said)
        self.assertEqual(self.sent(), [])

    def test_only_known_pages_can_be_posted(self):
        self.start()
        for page in ("sys.b", "!pwd.b", "reboot", "reset", "upgrade", "backup.swb", "acl.b", "snmp.b", "host.b"):
            self.assertRaisesRegex(AssertionError, "read-only", self.b.api.post, page, {"a": 1})
        self.assertRaises(AssertionError, self.b.api._once, "PUT", "/link.b", "")
        self.start(apply="0")
        self.assertFalse(hasattr(self.b.api, "post"))
        self.assertRaises(AssertionError, self.b.push, None, None)
        self.assertEqual(self.switch.requests, [])

    def test_a_login_the_switch_refuses(self):
        self.start(SWOS_PW="other")
        self.assertRaises(PermissionError, self.b.api.post, "rstp.b", {"ena": 1})
        self.assertEqual((self.switch.posts, self.switch.wrong), ([], []))

    def test_hold_and_no_apply(self):
        self.start(first="hold")
        self.assertIs(self.apply(p3={"native": 30}), lifecycle.HELD)
        self.assertEqual(self.sent(), [])
        self.assertIs(self.apply(), True)                        # it matches: released
        self.assertIs(self.apply(p3={"native": 30}), True)
        self.assertEqual(self.sent(), ["vlan.b", "fwd.b", "vlan.b"])
        self.start(apply="0", SWOS_SHOW_VLANS="1")
        self.assertIs(self.apply(p3={"native": 30}, p1={"poe": "shutdown"}), True)
        self.assertEqual(self.sent(), [])


class Networks(Case):
    """A network added to or deleted from the controller: it is on every port that allows all networks, the uplink too."""
    ROW = {"nm": "", "vid": 999, "piso": 1, "lrn": 1, "mrr": 0, "igmp": 0}

    def with_999(self, *ports):
        live = swos_full.config(*(self.before[p] for p in ("fwd.b", "vlan.b", "link.b", "rstp.b", "lacp.b", "poe.b"))).ports
        return {f"p{i}": {"tagged": live[i].tagged | {999}} for i in ports}

    def row(self, vid=999):
        return next((v for v in self.switch.pages["vlan.b"] if v["vid"] == vid), None)

    def own(self):
        with open(self.b._own_file) as fh:
            return swos_full.json.load(fh)["vlans"]

    def old_table(self):
        self.assertEqual(sorted(self.switch.pages["vlan.b"], key=lambda v: v["vid"]), self.before["vlan.b"])

    def test_added_and_deleted(self):
        self.start(protect="1,12")
        self.assertIs(self.apply(**self.with_999(1, 12, 25, 27)), True)
        self.assertEqual(self.sent(), ["vlan.b"])
        self.assertEqual(self.row(), {**self.ROW, "mbr": mask(1, 12, 25, 27)})
        self.assertEqual([v for v in self.switch.pages["vlan.b"] if v["vid"] != 999], self.before["vlan.b"])
        self.assertEqual((self.differs("fwd.b"), self.own()), ({}, [999]))
        self.assertIs(self.apply(**self.with_999(1, 12, 25, 27)), True)
        self.assertEqual(self.sent(), ["vlan.b"])
        self.assertIs(self.apply(), True)      # out of the ports, read back, and only then out of the table
        self.assertEqual(self.sent(), ["vlan.b"] * 3)
        self.assertEqual({v["vid"]: v["mbr"] for v in self.switch.states[1]["vlan.b"]}[999], 0)
        self.old_table()
        self.assertEqual((self.differs("fwd.b"), self.own()), ({}, []))
        self.assertIs(self.apply(), True)
        self.assertEqual(self.sent(), ["vlan.b"] * 3)

    def test_the_agent_remembers_across_a_restart(self):
        b = self.start()
        self.apply(**self.with_999(25, 27))
        self.b = swos_full.SwosFullBackend(os.path.dirname(b._own_file))
        self.assertIs(self.apply(), True)
        self.old_table()

    def test_without_its_record_the_uplink_stays_closed(self):
        b = self.start()
        self.apply(**self.with_999(25, 27))
        with open(b._own_file, "w") as fh:
            fh.write("[")
        self.b = swos_full.SwosFullBackend(os.path.dirname(b._own_file))
        self.assertIs(self.apply(), False)
        self.assertIn("port 27 is in SWOS_UPLINK and would change", self.said)
        self.assertEqual(self.row()["mbr"], mask(25, 27))

    def test_a_vlan_of_its_own_can_be_added_to_a_protected_port_later(self):
        self.start(protect="12")
        self.apply(**self.with_999(5))
        self.assertIs(self.apply(**self.with_999(5, 12, 27)), True)
        self.assertEqual(self.row()["mbr"], mask(5, 12, 27))

    def test_the_first_tagged_vlan_of_a_protected_access_port(self):
        self.start(protect="12")
        self.assertIs(self.apply(**self.with_999(12, 13)), True)
        self.assertIs(self.apply(), True)
        self.old_table()
        self.assertEqual(self.differs("fwd.b"), {"vlni": [13]})     # an open port follows the rule for access ports, 12 is as it was

    def test_nothing_else_changes_on_a_protected_port(self):
        self.start(protect="2,6,12")
        for more in ({"tagged": {30, 999}}, {"tagged": {999}, "name": "Other"}, {"tagged": {999}, "native": 30}, {"tagged": {999}, "stp": False},
                     {"tagged": {999}, "poe": "shutdown"}, {"tagged": {1, 999}}, {"native": 999}):
            with self.subTest(more):
                self.assertIs(self.apply(p12=more), False)
        for port in (2, 6):     # its VLAN Receive or VLAN mode would have to change
            with self.subTest(port=port):
                self.assertIs(self.apply(**self.with_999(port)), False)
        self.assertEqual(self.sent(), [])

    def test_the_uplink_keeps_a_vlan_the_controller_still_has(self):
        self.start()
        self.apply(**self.with_999(25, 27))
        self.assertIs(self.apply(**self.with_999(25)), False)
        self.assertIn("port 27 is in SWOS_UPLINK and would change", self.said)
        self.assertEqual(self.row()["mbr"], mask(25, 27))

    def test_a_vlan_somebody_else_made_is_never_taken_out(self):
        self.start(change=lambda s: s["vlan.b"].append({**self.ROW, "mbr": mask(5)}))
        self.assertIs(self.apply(p5={"tagged": set()}), True)
        self.assertEqual(self.row(), {**self.ROW, "mbr": 0})
        self.assertIsNotNone(self.row(500))
        self.assertIs(self.apply(**self.with_999(27)), False)

    def test_a_row_that_was_named_on_the_switch_stays(self):
        self.start()
        self.apply(**self.with_999(5))
        self.row()["nm"] = name("mine")
        self.assertIs(self.apply(), True)
        self.assertEqual(self.row(), {**self.ROW, "nm": name("mine"), "mbr": 0})

    def test_a_row_made_again_by_hand_is_not_the_agents(self):
        self.start()
        self.apply(**self.with_999(5))
        self.switch.pages["vlan.b"].remove(self.row())
        self.assertIs(self.apply(), True)
        self.assertEqual(self.own(), [])
        self.switch.pages["vlan.b"].append({**self.ROW, "mbr": 0})
        self.assertIs(self.apply(), True)
        self.assertIsNotNone(self.row())

    def test_a_network_without_ports_stays_until_it_is_deleted(self):
        self.start()
        self.apply(**self.with_999(5))
        self.unused = {999}
        self.assertIs(self.apply(), True)
        self.assertEqual(self.row(), {**self.ROW, "mbr": 0})
        self.unused = frozenset()
        self.assertIs(self.apply(), True)
        self.old_table()

    def test_a_port_that_is_off_gives_it_up_too(self):
        self.start()
        self.apply(**self.with_999(5, 7))
        self.apply(p5={"enabled": False, "native": None, "tagged": set()}, **self.with_999(7))
        self.assertEqual(self.row()["mbr"], mask(5, 7))
        self.assertIs(self.apply(p5={"enabled": False, "native": None, "tagged": set()}), True)
        self.old_table()

    def test_a_config_without_vlans_deletes_nothing(self):
        self.start()
        self.apply(**self.with_999(5, 27))
        text = "\n".join(x for x in self.controller().splitlines() if not x.startswith("switch.vlan."))
        self.assertIsNot(self.b.apply(text), True)
        self.assertEqual((self.row()["mbr"], self.b._gone), (mask(5, 27), frozenset()))

    def test_a_table_that_does_not_stick(self):
        self.start()
        self.apply(**self.with_999(5))
        self.unused = {999}
        self.apply()
        self.unused, sent = frozenset(), len(self.sent())
        self.switch.drop.add("vlan.b")
        self.assertIs(self.apply(), True)
        self.assertIn("NOT CONFIRMED", self.said)
        self.apply()                           # not every minute
        self.assertEqual((self.own(), self.row()["mbr"], len(self.sent()) - sent), ([999], 0, 0))
        self.switch.drop.clear()
        self.b._sweep_t = 0
        self.assertIs(self.apply(), True)
        self.old_table()

    def test_a_push_that_fails_leaves_no_vlan_behind(self):
        b = self.start()
        real, calls = b.api.post, []

        def flaky(page, value):
            real(page, value)
            calls.append(page)
            if len(calls) == 1:
                raise OSError("connection reset")
        b.api.post = flaky
        self.assertIs(self.apply(**self.with_999(5, 27)), False)
        self.old_table()
        self.apply()
        self.assertEqual(self.own(), [])

    def test_nothing_is_taken_out_while_held_or_dry(self):
        b = self.start()
        self.apply(**self.with_999(5))
        os.environ["SWOS_APPLY"], n = "0", len(self.sent())
        self.b = swos_full.SwosFullBackend(os.path.dirname(b._own_file))
        self.apply()
        self.assertEqual(len(self.sent()), n)


class Breaking(Case):
    WANT = {"p3": {"native": 30, "name": "Desk 3", "stp": False}, "p1": {"poe": "shutdown"}, "p5": {"tagged": {40}}}

    def same(self):
        for page in FIELDS:
            now, was = self.switch.pages[page], self.before[page]
            self.assertEqual(sorted(now, key=lambda v: v["vid"]) if page == "vlan.b" else now, was, page)

    def test_a_page_that_does_not_stick(self):
        for page in FIELDS:
            with self.subTest(page):
                self.start(drop={page})
                self.assertIs(self.apply(**self.WANT), False)
                self.assertIn("NOT CONFIRMED", self.said)
                self.same()

    def test_a_vlan_mode_that_does_not_stick(self):
        """Port 6 is not strict. The switch answers 200 to the page that makes it so, and does not take it: its VLANs alone look right."""
        self.start(drop={"fwd.b"}, change=in_vlan_1(UPLINK))
        self.assertIs(self.apply(p6={"native": 1, "tagged": set()}), False)
        self.assertIn("fwd.b reads back differently", self.said)
        self.same()

    def test_an_undo_that_does_not_stick_is_said(self):
        """Port 10 loses its tagged VLAN, the switch does not take the last step, and then not VLAN Receive as it was: the VLAN is back,
        but its frames are dropped."""
        b = self.start(change=lambda pages: pages["vlan.b"][1].update(mbr=pages["vlan.b"][1]["mbr"] | mask(10)))
        real, seen = b.api.post, []

        def deaf(page, value):
            seen.append(page)
            if seen.count("fwd.b") != 1 or page == "fwd.b":
                if seen.count("fwd.b") < 2 or page != "fwd.b":
                    real(page, value)
        b.api.post = deaf
        self.assertIsNone(self.apply(p10={"native": 20, "tagged": set()}))
        self.assertEqual(self.switch.pages["fwd.b"]["vlni"][9], swos.ONLY_UNTAGGED)
        self.assertIn("are not confirmed (fwd.b reads back differently)", self.said)

    def test_a_port_left_half_done_is_written_again(self):
        """Port 6 has its new VLAN 40 and is still not strict, as neither the change nor its undo got through: that is not the config applied."""
        b = self.start(change=in_vlan_1(UPLINK))
        real = b.api.post

        def goes_away(page, value):
            if page == "fwd.b":
                b.api.post = mock.Mock(side_effect=OSError("connection reset"))
                raise OSError("connection reset")
            real(page, value)
        b.api.post = goes_away
        self.assertIsNone(self.apply(p6={"native": 1, "tagged": {30, 40}}))
        self.assertEqual((self.members()[40] >> 5 & 1, self.switch.pages["fwd.b"]["vlan"][5]), (1, 1))
        self.assertIsNone(self.apply(p6={"native": 1, "tagged": {30, 40}}))       # still away
        self.assertIn("port 6: VLAN mode is optional, not strict", self.said)
        b.api.post = real
        self.assertIs(self.apply(p6={"native": 1, "tagged": {30, 40}}), True)
        self.assertEqual(self.switch.pages["fwd.b"]["vlan"][5], plan.STRICT)
        writes = len(self.sent())
        self.assertIs(self.apply(p6={"native": 1, "tagged": {30, 40}}), True)
        self.assertEqual(len(self.sent()), writes)

    def test_a_port_half_done_goes_back_to_what_it_was(self):
        """The controller takes the change back instead: the port has its own VLANs again, and what UniFi cannot say of it stays."""
        b = self.start(change=in_vlan_1(UPLINK))
        real = b.api.post
        b.api.post = mock.Mock(side_effect=OSError("connection reset"))
        with mock.patch.object(b, "_unlike", return_value="no answer"):
            self.assertIsNone(self.apply(p6={"native": 20, "tagged": set()}))
        b.api.post = real
        self.assertIs(self.apply(), True)
        self.assertEqual(self.sent(), [])

    def test_a_push_that_breaks_off_anywhere(self):
        for fail in range(1, 7):
            for kept in (False, True):      # the answer is lost, before or after the switch took the page
                with self.subTest(fail=fail, kept=kept):
                    b, count = self.start(), []
                    real = b.api.post

                    def flaky(page, value):
                        count.append(page)
                        if len(count) == fail:
                            if kept:
                                real(page, value)
                            raise OSError("connection reset")
                        real(page, value)
                    b.api.post = flaky
                    self.assertIs(self.apply(**self.WANT), False)
                    self.same()
                    self.assertFalse(set(count[:fail]) ^ set(count))   # nothing is written that was not touched

    def test_an_undo_that_fails_is_said(self):
        b = self.start()
        real = b.api.post

        def once(page, value):
            real(page, value)
            b.api.post = mock.Mock(side_effect=OSError("connection reset"))
        b.api.post = once
        self.assertIsNone(self.apply(**self.WANT))
        self.assertIn("are not confirmed", self.said)

    # --- power cycle
    def cycle(self, port):
        with self.assertLogs("dragoman", "INFO") as logs:
            self.b.power_cycle(port)
        return "\n".join(logs.output)

    def test_power_cycle(self):
        self.start(protect="2")
        self.b.tick()
        self.assertIn("power off for 5 s", self.cycle(1))
        self.assertEqual([swos.decode(body)["poe"][:4] for _, body in self.switch.bodies], [[0, 2, 0, 1], [2, 2, 0, 1]])
        self.assertEqual((self.switch.wrong, self.switch.pages["poe.b"]), ([], self.before["poe.b"]))
        for port in (2, 3, 4, 27, 99):    # protected, off, forced on, the uplink, none
            self.assertIn("not done", self.cycle(port))
        self.start(first="hold")
        self.b.tick()
        self.assertIn("held", self.cycle(1))
        self.start(apply="0")
        self.b.tick()
        self.assertIn("read-only", self.cycle(1))
        self.assertEqual(self.sent(), [])

    def test_power_comes_back_after_a_lost_answer(self):
        for lost in ({1}, {2}, {2, 3}):
            with self.subTest(lost):
                b, count = self.start(), []
                b.tick()
                real = b.api.post

                def flaky(page, value):
                    count.append(page)
                    if len(count) in lost:
                        raise OSError("connection reset")
                    real(page, value)
                b.api.post = flaky
                self.assertIn("power off for", self.cycle(1))
                self.assertEqual(self.switch.pages["poe.b"], self.before["poe.b"])


if __name__ == "__main__":
    unittest.main()
