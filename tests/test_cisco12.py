"""The Catalyst backend for classic IOS 12.2 (agent/cisco12.py, docs/cisco12.md).

The fixtures are the **real** output of a WS-C3750G-24T-S running IOS 12.2(55)SE4, captured on 2026-12-24
and kept in tests/fixtures/cisco12 (one file per command; the first line of each file is the command). Every
parser here is tested against those bytes, and the whole path (the SSH session, the CLI driver, the parsers)
is tested against an emulator that replays the same transcripts (tests/cisco12_emulator.py).
"""
import asyncio
import os
import tempfile
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import asyncssh

import cisco12
import cisco12_cfg as cfgmod
import cisco12_cli as cli
import cisco12_parse as parse
import cisco_session
import dragoman
import portcfg
from tests import cisco12_emulator as emu
from tests.cisco12_emulator import OLD, Switch

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "cisco12")
PORTS = [f"GigabitEthernet1/0/{n}" for n in range(1, 25)]


def text(name):
    """The capture of one command, without its first line (the command itself)."""
    with open(os.path.join(HERE, f"{name}.txt")) as fh:
        return "".join(fh.readlines()[1:])


class Parsing(unittest.TestCase):
    """One test per command of the read path, against the real output."""

    def test_interfaces_status(self):
        got = parse.interfaces_status(text("show-interfaces-status"))
        self.assertEqual(len(got), 24)
        one = got["Gi1/0/1"]
        self.assertEqual((one["name"], one["status"], one["vlan"], one["duplex"], one["speed"]),
                         ("host-1", "connected", "10", "a-full", "a-1000"))
        # The real switch writes "a-full a-100" for a negotiated port, and "auto auto" for a port that is down.
        self.assertEqual((got["Gi1/0/7"]["duplex"], got["Gi1/0/7"]["speed"]), ("a-full", "a-100"))
        self.assertEqual((got["Gi1/0/2"]["duplex"], got["Gi1/0/2"]["speed"]), ("auto", "auto"))
        # The Vlan column says "trunk" for a trunk that is up; a trunk that is down shows its native VLAN
        # there (Gi1/0/17 is a trunk with native VLAN 20, but the capture shows it as 10: the switch writes
        # what it has, and `show interfaces switchport` is the command that says what the port is set up as).
        self.assertEqual((got["Gi1/0/17"]["vlan"], got["Gi1/0/23"]["vlan"]), ("10", "trunk"))
        self.assertEqual(got["Gi1/0/23"]["name"], "trunk to switch gi7")
        self.assertEqual(got["Gi1/0/24"]["name"], "trunk to EdgeRoute")
        with self.assertRaises(parse.ParseError):
            parse.interfaces_status("nothing here")

    def test_speed_and_duplex(self):
        got = parse.interfaces_status(text("show-interfaces-status"))
        self.assertEqual(parse.status_speed(got["Gi1/0/1"]), (1000, True))
        self.assertEqual(parse.status_speed(got["Gi1/0/7"]), (100, True))   # negotiated: a-full a-100
        self.assertEqual(parse.status_speed(got["Gi1/0/2"]), (0, True))    # not connected: auto auto
        self.assertEqual(parse.status_speed(got["Gi1/0/23"]), (1000, True))

    def test_counters(self):
        got = parse.counters(text("show-interfaces-counters"))
        self.assertEqual(got["Gi1/0/1"]["rx_bytes"], 148913405256)
        self.assertEqual(got["Gi1/0/1"]["rx_packets"], 500886009)
        self.assertEqual(got["Gi1/0/1"]["rx_multicast"], 1732398)
        self.assertEqual(got["Gi1/0/1"]["rx_broadcast"], 5746)
        self.assertEqual(got["Gi1/0/1"]["tx_bytes"], 1099989774881)
        self.assertEqual(got["Gi1/0/1"]["tx_packets"], 866633205)
        # The real capture has two tables: the InOctets of Gi1/0/24 is 63568339209592 and its OutOctets is
        # 15944330577345 (the uplink to the router).
        self.assertEqual(got["Gi1/0/24"]["rx_bytes"], 63568339209592)
        self.assertEqual(got["Gi1/0/24"]["tx_bytes"], 15944330577345)
        errs = parse.counters(text("show-interfaces-counters-errors"))
        self.assertEqual(errs["Gi1/0/7"]["rx_fcs_errors"], 1)
        self.assertEqual(errs["Gi1/0/7"]["rx_errors"], 2)
        self.assertEqual(errs["Gi1/0/14"]["tx_discards"], 2170925495)
        # The uplink to the router took four undersize frames and counted four runts; no giants.
        self.assertEqual(errs["Gi1/0/24"]["rx_undersize"], 4)
        self.assertEqual(errs["Gi1/0/24"]["rx_runts"], 4)
        self.assertEqual(errs["Gi1/0/24"]["rx_giants"], 0)
        self.assertEqual(errs["Gi1/0/1"]["rx_errors"], 0)

    def test_mac_table(self):
        got = parse.mac_table(text("show-mac-address-table"))
        # The switch's own CPU addresses are on the VLAN "All" and on the port "CPU": they are on no port.
        self.assertNotIn("CPU", got)
        self.assertEqual(len(got["Gi1/0/23"]), 28)
        self.assertEqual(len(got["Gi1/0/15"]), 3)
        one = got["Gi1/0/1"][0]
        self.assertEqual(one["vlan"], 10)
        self.assertFalse(one["static"])
        self.assertEqual(parse.mac(one["mac"]), one["mac"])
        # The real table writes the address as "0200.00.000006": three groups of four hex digits.
        self.assertEqual(got["Gi1/0/23"][0]["mac"], "02:00:00:00:00:06")

    def test_cdp_neighbours(self):
        got = parse.cdp_neighbours(text("show-cdp-neighbors-detail"), PORTS)
        # The real switch names the switch by its MAC, without separators.
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in got],
                         [("02:00:00:00:00:0A", 23, "gi7")])

    def test_lldp_is_not_enabled(self):
        # The measured answer of a switch with LLDP off: no neighbours, and no error.
        self.assertEqual(parse.lldp_neighbours(text("show-lldp-neighbors-detail"), PORTS), [])

    def test_spanning_tree(self):
        got, protocol = parse.spanning_tree(text("show-spanning-tree"))
        self.assertEqual(protocol, "pvst")
        self.assertEqual(got["GigabitEthernet1/0/23"],
                         {"stp_role": "root", "stp_state": "forwarding", "stp_pathcost": 4,
                          "stp_edge_port": False})
        self.assertEqual(got["GigabitEthernet1/0/1"],
                         {"stp_role": "designated", "stp_state": "forwarding", "stp_pathcost": 4,
                          "stp_edge_port": True})
        # A port that is in no VLAN of the fixture has no entry at all.
        self.assertNotIn("GigabitEthernet1/0/13", got)

    def test_a_rapid_pvst_switch(self):
        switched = text("show-spanning-tree").replace("protocol ieee", "protocol rstp")
        got, protocol = parse.spanning_tree(switched)
        self.assertEqual(protocol, "rapid-pvst")
        self.assertEqual(got["GigabitEthernet1/0/24"]["stp_role"], "designated")

    def test_vlans(self):
        names, ports = parse.vlans(text("show-vlan-brief"))
        self.assertEqual(names[10], "Management")
        self.assertEqual(names[20], "Personal")
        self.assertEqual(names[30], "Private")
        self.assertEqual(names[40], "Testing")
        # The port list wraps over several lines.
        self.assertEqual(ports[10], ["Gi1/0/1", "Gi1/0/8", "Gi1/0/13", "Gi1/0/14", "Gi1/0/16",
                                      "Gi1/0/17", "Gi1/0/22"])
        self.assertEqual(ports[20], ["Gi1/0/2", "Gi1/0/3", "Gi1/0/4", "Gi1/0/5", "Gi1/0/6", "Gi1/0/7",
                                      "Gi1/0/9", "Gi1/0/10", "Gi1/0/11", "Gi1/0/12", "Gi1/0/15",
                                      "Gi1/0/18", "Gi1/0/19", "Gi1/0/20", "Gi1/0/21"])
        # The media types IOS keeps for itself.
        self.assertEqual(names[1002], "fddi-default")
        with self.assertRaises(parse.ParseError):
            parse.vlans("nothing here")

    def test_version_and_cpu(self):
        up, ver = parse.version(text("show-version"))
        self.assertEqual(up, 39 * 604800 + 4 * 86400 + 16 * 3600 + 18 * 60)
        self.assertEqual(ver, "12.2(55)SE4")
        self.assertEqual(parse.base_mac(text("show-version")), "02:00:00:00:00:03")
        self.assertEqual(parse.cpu(text("show-processes-cpu")), 4)
        self.assertIsNone(parse.cpu("nothing"))

    def test_base_mac_in_the_forms_a_switch_prints(self):
        """IOS prints the base MAC dotted or colon-separated; anything that is not six bytes is no MAC."""
        self.assertEqual(parse.base_mac("Base ethernet MAC Address       : 0200.0000.0003\n"), "02:00:00:00:00:03")
        self.assertEqual(parse.base_mac("Base ethernet MAC Address       : 02:00:00:00:00:03\n"), "02:00:00:00:00:03")
        for bad in ("", "nothing here\n", "Base ethernet MAC Address       : zz\n", "Base ethernet MAC Address       : 00:15:fa\n"):
            self.assertIsNone(parse.base_mac(bad), bad)

    def test_memory(self):
        used, free = parse.memory(text("show-memory-statistics"))
        self.assertEqual(used, 32002164)
        self.assertEqual(free, 39107628)
        # The I/O pool is not the switch's memory: only the Processor row is.
        self.assertNotEqual(used, 8687076)

    def test_the_bridge_priority_of_the_switch(self):
        # The switch writes "Bridge ID  Priority    32769  (priority 32768 sys-id-ext 1)": the number in the
        # brackets is the priority an operator set, and it is the one a config would change.
        self.assertEqual(parse.stp_priority(text("show-spanning-tree")), 32768)
        self.assertIsNone(parse.stp_priority("nothing here"))

    def test_environment_is_not_on_this_image(self):
        # `show environment all` is invalid input on the IPBASEK9 image: the switch has no such command, so
        # there is no temperature and no fan to report.
        got = parse.environment(text("show-environment-all"))
        self.assertEqual(got, {"has_temperature": False, "general_temperature": None, "overheating": False,
                                "has_fan": False, "fan_level": None})
        # The parser still knows what a sensor would look like, for an image that has one.
        hot = parse.environment("TEMPERATURE is OK\nTemperature Value: 90 Degree Celsius\nTemperature State: RED")
        self.assertTrue(hot["overheating"])
        self.assertEqual(hot["general_temperature"], 90)

    def test_etherchannel(self):
        # The real switch has no channel at all: the summary's table is empty.
        self.assertEqual(parse.channels(text("show-etherchannel-summary")), {})

    def test_running_config(self):
        running = text("show-running-config")
        interfaces = parse.running_interfaces(running)
        self.assertEqual(interfaces["GigabitEthernet1/0/23"],
                         ["description trunk to switch gi7", "switchport trunk encapsulation dot1q",
                          "switchport trunk native vlan 10", "switchport mode trunk"])
        self.assertEqual(interfaces["GigabitEthernet1/0/17"],
                         ["switchport access vlan 10", "switchport trunk encapsulation dot1q",
                          "switchport trunk native vlan 20", "switchport trunk allowed vlan 20,30",
                          "switchport mode trunk"])

    def test_names(self):
        self.assertEqual(parse.long_name("Gi1/0/1"), "GigabitEthernet1/0/1")
        self.assertEqual(parse.short_name("GigabitEthernet1/0/1"), "Gi1/0/1")
        self.assertEqual(parse.long_name("Po1"), "Port-channel1")


