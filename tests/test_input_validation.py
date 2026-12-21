"""Controller input the Cisco translators and one-off commands must not trust: addresses, whole numbers and the
characters of a line typed on the switch (docs/cisco.md, "What the agent refuses")."""
import asyncio
import ipaddress
import tempfile
import unittest

from tests.test_cmdssh import FakeBackend
from tests.test_drift import FakeIOS
from tests.util import fixture
import cisco
import cisco_cmd
import cisco_dot1x as dot1x
import cisco_l3
import cisco_lagmirror as lm
import cisco_session as session
from cisco_num import ascii_int

PORTS_12 = cisco.expand_ports("Te2/0/1-12")
PORTS_24 = cisco.expand_ports("Gi1/0/1-24,Te1/1/3-4")
LAB = fixture("system_cfg_multicast_lab.txt")
UDM = fixture("system_cfg_us24pro2_udm.txt")
POOL = {"dhcp_server.ipstart": "198.18.5.1", "dhcp_server.ipend": "198.18.5.254", "dns": [], "relay": [], "routes": {}}
SVI = ipaddress.ip_interface("198.18.5.1/24")


class AsciiIntTest(unittest.TestCase):
    def test_only_ascii_decimals_in_range(self):
        for good, want in ((5, 5), ("5", 5), ("4094", 4094), ("0007", 7)):
            self.assertEqual(ascii_int(good, 1, 4094), want)
        for bad in ("²", "٣", "-5", "+5", " 5", "5 ", "1.5", "1e3", "", "0", "4095", None, 1.0, 2.5, True,
                    False, [1], "9" * 40, 0, 4095, -1):
            self.assertIsNone(ascii_int(bad, 1, 4094), repr(bad))


class DhcpPoolTest(unittest.TestCase):
    def pool(self, **extra):
        return cisco_l3._dhcp_pool(5, SVI, dict(POOL, **extra))

    def test_a_gateway_that_is_not_an_address_falls_back_to_the_svi(self):
        for gw in ("10.0.10.1\x1areload", "1.1.1.1 ?", "999.1.1.1", "10.0.10.1\n"):
            pool, _, notes = self.pool(**{"dhcp_server.gateway": gw})
            self.assertIn(" default-router 198.18.5.1", pool)
            self.assertEqual([l for l in pool if "default-router" in l], [" default-router 198.18.5.1"])
            self.assertTrue(any("DHCP gateway" in n for n in notes), gw)

    def test_a_valid_gateway_is_used(self):
        pool, _, notes = self.pool(**{"dhcp_server.gateway": "198.18.5.9"})
        self.assertIn(" default-router 198.18.5.9", pool)
        self.assertEqual(notes, [])

    def test_a_lease_time_that_is_not_whole_seconds_keeps_the_default(self):
        for raw in ("1.5", "²", "-60", "1e5", "abc", "99999999999"):
            pool, _, notes = self.pool(**{"dhcp_server.leasetime": raw})
            self.assertFalse([l for l in pool if "lease" in l], raw)
            self.assertTrue(any("lease time" in n for n in notes), raw)
        pool, _, notes = self.pool(**{"dhcp_server.leasetime": "172800"})
        self.assertEqual((pool[-1], notes), (" lease 2", []))


class SessionRefusalTest(unittest.TestCase):
    def run_lines(self, *lines):
        fake = FakeIOS()

        async def go():
            s = session.Session(fake, timeout=0.5)
            await s.start()
            for line in lines:
                await s.run(line)
        return fake, go

    def test_a_line_with_a_control_character_non_ascii_or_question_mark_is_never_written(self):
        for line in ("description a\x1areload", "description a\nreload", "show ver?", "description café",
                     "description a\tb", "vlan 5\x03"):
            fake, go = self.run_lines(line)
            with self.assertRaises(session.SessionError, msg=repr(line)):
                asyncio.run(go())
            self.assertEqual(fake.typed, [], repr(line))

    def test_an_ordinary_line_still_goes_through(self):
        fake, go = self.run_lines("show running-config", "")
        asyncio.run(go())
        self.assertEqual(fake.typed[:1], ["show running-config"])

    def test_vlan_list_with_a_bad_element_does_not_crash(self):
        self.assertEqual(session.vlan_ids("10,-5"), {10})
        self.assertEqual(session.vlan_ids("10,,20-22,²,5000"), {10, 20, 21, 22})
        self.assertEqual(session.vlan_ids("1-3"), {1, 2, 3})


class VlanIdTest(unittest.TestCase):
    def test_a_bad_vlan_id_is_dropped_with_a_note_and_the_rest_translates(self):
        text = UDM + "\nswitch.vlan.90.id=²\nswitch.vlan.91.id=5000\nswitch.vlan.92.id=1.5\nswitch.vlan.93.id=-4\n"
        cfg = cisco.parse_cfg(text)
        self.assertEqual(sorted(d["id"] for d in cfg["vlans"].values()),
                         sorted(d["id"] for d in cisco.parse_cfg(UDM)["vlans"].values()))
        desired, notes = cisco.render(cfg, PORTS_24)
        self.assertEqual(len([n for n in notes if "not a VLAN id" in n]), 4)
        self.assertEqual(desired["global"], cisco.render(cisco.parse_cfg(UDM), PORTS_24)[0]["global"])

    def test_a_bad_native_vlan_is_ignored(self):
        cfg = cisco.parse_cfg(UDM + "\nswitch.port.3.pvid=²\n")
        self.assertEqual(cisco.port_vlans(cfg, 3), cisco.port_vlans(cisco.parse_cfg(UDM), 3))


