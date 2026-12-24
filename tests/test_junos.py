"""The Juniper backend (agent/junos.py, docs/junos.md): reading a Junos configuration into port settings, the lines
that change it, and the commit it leaves to Junos to undo. Configurations and errors have the shape a vQFX on 19.4R1
gave, and so have the answers in test_live_ports; the other reads follow other projects' parsers, for other releases."""
import asyncio
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import junos
import portcfg
from portcfg import ALL, Port
from tests.test_portcfg import cfg

NS = 'xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" xmlns:junos="http://xml.juniper.net/junos/19.4R0/junos"'
DHCP = "<unit><name>0</name><family><inet><dhcp><vendor-id>x</vendor-id></dhcp></inet></family></unit>"


def reply(body):
    return junos.parse(f"\n<rpc-reply {NS}>\n{body}\n</rpc-reply>\n")


def switched(name, vlans="", mode="", top=""):
    members = "".join(f"<members>{v}</members>" for v in vlans.split())
    return (f"<interface><name>{name}</name>{top}<unit><name>0</name><family><ethernet-switching>"
            + (f"<interface-mode>{mode}</interface-mode>" if mode else "")
            + (f"<vlan>{members}</vlan>" if members else "") + "</ethernet-switching></family></unit></interface>")


def conf(interfaces="", vlans="", protocols=""):
    return reply('<configuration xmlns="http://xml.juniper.net/xnm/1.1/xnm">'
                 f"<interfaces>{interfaces}</interfaces><vlans><vlan><name>office</name><vlan-id>20</vlan-id></vlan>{vlans}"
                 f"</vlans><protocols>{protocols}</protocols></configuration>")


class ConfigTest(unittest.TestCase):
    def port(self, interface, **more):
        return junos.config(conf(interface, **more), ["ge-0/0/0"]).ports[1]

    def test_ports(self):
        rstp = "<rstp><interface><name>ge-0/0/0</name></interface></rstp>"
        for xml, want in (
                (switched("ge-0/0/0", "office", "access"), Port(native=20, edge="disabled")),
                (switched("ge-0/0/0"), Port(native=1, edge="disabled")),
                (switched("ge-0/0/0", "default 20 30-31", "trunk", "<native-vlan-id>1</native-vlan-id>"),
                 Port(native=1, tagged=frozenset({20, 30, 31}), edge="disabled")),
                (switched("ge-0/0/0", "all", "trunk"), Port(native=None, tagged=ALL, edge="disabled")),
                (switched("ge-0/0/0", "unifi-blocked", "trunk"), Port(native=None, edge="disabled")),
                (switched("ge-0/0/0", "office", top="<description>AP</description><disable/>"),
                 Port(native=20, name="AP", enabled=False, edge="disabled"))):
            self.assertEqual(self.port(xml, protocols=rstp), want)

    def test_a_native_vlan_the_trunk_does_not_carry(self):
        self.assertIsNone(self.port(switched("ge-0/0/0", "20", "trunk", "<native-vlan-id>1</native-vlan-id>")).native)

    def test_what_unifi_cannot_express(self):
        self.assertIn("not a switch port", self.port(f"<interface><name>ge-0/0/0</name>{DHCP}</interface>").odd)
        self.assertIn("several", self.port(switched("ge-0/0/0", "1 20", "access")).odd)

    def test_spanning_tree(self):
        edge = "<rstp><bridge-priority>4k</bridge-priority><interface><name>ge-0/0/0.0</name><edge/></interface></rstp>"
        c = junos.config(conf(switched("ge-0/0/0"), protocols=edge), ["ge-0/0/0"])
        self.assertEqual((c.ports[1].edge, c.ports[1].stp, c.priority), ("enabled", True, 4096))
        off = "<rstp><interface><name>all</name></interface><interface><name>ge-0/0/0</name><disable/></interface></rstp>"
        self.assertFalse(self.port(switched("ge-0/0/0"), protocols=off).stp)
        self.assertTrue(self.port(switched("ge-0/0/0"), protocols=off.replace("<disable/>", "")).stp)

    def test_errors(self):
        warning = "<rpc-error><error-severity>warning</error-severity><error-message>x</error-message></rpc-error>"
        reply(warning)
        with self.assertRaisesRegex(junos.RpcError, r"\[edit vlans\] duplicate"):
            reply(warning.replace("warning", "error").replace("<error-message>x", "<error-path>[edit vlans]</error-path>"
                                                              "<error-message>\nduplicate\n"))
        with self.assertRaises(junos.RpcError):
            junos.parse('<!DOCTYPE x [<!ENTITY a "b">]><rpc-reply/>')