G = "GigabitEthernet1/0/"


class OtherSwitches(unittest.TestCase):
    """What the recorded switch does not have. The text is written after IOS's own layout, not recorded."""

    def config(self, running, count=1, status=None):
        return cisco12.read_config([f"{G}{n}" for n in range(1, count + 1)], running, status or {}, {1: "default"}).ports

    def test_sfp_ports_and_empty_cages(self):
        got = parse.interfaces_status(
            "Port      Name               Status       Vlan       Duplex  Speed Type\n"
            "Gi1/0/1   not connected yet  notconnect   20           auto   auto 10/100/1000BaseTX\n"
            "Gi1/0/25  fibre              connected    trunk        full   1000 1000BaseSX SFP\n"
            "Gi1/0/26                     notconnect   1            auto   auto Not Present\n")
        self.assertEqual({p: (s["name"], s["status"], s["type"]) for p, s in got.items()}, {
            "Gi1/0/1": ("not connected yet", "notconnect", "10/100/1000BaseTX"),
            "Gi1/0/25": ("fibre", "connected", "1000BaseSX SFP"), "Gi1/0/26": ("", "notconnect", "Not Present")})
        self.assertEqual(parse.status_speed(got["Gi1/0/25"]), (1000, True))

    def test_vlan_1_is_not_in_the_running_config(self):
        p = self.config(f"interface {G}1\n switchport mode access\n!\ninterface {G}2\n!\n"
                        f"interface {G}3\n switchport mode trunk\n!\n", 4)
        self.assertEqual((p[1].native, p[1].tagged), (1, frozenset()))
        self.assertEqual((p[2].native, p[2].tagged, p[2].enabled, p[2].odd), (1, frozenset(), True, ""))   # all defaults: an empty block
        self.assertEqual((p[3].native, p[3].tagged), (1, portcfg.ALL))
        self.assertEqual(p[4].odd, "not found on the switch")

    def test_an_access_vlan_left_on_a_trunk(self):
        p = self.config(f"interface {G}1\n switchport access vlan 20\n switchport mode trunk\n")
        self.assertEqual((p[1].native, p[1].tagged), (1, portcfg.ALL))

    def test_a_long_list_of_allowed_vlans(self):
        p = self.config(f"interface {G}1\n switchport trunk native vlan 5\n switchport trunk allowed vlan 5,10-12\n"
                        f" switchport trunk allowed vlan add 20,30\n switchport mode trunk\n!\n"
                        f"interface {G}2\n switchport trunk allowed vlan none\n switchport mode trunk\n", 2)
        self.assertEqual((p[1].native, p[1].tagged), (5, frozenset({10, 11, 12, 20, 30})))
        self.assertEqual(p[2].tagged, frozenset())

    def test_a_port_that_negotiated_a_trunk_and_a_routed_port(self):
        p = self.config(f"interface {G}1\n switchport access vlan 20\n!\ninterface {G}2\n switchport access vlan 20\n!\n"
                        f"interface {G}3\n no switchport\n", 3, {"Gi1/0/1": {"vlan": "trunk"}, "Gi1/0/2": {"vlan": "20"}})
        self.assertEqual((p[1].native, p[1].tagged), (1, portcfg.ALL))
        self.assertEqual((p[2].native, p[2].tagged), (20, frozenset()))
        self.assertEqual(p[3].odd, "a routed port")

    def test_the_members_of_a_channel(self):
        self.assertEqual(parse.channels("Group  Port-channel  Protocol    Ports\n------+-------------+-----------+------\n"
                                        "1      Po1(SU)         LACP      Gi1/0/3(D)     Gi1/0/7(P)\n"
                                        "                                 Gi2/0/7(P)\n2      Po2(SD)          -\n"),
                         {"Port-channel1": [f"{G}3", f"{G}7", "GigabitEthernet2/0/7"], "Port-channel2": []})