class Dot1xInputTest(unittest.TestCase):
    ON = """switch.dot1x.status=enabled
switch.radius.auth.1.ip=192.0.2.10
switch.radius.auth.1.port=1812
switch.radius.auth.1.secret=Xq7vLp2mRt9w
"""

    def notes(self, extra="", on=None):
        d = dot1x.parse(dict(l.split("=", 1) for l in ((on or self.ON) + extra).splitlines()))
        notes = []
        return d, notes

    def test_guest_vlan_takes_ascii_digits_only(self):
        for bad in ("²", "0", "4095", "-3", "3.0"):
            d, _ = self.notes(f"switch.dot1x.guest_vlan={bad}\n")
            self.assertIsNone(d["guest_vlan"], bad)
        self.assertEqual(self.notes("switch.dot1x.guest_vlan=30\n")[0]["guest_vlan"], 30)

    def test_server_address_must_be_an_ipv4_address(self):
        for ip in ("999.999.999.999", "192.0.2.١٠", "192.0.2.10 ", "192.0.2", "1.1.1.1\n2"):
            notes = []
            self.assertIsNone(dot1x._server(1, {"ip": ip, "port": "1812", "secret": "abc"}, notes), repr(ip))
            self.assertTrue(any("not an IPv4 address" in n for n in notes), repr(ip))
        notes = []
        self.assertEqual(dot1x._server(1, {"ip": "192.0.2.10", "port": "1812", "secret": "abc"}, notes)[1],
                         " address ipv4 192.0.2.10 auth-port 1812 acct-port 1813")

    def test_server_port_takes_ascii_digits_only(self):
        for port in ("²", "0", "65535", "18.12", "-1", ""):
            notes = []
            self.assertIsNone(dot1x._server(1, {"ip": "192.0.2.10", "port": port, "secret": "abc"}, notes), port)
            self.assertTrue(any("not usable" in n for n in notes), port)

    def test_a_bad_idle_timeout_skips_that_setting_only(self):
        d = {"enabled": True, "dynvlan": False, "guest_vlan": None, "servers": []}
        for bad in ("\u00b2", "1.5", "-5", "99999999"):
            notes = []
            lines = dot1x.port_lines(d, {"dot1x.mode": "mac_based", "dot1x.idle_timeout": bad}, 3, True, notes)
            self.assertIn("mab", lines)
            self.assertFalse([l for l in lines if "inactivity" in l], bad)
            self.assertTrue(any("idle timeout" in n for n in notes), bad)
        lines = dot1x.port_lines(d, {"dot1x.mode": "mac_based", "dot1x.idle_timeout": "600"}, 3, True, [])
        self.assertIn("authentication timer inactivity 600", lines)


class LagMirrorInputTest(unittest.TestCase):
    def test_lag_and_mirror_port_need_ascii_digits(self):
        ports = {1: {"opmode": "aggregate", "lag": "²"}, 2: {"opmode": "aggregate", "lag": "1.5"},
                 3: {"opmode": "aggregate", "lag": "1"}, 4: {"opmode": "mirror", "mirror_port": "²"},
                 5: {"opmode": "mirror", "mirror_port": "-3"}, 6: {"opmode": "mirror", "mirror_port": "1"}}
        self.assertEqual(lm.lags(ports), {1: [3]})
        names = [f"Gi1/0/{i}" for i in range(1, 9)]
        members, masters, span, notes = lm.plan(ports, names)
        self.assertEqual((members, masters), ({3: 1}, {1: 3}))
        self.assertEqual(list(span), [6])
        self.assertEqual(len(notes), 2)


class MulticastInputTest(unittest.TestCase):
    def test_a_bad_router_port_skips_only_that_port(self):
        before = cisco.render(cisco.parse_cfg(LAB), PORTS_12)[0]["mrouter"]
        desired, _ = cisco.render(cisco.parse_cfg(LAB + "\nswitch.vlan.2.igmp_mroute_port.7=²\n"
                                                  "switch.vlan.2.igmp_mroute_port.8=-1\n"
                                                  "switch.vlan.2.igmp_mroute_lag.9=1.5\n"), PORTS_12)
        self.assertEqual(desired["mrouter"], before)

    def test_querier_address_must_be_an_ipv4_address(self):
        for bad in ("999.999.999.999", "192.0.2.٣٠", "192.0.2.30 ?"):
            desired, notes = cisco.render(cisco.parse_cfg(LAB.replace("igmp_querier=192.0.2.30", f"igmp_querier={bad}")),
                                          PORTS_12)
            self.assertFalse([l for l in desired["global"] if "querier address" in l and not l.startswith("no ")], bad)
            self.assertTrue(any("without an address" in n for n in notes), bad)


class OneOffPortTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cmd = cisco_cmd.Commands(FakeBackend(self.tmp.name))
        self.cmd.bounce = True

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_a_real_port_number_names_a_port(self):
        b = self.cmd.b
        self.assertEqual(self.cmd._ifname("x", 1), b.ports[0])
        self.assertEqual(self.cmd._ifname("x", "2"), b.ports[1])
        for bad in (0, -1, -2, 3, "0", "-1", "3", True, False, 1.0, 1.5, "1.0", "²", None, "", [1]):
            self.assertIsNone(self.cmd._ifname("x", bad), repr(bad))

    def test_power_cycle_refuses_what_is_not_a_port_number(self):
        for bad in (0, -1, True, 1.0, "-1", "²"):
            with self.assertLogs("dragoman.cisco", "INFO") as logs:
                self.cmd.power_cycle(bad)
            self.assertIn("no port", "\n".join(logs.output), repr(bad))