class CommandsTest(unittest.TestCase):
    def lines(self, ports, root, names=("ge-0/0/0",), **kw):
        want = portcfg.parse(cfg(ports, **kw), len(names))[0]
        b = mock.Mock(spec=junos.JunosBackend, _root=root)
        want = junos.JunosBackend.fit(b, want, [])
        return junos.commands(want, junos.config(root, list(names)), root, list(names))

    def test_factory_port_becomes_an_access_port(self):
        got = self.lines({1: {"name": "PC", "pvid": 20, "@1": "exclude", "@2": "untagged", "@3": "exclude"}},
                         conf(f"<interface><name>ge-0/0/0</name>{DHCP}</interface>"))
        sw = "interfaces ge-0/0/0 unit 0 family ethernet-switching"
        self.assertEqual(got, [
            "set vlans unifi-30 vlan-id 30", 'set interfaces ge-0/0/0 description "PC"', "delete interfaces ge-0/0/0 unit 0 family inet",
            f"set {sw} interface-mode access", f"set {sw} vlan members 20", "set protocols rstp interface ge-0/0/0",
            "set protocols rstp interface ge-0/0/0 edge"])

    def test_access_to_trunk_replaces_the_member_list(self):
        got = self.lines({}, conf(switched("ge-0/0/0", "office", "access"), "<vlan><name>v30</name><vlan-id>30</vlan-id>"
                                  "</vlan>", "<rstp><interface><name>ge-0/0/0</name></interface></rstp>"))
        sw = "interfaces ge-0/0/0 unit 0 family ethernet-switching"
        self.assertEqual(got, [f"delete {sw} vlan", f"set {sw} interface-mode trunk",
                               "set interfaces ge-0/0/0 native-vlan-id 1", f"set {sw} vlan members 1",
                               f"set {sw} vlan members 20", f"set {sw} vlan members 30"])

    def test_a_blocked_port_gets_a_vlan_nothing_else_uses(self):
        got = self.lines({1: {"@1": "exclude", "@2": "exclude", "@3": "exclude"}},
                         conf(switched("ge-0/0/0"), "<vlan><name>top</name><vlan-id>4094</vlan-id></vlan>"))
        self.assertIn("set vlans unifi-blocked vlan-id 4093", got)
        self.assertIn("set interfaces ge-0/0/0 unit 0 family ethernet-switching vlan members unifi-blocked", got)

    def test_bpdu_guard(self):
        line = "protocols layer2-control bpdu-block interface xe-0/0/1"
        block = "<layer2-control><bpdu-block><interface><name>xe-0/0/1</name>{}</interface></bpdu-block></layer2-control>"
        on = {1: {"stp.bpdu_guard": "enabled"}}
        for ports, protocols, want in (
                (on, "", [f"set {line}"]), (on, block.format(""), []), ({}, block.format(""), [f"delete {line}"]),
                (on, block.format("<drop/>"), [f"delete {line}", f"set {line}"])):
            got = self.lines(ports, conf(switched("xe-0/0/1"), protocols=protocols), ("xe-0/0/1",))
            self.assertEqual([x for x in got if "bpdu" in x], want)

    def test_a_routed_port_is_refused(self):
        routed = "<unit><name>0</name><family><inet><address><name>192.0.2.1/24</name></address></inet></family></unit>"
        with self.assertRaisesRegex(ValueError, "routed port"):
            self.lines({}, conf(f"<interface><name>ge-0/0/0</name>{routed}</interface>"))

    def test_mstp_is_left_alone(self):
        got = self.lines({}, conf(switched("ge-0/0/0"), protocols="<mstp><interface><name>all</name></interface></mstp>"),
                         priority=4096)
        self.assertFalse([x for x in got if "rstp" in x])