class Negative(unittest.TestCase):
    """Garbled output must not be read as something the switch did not say."""

    def test_a_table_of_noise_is_not_a_port_table(self):
        with self.assertRaises(parse.ParseError):
            parse.interfaces_status("~~~ ~~~ ~~~\nnot a table at all\n")

    def test_a_truncated_answer_is_not_a_port_table(self):
        with self.assertRaises(parse.ParseError):
            parse.interfaces_status("Port      Name               Status       Vlan       Duplex  Speed Type\n"
                                    "Gi1/0/1   host-1       connected\n")

    def test_no_vlans(self):
        with self.assertRaises(parse.ParseError):
            parse.vlans("~~~ garbage ~~~\n")

    def test_a_mac_that_is_not_one(self):
        self.assertIsNone(parse.mac("0011.2233.44"))
        self.assertIsNone(parse.mac("hello"))
        self.assertEqual(parse.mac("0011.2233.4455"), "00:11:22:33:44:55")

    def test_no_cpu_figure(self):
        self.assertIsNone(parse.cpu("~~~ ~~~\n"))
        self.assertEqual(parse.memory("~~~ ~~~\n"), (None, None))


class Translating(unittest.TestCase):
    """The controller's config as IOS lines. The write path is card 2's work; these are the shapes it needs."""

    def setUp(self):
        self.cfg = cfgmod.parse(SYSTEM_CFG)

    def test_the_config_is_read(self):
        self.assertEqual(sorted(self.cfg["vlans"]), [1, 10, 20, 30, 40])
        self.assertEqual(self.cfg["vlans"][10]["id"], 10)
        # The controller names a network by its index and by its id, and the two are not the same number.
        self.assertEqual(self.cfg["by_index"], {1: 1, 2: 10, 3: 20, 4: 30, 5: 40})
        self.assertEqual(self.cfg["ports"][1]["name"], "host-1")
        self.assertEqual(self.cfg["ports"][23]["vlan_modes"], {30: "tagged", 40: "tagged"})

    def test_port_vlans(self):
        self.assertEqual(cfgmod.port_vlans(self.cfg, 1), (10, []))
        self.assertEqual(cfgmod.port_vlans(self.cfg, 23), (10, [30, 40]))
        self.assertEqual(cfgmod.port_vlans(self.cfg, 99), (None, []))

    def test_access_port_lines(self):
        self.assertEqual(cfgmod.vlan_lines(10, []),
                         ["switchport mode access", "switchport access vlan 10",
                          "no switchport trunk native vlan", "no switchport trunk allowed vlan"])

    def test_trunk_lines_carry_the_dot1q_encapsulation(self):
        # The 3750 refuses a trunk without it; the running config of the switch shows it on every trunk.
        self.assertEqual(cfgmod.vlan_lines(10, [30, 40]),
                         ["switchport mode trunk", "switchport trunk encapsulation dot1q",
                          "no switchport access vlan", "switchport trunk native vlan 10",
                          "switchport trunk allowed vlan 10,30,40"])

    def test_stp_lines_per_mode(self):
        self.assertEqual(cfgmod.stp_lines("rapid-pvst", 4096, False),
                         ["spanning-tree mode rapid-pvst", "spanning-tree vlan 1-4094 priority 4096",
                          "no spanning-tree mst 0 priority", "no errdisable recovery cause bpduguard"])
        self.assertEqual(cfgmod.stp_lines("mst", 4096, True),
                         ["spanning-tree mode mst", "spanning-tree mst 0 priority 4096",
                          "no spanning-tree vlan 1-4094 priority", "errdisable recovery cause bpduguard"])
        self.assertEqual(cfgmod.stp_lines("pvst", None, False),
                         ["spanning-tree mode pvst", "no errdisable recovery cause bpduguard"])

    def test_a_priority_ios_cannot_take_is_left_alone(self):
        notes = []
        self.assertIsNone(cfgmod.priority("4097", notes))
        self.assertEqual(notes, ["stp priority 4097 not possible on IOS; left as is"])

    def test_the_description_is_ios_safe(self):
        self.assertEqual(cfgmod.description("Port 3"), None)
        self.assertEqual(cfgmod.description("small switch: desktop-1"), "small switch: desktop-1")
        self.assertEqual(cfgmod.description("what?"), "what")   # a "?" would call up IOS's help
        self.assertEqual(cfgmod.description("x" * 300), "x" * 200)

    def test_stp_port_lines(self):
        self.assertEqual(cfgmod.port_stp_lines({"stp.edge": "enabled"}, False),
                         ["spanning-tree portfast", "no spanning-tree bpdufilter", "no spanning-tree bpduguard"])
        self.assertEqual(cfgmod.port_stp_lines({"stp.edge": "auto"}, True),
                         ["no spanning-tree portfast", "no spanning-tree bpdufilter", "no spanning-tree bpduguard"])
        self.assertEqual(cfgmod.port_stp_lines({"stp.edge": "auto"}, False),
                         ["spanning-tree portfast", "no spanning-tree bpdufilter", "no spanning-tree bpduguard"])
        self.assertEqual(cfgmod.port_stp_lines({"stp.port_mode": "disabled"}, False),
                         ["spanning-tree portfast", "spanning-tree bpdufilter enable", "no spanning-tree bpduguard"])

    def test_the_rendered_config(self):
        blocks, notes = cfgmod.render(self.cfg, PORTS)
        self.assertIn("vlan 10", blocks["global"])
        self.assertIn("vlan 20", blocks["global"])
        # The controller's config asks for BPDU guard on port 1 ("switch.port.1.stp.bpdu_guard=enabled"), so
        # the port gets it. The switch's own running config has no bpduguard line on that port: it is a
        # difference the push would make, not a fault.
        self.assertEqual(blocks["GigabitEthernet1/0/1"],
                         ["description host-1", "switchport mode access", "switchport access vlan 10",
                          "no switchport trunk native vlan", "no switchport trunk allowed vlan",
                          "spanning-tree portfast", "no spanning-tree bpdufilter", "spanning-tree bpduguard enable",
                          "speed auto", "duplex auto", "no shutdown"])
        self.assertEqual(blocks["GigabitEthernet1/0/23"][1:6],
                         ["switchport mode trunk", "switchport trunk encapsulation dot1q", "no switchport access vlan",
                          "switchport trunk native vlan 10", "switchport trunk allowed vlan 10,30,40"])
        self.assertEqual(blocks["stp"][0], "spanning-tree mode rapid-pvst")

    def test_a_protected_port_is_not_rendered(self):
        blocks, notes = cfgmod.render(self.cfg, PORTS, protected={"GigabitEthernet1/0/23"})
        self.assertNotIn("GigabitEthernet1/0/23", blocks)
        self.assertTrue(any("protected by the lock-out guard" in n for n in notes))


class LockOutGuard(unittest.TestCase):
    """The guard is the reason the agent cannot cut itself off."""

    def test_a_trunk_that_loses_the_management_vlan_is_refused(self):
        blocks = {"GigabitEthernet1/0/24": ["switchport mode trunk",
                                            "switchport trunk native vlan 10",
                                            "switchport trunk allowed vlan 20,30"]}
        got = cfgmod.guard(blocks, PORTS)
        self.assertEqual(len(got), 1)
        self.assertIn("management VLAN 10 would be taken off the trunk", got[0])

    def test_a_trunk_with_another_native_vlan_is_refused(self):
        blocks = {"GigabitEthernet1/0/24": ["switchport mode trunk",
                                            "switchport trunk native vlan 20",
                                            "switchport trunk allowed vlan 10,20,30"]}
        got = cfgmod.guard(blocks, PORTS)
        self.assertEqual(len(got), 1)
        self.assertIn("native VLAN 20 would not carry the management VLAN 10", got[0])

    def test_the_management_svi_is_refused(self):
        got = cfgmod.guard({"Vlan10": ["ip address 192.0.2.2 255.255.255.224"]}, PORTS)
        self.assertEqual(len(got), 1)
        self.assertIn("Vlan10: the management interface would be changed", got[0])

    def test_an_address_on_another_interface_is_refused(self):
        got = cfgmod.guard({"GigabitEthernet1/0/1": ["ip address 192.0.2.9 255.255.255.224"]}, PORTS)
        self.assertEqual(len(got), 1)
        self.assertIn("an address would be changed on a protected path", got[0])

    def test_the_config_of_the_switch_is_accepted(self):
        blocks, _ = cfgmod.render(cfgmod.parse(SYSTEM_CFG), PORTS)
        self.assertEqual(cfgmod.guard(blocks, PORTS), [])

    def test_a_config_that_only_names_the_ports_is_accepted(self):
        # The controller's config names no VLAN for the trunk; the trunk's own lines stay, so nothing is lost.
        blocks = {"GigabitEthernet1/0/24": ["description trunk to router", "no shutdown"]}
        self.assertEqual(cfgmod.guard(blocks, PORTS), [])

    def test_the_lines_the_agent_never_sends(self):
        got = cfgmod.forbidden({"line vty 0 4": ["login local"], "GigabitEthernet1/0/1": ["no shutdown"]})
        self.assertEqual(len(got), 1)
        self.assertIn("never changes it", got[0])
        got = cfgmod.forbidden({"GigabitEthernet1/0/1": ["ip address 192.0.2.9 255.255.255.224"]})
        self.assertEqual(len(got), 1)
        self.assertIn("is never sent by this backend", got[0])