class FakeSession:
    """Answers the RPCs from a script: `answers` {part of the RPC: reply body or exception}."""

    def __init__(self, answers, sent):
        self.answers, self.sent = answers, sent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def rpc(self, body, timeout=0):
        self.sent.append(body)
        for key, answer in self.answers.items():
            if key in body:
                if isinstance(answer, Exception):
                    raise answer
                return answer() if callable(answer) else answer
        return reply("<ok/>")


class PushTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "JUNOS_HOST": "192.0.2.9", "JUNOS_USER": "u", "JUNOS_PW": "p", "JUNOS_PORTS": "ge-0/0/0",
            "JUNOS_APPLY": "1", "FIRST_PUSH": "apply", "JUNOS_ROLLBACK": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.dir = tmp.name
        self.b, self.sent, self.clock = junos.JunosBackend(tmp.name), [], 1000.0
        self.before = conf(switched("ge-0/0/0"), "<vlan><name>v30</name><vlan-id>30</vlan-id></vlan>",
                           "<rstp><interface><name>ge-0/0/0</name></interface></rstp>")
        self.after = conf(switched("ge-0/0/0", "1 20 30", "trunk", "<native-vlan-id>1</native-vlan-id>"),
                          "<vlan><name>v30</name><vlan-id>30</vlan-id></vlan>",
                          "<rstp><interface><name>ge-0/0/0</name></interface></rstp>")
        self.now = self.before
        self.answers = {"get-software": reply("<product-model>ex3400-24t</product-model>"),
                        "get-configuration": lambda: self.now, "<confirmed/>": self.commit}
        self.b._session = lambda: FakeSession(self.answers, self.sent)
        for name, fn in (("monotonic", lambda: self.clock), ("sleep", self.sleep)):
            p = mock.patch.object(junos.time, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def commit(self):
        self.now = self.after
        return reply("<ok/>")

    def sleep(self, seconds):
        self.clock += seconds

    def test_applied_and_confirmed(self):
        self.assertIs(self.b.apply(cfg()), True)
        self.assertEqual(self.sent[-1], "<commit-configuration/>")
        self.assertIs(self.b.apply(cfg()), True)

    def test_a_refused_commit_is_discarded(self):
        self.answers["<confirmed/>"] = junos.RpcError("no")
        self.assertIs(self.b.apply(cfg()), False)
        self.assertEqual(self.sent[-1], "<discard-changes/>")

    def test_an_unconfirmed_commit_is_left_to_junos(self):
        self.after = self.before
        self.assertIs(self.b.apply(cfg()), False)
        self.assertNotIn("<commit-configuration/>", self.sent)
        self.assertFalse([x for x in self.sent if "rollback" in x])
        n = len(self.sent)
        self.assertIsNone(self.b.apply(cfg()))   # any commit now would confirm the bad one
        self.assertFalse([x for x in self.sent[n:] if "commit" in x and "database" not in x])
        self.clock += 60 + junos.UNDO_TIME
        self.after = None
        self.answers["<confirmed/>"] = self.commit
        self.after = conf(switched("ge-0/0/0", "1 20 30", "trunk", "<native-vlan-id>1</native-vlan-id>"),
                          "<vlan><name>v30</name><vlan-id>30</vlan-id></vlan>",
                          "<rstp><interface><name>ge-0/0/0</name></interface></rstp>")
        self.assertIs(self.b.apply(cfg()), True)

    def test_reset_stats(self):
        self.b.clear_counters(1)
        self.b.clear_counters(None)
        self.b.clear_counters(9)
        clear = "<clear-interfaces-statistics><interface-name>ge-0/0/0</interface-name></clear-interfaces-statistics>"
        self.assertEqual(self.sent, [clear, clear])
        self.answers["clear-interfaces"] = junos.RpcError("device ge-0/0/0 not found")
        self.b.clear_counters(None)

    def test_restart_only_when_allowed(self):
        self.assertIs(self.b.reboot({}), False)
        self.assertEqual(self.sent, [])
        self.b.allow_reboot = True
        self.assertIs(self.b.reboot({}), True)
        self.assertEqual(self.sent, ["<request-reboot/>"])
        self.answers["request-reboot"] = junos.RpcError("permission denied")
        with self.assertRaises(junos.RpcError):
            self.b.reboot({})

    def test_an_old_switch_is_refused(self):
        self.answers["get-software"] = reply("<product-model>ex2200-24t-4g</product-model>")
        with self.assertRaisesRegex(ValueError, "non-ELS"):
            self.b.read_config()

    def test_the_session_ending_is_an_error_a_backend_expects(self):
        with self.assertRaises(ConnectionError):
            self.answers_of(["<hello/>", ""], 1)

    @staticmethod
    def answers_of(chunks, count):
        s, chunks = junos.Session(None), iter(chunks)
        s.r = mock.Mock(read=mock.AsyncMock(side_effect=lambda _: next(chunks)))

        async def go():
            return [await s._answer(5) for _ in range(count)]
        return asyncio.run(go())

    def test_answers_are_split_at_their_end(self):
        self.assertEqual(self.answers_of(["<a/>]]>", "]]>", "<b/>]]", ">]]><c/>", "]]>]]>"], 3), ["<a/>", "<b/>", "<c/>"])
        self.assertEqual(self.answers_of(["<a/>]]>]]><b/>]]>]]>"], 2), ["<a/>", "<b/>"])
        big = "x" * 65536
        self.assertEqual(len(self.answers_of([big] * 64 + ["]]>]]>"], 1)[0]), 64 * 65536)   # over the SSH window
        with mock.patch.object(junos.webread, "MAX_ANSWER", 1000), self.assertRaises(OSError):
            self.answers_of([big] * 2, 1)

    def test_a_commit_waiting_to_be_undone_is_not_taken_for_applied(self):
        self.answers["<commit-configuration/>"] = junos.RpcError("busy")   # it is there, but cannot be confirmed
        self.assertIs(self.b.apply(cfg()), False)
        self.assertIsNone(self.b.apply(cfg()))
        self.assertFalse(os.path.exists(self.b.record))
        again = junos.JunosBackend(self.dir)   # the agent restarted
        again._session = self.b._session
        self.assertIsNone(again.apply(cfg()))
        self.clock += 60 + junos.UNDO_TIME
        self.now = self.before                 # Junos undid it
        del self.answers["<commit-configuration/>"]
        self.assertIs(again.apply(cfg()), True)
        self.assertIsNone(junos.JunosBackend(self.dir)._pending or None)

    def test_the_time_to_confirm_starts_after_a_slow_commit(self):
        def slow():
            self.clock += 110
            return self.commit()
        self.answers["<confirmed/>"] = slow
        self.assertIs(self.b.apply(cfg()), True)

    def test_a_commit_whose_unlock_fails_is_still_confirmed(self):
        self.answers["<unlock>"] = junos.RpcError("no")
        self.assertIs(self.b.apply(cfg()), True)

    def test_a_vlan_change_on_a_switch_with_mstp(self):
        vlan, mstp = "<vlan><name>v30</name><vlan-id>30</vlan-id></vlan>", "<mstp><interface><name>all</name></interface></mstp>"
        self.now = conf(switched("ge-0/0/0"), vlan, mstp)
        self.after = conf(switched("ge-0/0/0", "1 20 30", "trunk", "<native-vlan-id>1</native-vlan-id>"), vlan, mstp)
        self.assertIs(self.b.apply(cfg()), True)
        self.assertFalse([x for x in self.sent if "stp" in x and "load" in x])
        self.now, self.after = self.after, conf(
            switched("ge-0/0/0", "1 20 30", "trunk", "<native-vlan-id>1</native-vlan-id>"), vlan, mstp
            + "<layer2-control><bpdu-block><interface><name>ge-0/0/0</name></interface></bpdu-block></layer2-control>")
        self.assertIs(self.b.apply(cfg({1: {"stp.bpdu_guard": "enabled"}})), True)   # that one is not spanning tree's

    def test_a_description_unifi_cannot_hold_is_left_alone(self):
        for text in ("uplink; core", "B\u00fcro", "Port 1"):
            xml = conf(switched("ge-0/0/0", top=f"<description>{text}</description>"))
            name = junos.config(xml, ["ge-0/0/0"]).ports[1].name
            self.assertEqual(name, portcfg.clean_name(text))
            self.assertEqual(portcfg.clean_name(name), name)   # what comes back from the controller


class ReadTest(unittest.TestCase):
    INTERFACES = """<interface-information><physical-interface><name>
ge-0/0/0
</name><admin-status junos:format="Enabled">up</admin-status><oper-status>up</oper-status><speed>1000mbps</speed>
<link-mode>Full-duplex</link-mode><traffic-statistics><input-bytes>10</input-bytes><output-bytes>20</output-bytes>
</traffic-statistics><input-error-list><input-errors>3</input-errors></input-error-list></physical-interface></interface-information>"""

    def test_a_switch_that_never_opens_the_session(self):
        class Conn:
            async def open_session(self, **_):
                await asyncio.sleep(60)
        ssh = mock.MagicMock()
        ssh.__aenter__ = mock.AsyncMock(return_value=Conn())
        ssh.__aexit__ = mock.AsyncMock()

        async def go():
            async with junos.Session(lambda: ssh):
                pass
        with mock.patch.object(junos, "SSH_TIMEOUT", 0.05), self.assertRaises(TimeoutError):
            asyncio.run(go())
        ssh.__aexit__.assert_awaited()

    def test_rows(self):
        mac = ("<l2ng-l2-mac-address>02:00:00:00:00:AA</l2ng-l2-mac-address>"
               "<l2ng-l2-mac-logical-interface>ge-0/0/0.0</l2ng-l2-mac-logical-interface>")
        stp = ("<stp-interface-entry><interface-name>ge-0/0/0</interface-name><interface-cost>20000</interface-cost>"
               "<interface-state>FWD</interface-state><interface-role>ROOT</interface-role></stp-interface-entry>")
        for entry in (f"<l2ng-mac-entry><l2ng-l2-mac-vlan-name>office</l2ng-l2-mac-vlan-name>{mac}</l2ng-mac-entry>",
                      f"<l2ng-l2ald-mac-entry-vlan><l2ng-l2-vlan-id>20</l2ng-l2-vlan-id>{mac}</l2ng-l2ald-mac-entry-vlan>"):
            got = junos.rows(["ge-0/0/0", "xe-0/1/0"], reply(self.INTERFACES), reply(entry), reply(stp), {"office": 20})
            r = got[0]
            self.assertEqual((r["up"], r["speed"], r["media"], r["rx_bytes"], r["rx_errors"], r["stp_role"], r["stp_state"]),
                             (True, 1000, "GE", 10, 3, "root", "forwarding"))
            self.assertEqual([(m["mac"], m["vlan"]) for m in r["mac_table"]], [("02:00:00:00:00:aa", 20)])
            self.assertEqual((got[1]["up"], got[1]["media"], got[1]["sfp_found"]), (False, "SFP+", False))

    def test_neighbours(self):
        n = ("<lldp-neighbor-information><lldp-local-port-id>ge-0/0/0</lldp-local-port-id><lldp-remote-chassis-id>"
             "02:00:00:00:00:cc</lldp-remote-chassis-id><lldp-remote-port-id>Port 5</lldp-remote-port-id>"
             "</lldp-neighbor-information>")
        self.assertEqual([(x["chassis_id"], x["local_port_idx"], x["port_id"]) for x in
                          junos.neighbours(reply(n), ["ge-0/0/0"])], [("02:00:00:00:00:CC", 1, "Port 5")])

    def test_live_ports(self):
        """The fields as a vQFX with working ports sent them: a loop between two ports, BPDU guard on one."""
        def port(name, bpdu, duplex):
            return (f"<physical-interface><name>\n{name}\n</name><admin-status>\nup\n</admin-status><oper-status>\nup\n"
                    f"</oper-status><speed>\n10Gbps\n</speed><duplex>\n{duplex}\n</duplex><bpdu-error>\n{bpdu}\n</bpdu-error>"
                    "</physical-interface>")

        def tree(name, state, role):
            return (f"<stp-interface-entry><interface-name>{name}</interface-name><port-cost>2000</port-cost><port-state>"
                    f"{state}</port-state><port-role>{role}</port-role></stp-interface-entry>")
        mac = ("<l2ng-l2ald-mac-entry-vlan><l2ng-l2-vlan-id>1</l2ng-l2-vlan-id><l2ng-mac-entry><l2ng-l2-mac-vlan-name>default"
               "</l2ng-l2-mac-vlan-name><l2ng-l2-mac-address>02:00:00:00:00:ab</l2ng-l2-mac-address>"
               "<l2ng-l2-mac-logical-interface>xe-0/0/1.0</l2ng-l2-mac-logical-interface></l2ng-mac-entry>"
               "</l2ng-l2ald-mac-entry-vlan>")
        a, b = junos.rows(["xe-0/0/1", "xe-0/0/2"], reply(port("xe-0/0/1", "none", "Full-Duplex") +
                                                          port("xe-0/0/2", "Detected", "Half-Duplex")),
                          reply(mac), reply(tree("xe-0/0/1", "FWD", "DESG") + tree("xe-0/0/2", "BLK", "BKUP")), {})
        self.assertEqual([(r["speed"], r["full_duplex"], r["stp_role"], r["stp_state"], r["stp_pathcost"],
                           r.get("error_disabled_reason")) for r in (a, b)],
                         [(10000, True, "designated", "forwarding", 2000, None),
                          (10000, False, "backup", "discarding", 2000, 2)])
        self.assertEqual([(m["mac"], m["vlan"]) for m in a["mac_table"]], [("02:00:00:00:00:ab", 1)])

    def test_a_neighbour_with_only_a_port_description(self):
        n = ("<lldp-neighbor-information><lldp-local-port-id>xe-0/0/1</lldp-local-port-id><lldp-remote-chassis-id>"
             "02:00:00:00:00:cc</lldp-remote-chassis-id><lldp-remote-port-description>Camera</lldp-remote-port-description>"
             "</lldp-neighbor-information>")
        self.assertEqual(junos.neighbours(reply(n), ["xe-0/0/1"])[0]["port_id"], "Camera")

    def test_uptime_of_a_member(self):
        up = ('<multi-routing-engine-results><multi-routing-engine-item><system-uptime-information>'
              '<system-booted-time><time-length junos:seconds="133">00:02:13</time-length></system-booted-time>'
              '</system-uptime-information></multi-routing-engine-item></multi-routing-engine-results>')
        self.assertEqual(junos.system(reply(up), reply("")), ({"uptime": 133}, {}))


if __name__ == "__main__":
    unittest.main()