class Reading(unittest.TestCase):
    """The whole read path, over SSH, against the emulator that replays the real transcripts."""

    def backend(self, switch, **env):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(switch.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return cisco12.Cisco12Backend(d.name)

    def test_a_read_is_one_login(self):
        """Each read (the state, the config) is one SSH login: the switch takes several seconds for the key exchange alone,
        and a login per command or per port would make a read last minutes."""
        b = self.backend(Switch())
        logins = []
        real = cisco12.Switch._session

        async def counted(switch):
            logins.append(1)
            return await real(switch)

        with mock.patch.object(cisco12.Switch, "_session", counted):
            b.read_state()
            self.assertEqual(len(logins), 1)
            b.read_config()
            self.assertEqual(len(logins), 2)

    def test_the_real_mac_goes_out_as_service_mac(self):
        """The controller knows the switch by DEVICE_MAC only. A neighbour names the switch by its real MAC: that MAC goes
        out as service_mac, so the neighbour resolves to this switch and not to an unknown device on the wrong switch."""
        b = self.backend(Switch())
        self.assertIsNone(b.chassis)                # nothing is known before the first read
        b.read_state()
        self.assertEqual(b.chassis, "02:00:00:00:00:03")
        b.tick()
        state = {"adopted": False, "inform_url": "http://192.0.2.1:8080/inform", "cfgversion": "?"}
        with mock.patch.object(dragoman, "MAC", "02:00:00:00:ee:06"):
            self.assertEqual(dragoman.payload(state, b, "192.0.2.2")["service_mac"], "02:00:00:00:00:03")

    def test_the_real_mac_is_kept_when_a_read_does_not_have_it(self):
        """A read whose `show version` is refused leaves the MAC the last read found: the neighbours do not stop knowing
        the switch for a minute."""
        b = self.backend(Switch(refuse=("show version",)))
        b.chassis = "02:00:00:00:00:03"
        rows, _, _, _ = b.read_state()
        self.assertEqual(len(rows), 24)
        self.assertEqual(b.chassis, "02:00:00:00:00:03")

    def test_no_real_mac_when_the_switch_does_not_say(self):
        """A switch that never says its MAC sends none: service_mac stays the agent's own."""
        b = self.backend(Switch(refuse=("show version",)))
        b.read_state()
        self.assertIsNone(b.chassis)

    def test_a_switch_with_only_the_old_algorithms(self):
        s = Switch(algorithms=OLD)
        b = self.backend(s)
        rows, system, lldp, environment = b.read_state()
        self.assertEqual(len(rows), 24)
        self.assertEqual(b.ports, PORTS)
        self.assertEqual((rows[0]["up"], rows[0]["speed"], rows[0]["name"]),
                         (True, 1000, "host-1"))
        self.assertEqual(rows[0]["mac_table_count"], 1)
        self.assertEqual((rows[6]["up"], rows[6]["speed"]), (True, 100))
        self.assertEqual((rows[1]["up"], rows[1]["speed"], rows[1]["enable"]), (False, 0, True))
        self.assertEqual(rows[0]["rx_bytes"], 148913405256)
        self.assertEqual(rows[6]["rx_fcs_errors"], 1)
        self.assertEqual(rows[22]["stp_role"], "root")
        self.assertEqual(system["uptime"], 39 * 604800 + 4 * 86400 + 16 * 3600 + 18 * 60)
        # The CPU load goes into the inform's "system-stats" as a percentage, as a string.
        self.assertEqual(system["cpu"], "4")
        self.assertEqual(system["mem_used"], 32002164)
        self.assertEqual(system["mem_total"], 32002164 + 39107628)
        self.assertEqual([(n["chassis_id"], n["local_port_idx"]) for n in lldp],
                         [("02:00:00:00:00:0A", 23)])
        # `show env all` does not exist on this image: the inform says nothing about the temperature.
        self.assertEqual(environment["general_temperature"], None)

    def test_the_read_path_sends_only_show_commands(self):
        s = Switch()
        b = self.backend(s)
        b.read_state()
        self.assertTrue(s.typed)
        self.assertEqual(s.typed[0], "terminal length 0")
        for typed in s.typed[1:]:
            self.assertRegex(typed, r"^show .*$")

    def test_what_is_behind_a_channel_is_on_its_first_port_with_a_link(self):
        b = self.backend(Switch())
        real = b.switch.get

        def get(commands):
            a = real(commands)
            a["show etherchannel summary"] += "\n1      Po1(SU)         LACP      Gi1/0/2(D)     Gi1/0/7(P)\n"
            a["show mac address-table"] = "  20    0200.0000.0101    DYNAMIC     Po1\n  20    0200.0000.0102    DYNAMIC     Gi1/0/1\n"
            a["show spanning-tree"] = ("VLAN0020\n  Spanning tree enabled protocol ieee\n"
                                       "Po1              Root FWD 3         128.616  P2p\n")
            return a
        with mock.patch.object(b.switch, "get", get):
            rows = b.read_state()[0]
        self.assertEqual([rows[i]["mac_table_count"] for i in (0, 1, 6)], [1, 0, 1])
        self.assertEqual([rows[i].get("stp_role") for i in (6,)], ["root"])

    def test_the_config_is_read_back(self):
        b = self.backend(Switch())
        got = b.read_config()
        # The switch's own VLANs, including the ones IOS keeps for the old media types.
        self.assertEqual(got.vlans, frozenset({1, 10, 20, 30, 40, 1002, 1003, 1004, 1005}))
        p = got.ports
        self.assertEqual((p[1].enabled, p[1].name, p[1].native, p[1].tagged), (True, "host-1", 10, frozenset()))
        # Gi1/0/23 names no allowed VLANs: it carries every VLAN.
        self.assertEqual((p[23].native, p[23].tagged), (10, portcfg.ALL))
        self.assertEqual(p[7].name, "host-3")
        # Gi1/0/17 names "switchport trunk allowed vlan 20,30" with native VLAN 20: it carries 30.
        self.assertEqual(p[17].native, 20)
        self.assertEqual(p[17].tagged, frozenset({30}))

    def test_a_command_the_switch_does_not_have(self):
        s = Switch(refuse=("show lldp neighbors detail",))
        b = self.backend(s)
        rows, _, lldp, _ = b.read_state()
        self.assertEqual(len(lldp), 1)   # the CDP neighbours are still there
        self.assertEqual(rows[0]["mac_table_count"], 1)

    def test_a_wrong_password(self):
        s = Switch()
        with self.assertRaises(ConnectionError):
            self.backend(s, CISCO12_PW="wrong").read_state()

    def test_garbled_output_is_not_read_as_a_port_table(self):
        s = Switch(garbled=("show interfaces status",))
        b = self.backend(s)
        with self.assertRaises(parse.ParseError):
            b.read_state()

    def test_a_garbled_read_keeps_the_last_good_reading(self):
        # The output comes back garbled: the bytes arrive in the wrong order and with noise in them. The parser
        # refuses it, and the agent keeps the last good port table and says it is stale, instead of telling the
        # controller that the switch has no ports.
        s = Switch()
        b = self.backend(s)
        b._read_t = 0            # the backend reads every 30 s; the test does not wait for that
        b.tick()
        self.assertEqual(len(b.table()), 24)
        self.assertFalse(b.table_stale)
        s.garbled = ("show interfaces status",)
        b._read_t = 0
        b.tick()
        self.assertEqual(len(b.table()), 24)
        self.assertTrue(b.table_stale)
        self.assertFalse(b.offline())
        # The next good read clears the stale mark.
        s.garbled = ()
        b._read_t = 0
        b.tick()
        self.assertFalse(b.table_stale)

    def test_the_backend_is_read_only_by_default(self):
        b = self.backend(Switch())
        self.assertFalse(b.apply_enabled)
        self.assertEqual(b.poe_budget(), 0)
        self.assertEqual(b.poe_ports(), {})

    def test_the_stp_mode_is_checked(self):
        with self.assertRaisesRegex(ValueError, "CISCO12_STP_MODE"):
            cisco12.valid_stp_mode("rstp")
        self.assertEqual(cisco12.valid_stp_mode("mst"), "mst")

    def test_the_port_spec(self):
        self.assertEqual(cisco12.expand_ports("Gi1/0/1-3"), ["GigabitEthernet1/0/1", "GigabitEthernet1/0/2",
                                                               "GigabitEthernet1/0/3"])
        with self.assertRaises(ValueError):
            cisco12.expand_ports("ether1")


class Protocol(unittest.TestCase):
    """The emulator answers as the WS-C3750G-24T-S did: the same bytes for every captured command.

    Every file in tests/fixtures/cisco12 is a recording of what the real switch printed. The emulator replays
    them; this test replays them again through the agent's own session driver and compares the answer with the
    recording, so a drift between the two is found here and not on a switch.
    """

    def setUp(self):
        # One event loop for the whole test: the session's reads and writes happen on it, and a second loop
        # would leave the connection attached to a closed one.
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)

    def session(self, switch):
        """One CLI session over the emulator's SSH server, on this test's event loop."""
        self.addCleanup(switch.close)

        async def connect():
            conn = await asyncssh.connect("127.0.0.1", port=switch.port, username="reader", password="secret",
                                           known_hosts=None, **cli.LEGACY)
            proc = await conn.create_process(term_type="vt100", term_size=(200, 50), errors="replace")
            sess = cli.Session(proc, timeout=10)
            await sess.start()
            return conn, sess

        conn, sess = self.loop.run_until_complete(connect())
        self.addCleanup(conn.close)
        return switch, sess

    def run_(self, sess, command):
        """One command over the session, on this test's event loop."""
        return self.loop.run_until_complete(sess.run(command))

    def test_every_captured_command_answers_with_the_captured_bytes(self):
        switch, sess = self.session(Switch())
        for command in sorted(emu.ANSWERS):
            with self.subTest(command=command):
                want = text(emu.ANSWERS[command])
                # A recording that was taken until the prompt carries it: the device prints the prompt once,
                # after the output, so the answer is the recording without it.
                want = want.rstrip("\n")
                if want.endswith("SW3750#"):
                    want = want[:-len("SW3750#")].rstrip("\n")
                r = self.run_(sess, command)
                self.assertEqual(r.output, want)

    def test_the_session_starts_with_terminal_length_0(self):
        switch, sess = self.session(Switch())
        r = self.run_(sess, "terminal length 0")
        # IOS 12.2 answers it with nothing at all: only the prompt comes back.
        self.assertEqual(r.output, "")
        self.assertEqual(switch.typed[0], "terminal length 0")

    def test_the_prompt_is_the_hostname_and_a_hash(self):
        switch, sess = self.session(Switch())
        self.assertEqual(sess.host, "SW3750")

    def test_a_command_the_image_does_not_have_is_refused_as_it_was_on_the_device(self):
        switch, sess = self.session(Switch())
        r = self.run_(sess, "show environment all")
        # The IPBASEK9 image has no environmental sensor command. The device answered with the "^" marker line
        # and the refusal under it; the answer is the capture's own bytes.
        self.assertEqual(r.output, text("show-environment-all").rstrip("\n"))
        self.assertEqual(r.errors(), ["% Invalid input detected at '^' marker."])

    def test_the_read_path_asks_for_the_command_the_image_does_not_have(self):
        # "show env all" is the short form of "show environment all". The image has neither, and the read path
        # sends the short form: the answer is the same refusal, and the read goes on without it.
        switch, sess = self.session(Switch())
        r = self.run_(sess, "show env all")
        self.assertEqual(r.errors(), ["% Invalid input detected at '^' marker."])

    def test_lldp_is_off_on_this_switch(self):
        switch, sess = self.session(Switch())
        r = self.run_(sess, "show lldp neighbors detail")
        self.assertEqual(r.output, "% LLDP is not enabled")
        self.assertEqual(r.errors(), ["% LLDP is not enabled"])

    def test_a_login_without_privilege_15_is_refused(self):
        switch = Switch(privileged=False)
        self.addCleanup(switch.close)

        async def connect():
            conn = await asyncssh.connect("127.0.0.1", port=switch.port, username="reader", password="secret",
                                           known_hosts=None, **cli.LEGACY)
            proc = await conn.create_process(term_type="vt100", term_size=(200, 50), errors="replace")
            sess = cli.Session(proc, timeout=10)
            await sess.start()
            return conn, sess

        with self.assertRaises(cli.SessionError):
            self.loop.run_until_complete(connect())


class Sessions(unittest.TestCase):
    def test_the_prompt_is_recognised(self):
        self.assertEqual(cli.PROMPT_RE.search("\r\nSW3750#").group(1), "SW3750")
        self.assertEqual(cli.PROMPT_RE.search("\r\nSW3750(config)#").group(2), "config")
        self.assertIsNone(cli.PROMPT_RE.search("SW3750# more text"))

    def test_a_line_with_a_question_mark_is_refused(self):
        sess = cli.Session(mock.Mock())
        with self.assertRaises(cli.SessionError):
            asyncio.run(sess.run("show interfaces ?"))

    def test_a_long_line_is_refused(self):
        sess = cli.Session(mock.Mock())
        with self.assertRaises(cli.SessionError):
            asyncio.run(sess.run("x" * 300))

    def test_the_render_of_a_wrapped_line(self):
        # A carriage return rewrites the line from its start and a backspace moves the cursor back one cell:
        # the project's own session driver (agent/cisco_session.py) renders it the same way, and the two are
        # compared here so they cannot drift apart.
        self.assertEqual(cli.render("abc\rdef"), "def")
        self.assertEqual(cli.render("ab\b\bcd"), "cd")
        self.assertEqual(cli.render("abc\b\bxy"), "axy")
        for text in ("abc\rdef", "ab\b\bcd", "abc\b\bxy"):
            self.assertEqual(cli.render(text), cisco_session.render(text))

    def test_the_render_leaves_a_line_ending_in_a_carriage_return_alone(self):
        # A terminal that receives "abc\r" shows "abc": the carriage return moves the cursor to the start of
        # the line and nothing is written after it, so the line keeps its three characters.
        self.assertEqual(cli.render("abc\r"), "abc")
        self.assertEqual(cli.render("abc\r\n"), "abc")

    def test_the_error_of_a_command_the_image_does_not_have(self):
        s = Switch()
        b = None
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.addCleanup(s.close)
        env = {"CISCO12_HOST": "127.0.0.1", "CISCO12_PORT": str(s.port), "CISCO12_USER": "reader",
               "CISCO12_PW": "secret"}
        with mock.patch.dict(os.environ, env):
            b = cisco12.Cisco12Backend(d.name)
        answers = b.switch.get(["show environment all"])
        self.assertEqual(answers["show environment all"], "")
        # The refusal is logged and the read goes on: the command is simply left out.
        answers = b.switch.get(["show interfaces status"])
        self.assertIn("Gi1/0/1", answers["show interfaces status"])


# The controller's own config for the switch, as the inform sends it. It is not a capture: it is what the
# controller sends, written the way the controller writes it (a network by its index, a port by its number).
SYSTEM_CFG = """switch.vlan.1.id=1
switch.vlan.1.mode=untagged
switch.vlan.1.status=enabled
switch.vlan.2.id=10
switch.vlan.2.mode=untagged
switch.vlan.2.status=enabled
switch.vlan.3.id=20
switch.vlan.3.mode=untagged
switch.vlan.3.status=enabled
switch.vlan.4.id=30
switch.vlan.4.mode=tagged
switch.vlan.4.status=enabled
switch.vlan.5.id=40
switch.vlan.5.mode=tagged
switch.vlan.5.status=enabled
switch.port.1.name=host-1
switch.port.1.status=enabled
switch.port.1.pvid=10
switch.port.1.stp.edge=enabled
switch.port.1.stp.bpdu_guard=enabled
switch.vlan.1.port.1.mode=disabled
switch.vlan.3.port.1.mode=disabled
switch.vlan.4.port.1.mode=disabled
switch.vlan.5.port.1.mode=disabled
switch.port.23.status=enabled
switch.port.23.pvid=10
switch.vlan.1.port.23.mode=disabled
switch.vlan.2.port.23.mode=disabled
switch.vlan.3.port.23.mode=disabled
switch.vlan.4.port.23.mode=tagged
switch.vlan.5.port.23.mode=tagged
"""
